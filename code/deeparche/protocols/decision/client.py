"""判别型模型协议接入（TypeSafe Jev / Laya —— `/v1/systemone` 契约）。

来源：2026-10-14 从 `product/orch/model_calls/discriminator.py` **抽出协议部分**
（用户裁定："**协议包负责可复用的协议适配，产品内部借助协议包做产品专属的决策映射**"）。

## 边界：只做协议

本模块**只做** —— 端点/认证、请求构造、响应契约解析、错误语义。
**不做**（留 `product`）—— 工具调用 `state` 的形状、弃权带阈值、
`noul` → `allow|deny|ask` 映射、审批审计、成本行记账。
调用方拿到 `DecisionResult` 后自行决定怎么记账与映射。

## 为什么用官方 SDK

`ROADMAP.md` §零 第 5 条（2026-10-14 用户裁定）：**协议实现优先用权威 SDK**，
不手写 HTTP、不手写协议解析。TypeSafe 官方 `typesafe-sdk` 已覆盖传输、重试、
超时、异常体系与响应解析。

## base_url 形态（**实测**——本地假服务器所测）

官方 SDK **固定追加** `/v1/systemone` ⇒ `base_url` 必须写**不含 `/v1` 的前缀**：

| 通道 | 配置 `base_url` | SDK 实际请求 |
|---|---|---|
| CommandCode Gota | `https://api.commandcode.ai/provider` | `/provider/v1/systemone` |
| OpenCode Zen | `https://opencode.ai/zen` | `/zen/v1/systemone` |
| Laya 自托管 | `http://127.0.0.1:8000` | `/v1/systemone` |

（写全路径会得到 `/v1/v1/systemone`。）
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def load_sdk() -> Any:
    """导入 TypeSafe 官方 SDK（延迟——未安装时**可见失败**，不影响其他功能）。

    Raises:
        ValueError: SDK 未安装（消息含安装指引）。
    """
    try:
        import typesafe_sdk
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise ValueError(
            "判别型协议接入需要 TypeSafe 官方 SDK —— 请安装 `typesafe-sdk`"
            "（已声明于 pyproject.toml / requirements.txt；或 pip install typesafe-sdk）"
        ) from exc
    return typesafe_sdk


class DecisionError(RuntimeError):
    """判别调用失败（**协议层**：传输/认证/契约/超时）。

    调用方决定回退策略（本项目产品侧：失败 ⇒ `ask`，永不默认放行）。
    """


@dataclass(frozen=True)
class DecisionResult:
    """一次判别调用的结果（**纯数据**——记账与语义映射由调用方决定）。"""

    probability: float          # P(该 `noul` 陈述为真) ∈ [0,1]
    usage: Any = None           # SDK 的 usage 对象（原样透传，供调用方记账）
    model: str = ""             # 服务端回填的模型名


class DecisionClient:
    """`/v1/systemone` 客户端（**无状态**；一次调用一个实例，或跨调用复用）。"""

    def __init__(self, *, base_url: str, api_key: str, model: str,
                 headers: dict | None = None, timeout: float = 30.0,
                 sdk: Any | None = None) -> None:
        """
        Args:
            base_url: **不含 `/v1` 的前缀**（SDK 自动追加 `/v1/systemone`）
            api_key: 凭证（`${VAR}` 已由调用方解析；此处收最终字符串）
            model: 模型名（如 `typesafe/jev` / `multilingual` / `jev-1.13-free`）
            headers: 额外请求头（如 zen 的 `x-opencode-session`）
            timeout: **无响应/连接挂起 inactivity**（秒）——作为本次请求的
                传输层超时下发（SDK 的 `timeout` 是**逐操作**的：httpx2 的
                read 超时**按每次 socket 读取重置** ⇒ 持续返回的数据不会被
                总时长截断；只有连续 N 秒无任何字节才中止）。**不是**总
                wall-clock 预算；中止后异常上抛，调用方不写结果/成本。
            sdk: 注入 `typesafe_sdk` 替代品（**测试用**）；None = 真实导入
        """
        self.base_url = str(base_url or "")
        self.api_key = str(api_key or "")
        self.model = str(model or "")
        self.headers = dict(headers or {})
        self.timeout = float(timeout)
        self._sdk = sdk if sdk is not None else load_sdk()

    def ask_noul(self, *, state: Any, instructions: str,
                 question_id: str) -> DecisionResult:
        """问一个 `noul` 问题 → `P(陈述为真)`。

        Args:
            state: 判别对象（字符串 / 结构化对象——原样交给 SDK）
            instructions: 问句（**语义由调用方负责**：肯定式问"是否应允许"时
                高值 = 允许；改成否定式会让高值变"应拒绝"）
            question_id: 问题 id（响应 `answers.<id>.noul` 的键）

        Returns:
            DecisionResult（概率 + usage + 模型名）

        Raises:
            DecisionError: 传输/认证/契约/超时失败，或响应缺可用 `noul`。
        """
        sdk = self._sdk
        try:
            with sdk.TypeSafeClient(
                api_key=self.api_key,
                base_url=self.base_url,
                model=self.model,
                headers=self.headers or None,
                timeout=self.timeout,
                # 失败即抛给调用方（不叠加重试延迟——调用方自有 fallback 链）
                retry=sdk.RetryPolicy(max_retries=0),
            ) as client:
                resp = client.system_one(
                    state=state,
                    questions={question_id: sdk.Noul(instructions=instructions)},
                )
        except Exception as exc:  # noqa: BLE001 —— 统一成协议层错误
            raise DecisionError(f"{type(exc).__name__}: {exc}") from exc

        answer = (getattr(resp, "nouls", None) or {}).get(question_id)
        value = getattr(answer, "noul", None)
        if value is None:
            raise DecisionError(f"响应缺 `{question_id}.noul`（契约不符）")
        try:
            probability = float(value)
        except (TypeError, ValueError) as exc:
            raise DecisionError(f"`noul` 非数值: {value!r}") from exc
        if not 0.0 <= probability <= 1.0:
            raise DecisionError(f"`noul` 越界（应在 [0,1]）: {probability}")

        return DecisionResult(
            probability=probability,
            usage=getattr(resp, "usage", None),
            model=str(getattr(resp, "model", "") or ""),
        )
