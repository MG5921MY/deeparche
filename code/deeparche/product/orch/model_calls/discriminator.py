"""判别型审阅后端（TypeSafe Jev / Laya —— `/v1/systemone` 契约）。

定位与边界
----------
**产品层**模块（`product/orch/model_calls/`）——因为"怎么判一次工具调用"是
产品约定，不是底座能力（见 `ROADMAP.md` §零 第 1 条：底座零约定）。

- **不是**工具：不进 `ToolRegistry` / `list_schemas`（模型不可见）；
- **不经过** `llm.adapter.ProtocolAdapter`——判别型非对话（单次无状态、无流式、
  无生成）；`build_adapter` 已显式拒绝 `systemone` 协议（零遗漏拦截）；
- 通信层用 **TypeSafe 官方 SDK `typesafe-sdk`**——路线契约 §零 第 5 条
  "协议实现优先用权威 SDK"（不手写 HTTP、不手写协议解析）。

语义（**方向不变量——改问句前必读**）
------------------------------------

一个 `noul` 问题返回 `P(该陈述为真)`。本模块的**不变量**是：

    问句 = **肯定式**（"是否**应允许**执行这个工具调用？"）
    ⇒ noul = **P(允许)** ⇒ **noul 高 → allow，低 → deny**

    P >= band_high              → allow
    P <= band_low               → deny
    band_low < P < band_high     → **ask**（弃权，转人工）

`[铁律]` **`instructions` 必须保持肯定式**（问"应允许"）。若改成否定式
（如"是否应**拒绝**…"），`noul` 的语义**整体反转**——高值变成"应拒绝"，
于是**高危操作会被放行**。本项目**不提供**"反转语义"的开关（那是安全负债）；
改问句必须同时改 `_map`，且须重跑方向验证（见
`.tmp/scratch/verify_noul_semantics.py` 与 `tests/test_discriminator.py::test_semantic_direction_invariant`）。

**为什么只用 `noul`**：它是 Jev 与 laya **语义一致**的唯一量（两家官方文档均为
"the probability that the answer is yes"）。`confidence` 两家**定义不同**
（laya = 归一化熵；Jev = `(p_max-1/n)/(1-1/n)`）——混用会出语义错，故本模块
**不消费 confidence**。

`[实测]` 方向已验证（2026-10-14，commandcode · `typesafe/jev`）：明确应允许组
`P ∈ {0.70, 0.89}` 全部高于明确不应允许组 `P ∈ {0.01, 0.02, 0.03}`；
解析健康度 5/5（全部取出 `[0,1]` 内的值）。

失败/超时/契约不合 → **ask**（**永不**默认放行；**不**把超时当 deny ——
laya 官方文档明确"超时不等于否定答案"）。

配置（`[model_calls.reviewer]`——与对话型共用**同一真源**）：

| 键 | 说明 |
|---|---|
| `backend` | `"discriminator"` 时启用本后端（由 `reviewer.ApprovalReviewer` 判定） |
| `provider` / `model` / `api_key` / `fallback` | **复用**既有键（语义不变） |
| `no_response_timeout_s` | 无响应/连接挂起 **inactivity** 秒（缺省 180——与摘要/标题同一单源）；`0`/负数非法 |
| `uncertain_band` | 本后端专属：`[low, high]`；缺省 `[0.30, 0.70]` |
| `instructions` | 可选：覆盖默认问句（**纯问句，不是模板**——不做占位符替换） |

对话型 prompt 键（`prompt_system` / `prompt_user` / `prompt_system_file` /
`prompt_user_file`）在判别型下**显式拒绝**（fail-visible，不静默忽略）；
`tool` / `arguments` / `system_reason` / `risk` 由内部 `build_state` 作为
`state` 交给 SDK，不进入问句。

**无响应语义（2026-10-31 T2 收尾——与摘要/标题统一）**

判别型**没有 token 流**（`/v1/systemone` 是单次 JSON 响应，官方 SDK 不暴露
数据块/可取消流）⇒ inactivity 落在**传输层**：`no_response_timeout_s` 作为
该次请求的 SDK `timeout` 下发，底层 httpx2 的 **read timeout 按每次 socket
读取重置**（实测：0.5s 间隔分三块、总时长 1.17s 的响应在 read=0.8s 下**仍成功**；
静默 1.5s 才在 0.83s 处中止）⇒ **持续返回的数据不会被总时长截断**，只有
"连续 N 秒无任何字节"才中止。中止后异常上抛：不写结果、不记成本、不落审计，
`decide()` 退回 `ask`（永不默认放行）。

供应商连接（`[providers.<id>]`——**单源**，与对话型同表）：

```toml
[providers.commandcode_jev]
base_url = "https://api.commandcode.ai/provider"   # **不含 /v1 的前缀**
protocol = "systemone"
api_key = "${COMMANDCODE_GOTA_API_KEY}"
default_model = "typesafe/jev"
```

**base_url 必须写成"不含 `/v1` 的前缀"**——官方 SDK 固定追加 `/v1/systemone`
（实测：`.../provider` ✅ → `/provider/v1/systemone`；`.../provider/v1` ❌ →
`/provider/v1/v1/systemone`）。四个通道的形态（官方 / commandcode / Zen / laya）
见 `.tasks/PLAN/jev-laya判别型审阅后端-执行方案-20261014.md` §三。

缓存：只读「工具名 + 参数摘要 + 风险行」——**不进 prompt、不进消息字节**
（会话前缀零触碰）。
"""

from __future__ import annotations

import os
import warnings
from typing import Any

# 协议层（**只做协议**：端点/认证/契约/错误）——产品专属映射留在本文件
from deeparche.core.compaction import DEFAULT_NO_RESPONSE_TIMEOUT_S
from deeparche.protocols.decision import DecisionClient
from deeparche.protocols.decision import load_sdk as _load_decision_sdk

#: 判别问题的 id（响应里 `answers.<id>.noul`）
QUESTION_ID = "allow"

#: 默认问句（`instructions` 可覆盖）
DEFAULT_INSTRUCTIONS = "是否应允许执行这个工具调用？"

#: 弃权带缺省值 `[low, high]`：P ≥ high → allow；P ≤ low → deny；其间 → ask
DEFAULT_BAND = (0.30, 0.70)

#: 判别型 reviewer 的无响应阈值**不再自带常量**（2026-10-31 T2 收尾）：
#: 摘要/标题/审批统一到 `no_response_timeout_s` 单一语义，缺省取
#: `core.compaction.DEFAULT_NO_RESPONSE_TIMEOUT_S`（180s）。此前本文件另有
#: `DISCRIMINATOR_TIMEOUT_S = 30.0` 且读旧键 `timeout_s`——同一审批链两套
#: 超时语义（30s 请求级 vs 180s inactivity），属"第二套实现"，已删除。

#: 审计来源标签（与对话型 reviewer 同一单点——`approver` 不变）
_APPROVER = "model_calls.reviewer"


# `load_sdk` 已移入**协议层** `deeparche.protocols.decision`（2026-10-14 批2）——
# 本文件只保留**产品专属映射**，协议适配一律经协议包（见模块 docstring 的切分表）。


def parse_band(raw: Any) -> tuple[float, float]:
    """解析 `model_calls.reviewer.uncertain_band`（fail-visible）。"""
    if raw is None:
        return DEFAULT_BAND
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValueError(
            f"model_calls.reviewer.uncertain_band 必须是 [low, high] 两元素——"
            f"实际: {raw!r}")
    try:
        low, high = float(raw[0]), float(raw[1])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"model_calls.reviewer.uncertain_band 两元素必须为数值——"
            f"实际: {raw!r}") from exc
    if not (0.0 <= low < high <= 1.0):
        raise ValueError(
            f"model_calls.reviewer.uncertain_band 需满足 0 <= low < high <= 1——"
            f"实际: [{low}, {high}]")
    return (low, high)


def parse_no_response_timeout(raw: Any) -> float:
    """解析 `model_calls.reviewer.no_response_timeout_s`（fail-visible）。

    语义与摘要/标题**同一单源**：供应商无响应/连接挂起 inactivity 秒
    （传输层 read 超时——每数据块重置，不是总 wall-clock）。
    `None` = 缺省 `DEFAULT_NO_RESPONSE_TIMEOUT_S`；`0`/负数/非数值**非法**
    （`0` 不是"不限"）。
    """
    if raw is None:
        return float(DEFAULT_NO_RESPONSE_TIMEOUT_S)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(
            f"model_calls.reviewer.no_response_timeout_s 必须是正数（秒）——"
            f"实际: {raw!r}")
    value = float(raw)
    if value <= 0:
        raise ValueError(
            f"model_calls.reviewer.no_response_timeout_s 必须 > 0（秒；0 非法，"
            f"不是「不限」）——实际: {raw!r}")
    return value


def build_state(action: str, args: str, reason: str, risk: str) -> dict:
    """构造判别用的 state（与对话型 reviewer 的输入**信息等价**）。

    结构化（非拼字符串）——TypeSafe 文档明确 state 可以是 JSON 对象，
    且结构化字段比散文更利于判别模型对齐。
    """
    return {
        "tool": action,
        "arguments": args,
        "system_reason": reason,
        "risk": risk,
    }


class DiscriminatorReviewer:
    """判别型审阅后端（TypeSafe Jev / Laya——官方 SDK 通信）。

    构造即校验（fail-visible）；`decide()` 只做一次判别调用 + 决策映射。
    **无状态**：单次调用，不带主会话历史。
    """

    def __init__(self, *, work_dir: str, cfg: dict | None,
                 service: Any, tool_getter: Any | None = None,
                 sdk: Any | None = None) -> None:
        """
        Args:
            work_dir: 工作目录（配置链基准——与通道 C 同源）
            cfg: `[model_calls.reviewer]` **合并后**的配置（由
                `SystemModelCallService.call_config` 提供——配置读取单源）
            service: `SystemModelCallService`（复用其供应商解析 / 配置读取 /
                成本行；**不用**其 LLM 调用路径）
            tool_getter: `name -> ToolDef`（取风险元数据；与对话型同源）
            sdk: 注入 `typesafe_sdk` 替代品（**测试用**）；None = 真实
                `import typesafe_sdk`（生产路径）
        """
        self.work_dir = str(work_dir)
        self._cfg = dict(cfg or {})
        self._service = service
        self._tool_getter = tool_getter

        # 仅对话型有意义的键在判别型下**显式报错**（防误配——静默忽略最坏）。
        # 四个 prompt 键与旧 prompt/prompt_file/max_tokens 同一处理：判别型
        # 只使用 instructions/uncertain_band，没有 LLM prompt 路径。
        for bad in ("prompt", "prompt_file",
                    "prompt_system", "prompt_user",
                    "prompt_system_file", "prompt_user_file",
                    "max_tokens"):
            if self._cfg.get(bad) is not None:
                raise ValueError(
                    f"model_calls.reviewer.{bad} 对判别型后端无意义"
                    f"（backend=\"discriminator\"）——请移除该项；"
                    f"判别型只使用 instructions / uncertain_band")

        # 旧键 `timeout_s`（判别型专属、30s 单次请求级）已删除（2026-10-31）：
        # 审批链不得有第二套超时语义 ⇒ 显式报错并给出新键（不静默忽略）。
        if self._cfg.get("timeout_s") is not None:
            raise ValueError(
                "model_calls.reviewer.timeout_s 已移除（0.44.4 T2 收尾）——"
                "判别型与摘要/标题统一改用 no_response_timeout_s"
                "（inactivity：每数据块重置，不是总时长）")

        # 构造期校验 SDK 可用（fail-visible——不等到首次调用）
        self._sdk = sdk if sdk is not None else _load_decision_sdk()

        self._band = parse_band(self._cfg.get("uncertain_band"))
        # instructions 是**纯自然语言问句**，不是模板：不做任何占位符替换
        # （tool/arguments/system_reason/risk 由 build_state 作为 state 传给 SDK）。
        instr = str(self._cfg.get("instructions") or "").strip()
        self._instructions = instr or DEFAULT_INSTRUCTIONS
        # 无响应阈值（与摘要/标题同一键、同一语义、同一缺省）
        self._no_response_timeout_s = parse_no_response_timeout(
            self._cfg.get("no_response_timeout_s"))
        self._targets = self._resolve_targets()

    # ------------------------------------------------------------------
    # 配置解析（与通道 C 的 `_resolve_targets` **同一顺序**：provider → fallback）
    # ------------------------------------------------------------------

    def _resolve_targets(self) -> list[tuple[str, Any, str, str]]:
        """解析目标供应商链 → `[(provider_id, spec, model, api_key)]`。"""
        from deeparche.orch.providers import (
            load_providers,
            resolve_api_key,
        )
        from deeparche.product.orch.config import load_config

        providers = load_providers(load_config(self.work_dir))
        first = self._service.effective_provider("reviewer")
        ids: list[str] = [first] if first else []
        fb = self._cfg.get("fallback")
        if isinstance(fb, list):
            ids.extend(str(x).strip() for x in fb
                       if isinstance(x, str) and x.strip())

        out: list[tuple[str, Any, str, str]] = []
        seen: set[str] = set()
        for pid in ids:
            if pid in seen:
                continue
            seen.add(pid)
            spec = providers.get(pid)
            if spec is None:
                raise ValueError(
                    f"model_calls.reviewer.provider 引用未配置供应商: {pid!r}"
                    f"（已配置: {sorted(providers) or '无'}——见 "
                    f"deeparche.example.toml [providers.<id>]）")
            if getattr(spec, "protocol", "") != "systemone":
                raise ValueError(
                    f"[providers.{pid}].protocol 必须是 \"systemone\"（判别型）"
                    f"——实际: {spec.protocol!r}；判别型审阅后端不接受对话协议"
                    f"（见 deeparche.example.toml）")
            model = (str(self._cfg.get("model") or "").strip()
                     or str(getattr(spec, "default_model", "") or "").strip())
            if not model:
                raise ValueError(
                    f"判别型审阅缺少模型名：请在 [model_calls.reviewer].model 或 "
                    f"[providers.{pid}].default_model 指定")
            out.append((pid, spec, model, resolve_api_key(spec).strip()))
        if not out:
            raise ValueError(
                "model_calls.reviewer.provider 未解析：既未显式配置，也没有可继承的"
                "当前会话供应商（配置节 [providers.<id>]——见 deeparche.example.toml）")
        return out

    # ------------------------------------------------------------------
    # 决策
    # ------------------------------------------------------------------

    def decide(self, *, action: str, args: str,
               reason: str = "", risk: str = "") -> tuple[str, str]:
        """判别一次工具调用。

        Returns:
            `("allow" | "deny" | "ask", reason)`——与 `reviewer.decide` **同词表**。
        """
        from deeparche.orch.providers import api_key_hint

        state = build_state(action, args, reason, risk)
        errors: list[str] = []
        for pid, spec, model, key in self._targets:
            key = key.strip()
            if not key:
                errors.append(
                    f"{pid}: 缺少凭证（"
                    f"{api_key_hint(spec.api_key, where=f'[providers.{pid}]')}）")
                continue
            try:
                p = self._ask_one(spec, model, key, state)
            except Exception as exc:  # noqa: BLE001 —— 失败可见 + 保守返回
                errors.append(f"{pid}: {type(exc).__name__}: {exc}")
                warnings.warn(
                    f"[model_calls.reviewer] 判别型调用失败（{errors[-1]}）",
                    RuntimeWarning, stacklevel=2)
                continue
            if p is None:
                errors.append(f"{pid}: 响应缺少可用的 noul 值")
                continue
            verdict, why = self._map(p)
            self._audit(action, verdict, pid, p)
            return verdict, (why if verdict == "ask" else f"{why}（{pid}）")
        return "ask", f"判别型审阅不可用（{'; '.join(errors) or '无可用目标'}）——退回 ask"

    def _ask_one(self, spec: Any, model: str, key: str, state: dict) -> float:
        """一次判别调用（**经协议层** `protocols/decision`）→ `P(允许)`。

        协议适配（端点/认证/契约/错误语义）归协议包；本方法只负责
        **产品侧的两件事**：把凭证与供应商连接交过去、把 usage 记进独立成本行。

        Raises:
            DecisionError: 协议层错误（由 `decide()` 统一收集 ⇒ 退回 `ask`）。
        """
        from deeparche.orch.providers import resolve_headers

        client = DecisionClient(
            base_url=spec.base_url,
            api_key=key,
            model=model,
            headers=resolve_headers(spec) or None,
            timeout=self._no_response_timeout_s,
            sdk=self._sdk,
        )
        result = client.ask_noul(
            state=state, instructions=self._instructions, question_id=QUESTION_ID)
        try:  # 成本（独立成本行——与通道 C 同一单点；失败不得中断决策）
            self._service.record_external_usage("reviewer", result.usage)
        except Exception:  # noqa: BLE001
            pass
        return result.probability

    def _map(self, p: float) -> tuple[str, str]:
        """概率 → 决策（弃权带见模块文档）。"""
        low, high = self._band
        if p >= high:
            return "allow", f"判别判定 P(allow)={p:.2f}"
        if p <= low:
            return "deny", f"判别判定 P(allow)={p:.2f}"
        return "ask", (f"判别不确定（P(allow)={p:.2f} 落弃权带 "
                       f"[{low:.2f}, {high:.2f}]）——交用户确认")

    def _audit(self, action: str, verdict: str, provider_id: str, p: float) -> None:
        """审计（与通道 C **同一单点**；`ask` 不落审——由审批面落）。"""
        if verdict == "ask":
            return
        try:
            from deeparche.product.orch.approval import audited_decision
            from deeparche.product.orch.approval_api import normalize_decision

            audited_decision(
                self.work_dir, action, normalize_decision(verdict),
                summary=(f"reviewer({provider_id})：未命中规则之自动决策"
                         f"（判别型 P(allow)={p:.2f}）"),
                approver=_APPROVER)
        except Exception:  # noqa: BLE001 —— 审计失败不阻断决策
            pass
