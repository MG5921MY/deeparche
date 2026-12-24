"""审批 reviewer 决策器（产品——**通道 C `reviewer` Spec**；批 S1 迁移 2026-09-23）。

**迁移说明（S1）**：内部实现改为 `SystemModelCallService.invoke("reviewer")`
（通道 C 单源——强制 JSON 输出、独立成本行）；本模块退化为**薄包装**：
`decide()` 签名与决策链**零变化**。

**后端选择（2026-10-14）**：`[model_calls.reviewer].backend` 二选一——

- `"llm"`（默认）：通道 C **对话型**（现状，逐字不变）；
- `"discriminator"`：**判别型**——TypeSafe Jev / Laya 的 `/v1/systemone` 契约，
  走官方 `typesafe-sdk`（`model_calls/discriminator.py`），**不经通道 C**。

**`decide()` 的签名与返回词表对两种后端完全相同**（`allow` / `deny` / `ask`）
——调用方（checker / 审批链 / 审计）零感知。

语义（用户定稿——不得偏离）：

    single [permissions].rules allow/deny → unmatched ask
      → 未命中 → [approval].enabled ?
           false → allow（现语义）
           true  → reviewer 启用？（唯一真源 `[model_calls.reviewer].enabled`）
                false → ask（现语义）
                true  → invoke("reviewer") → allow | deny | ask
                     失败/超时/解析失败 → **ask**（禁止默认 allow）

硬规则：
- **仅未命中 rules** 进入 reviewer（本模块只被 checker 的 ask 结果调用——
  deny/allow 永不进入）；
- `enabled=false` **完全不介入**（`from_config` 返回 None——包装器不安装）；
- 无状态：单次调用，不带主会话历史；
- **不是** subagent 工具；**不进** `list_schemas`/tools JSON；
- 审计经既有单点 `audited_decision`（通道 C 落——approver=`model_calls.reviewer`）；
  `ask` 不落审（用户决策由既有审批面落）；
- 缓存：独立请求（独立 LLM 调用）——不改主会话 system/tools 字节。

配置（**唯一真源 `[model_calls.reviewer]`**——deeparche.toml；旧
`[approval.reviewer]` 已删除，出现即 SpecError）。作用域：agent 提供
`[model_calls]`（section 级覆盖）时，reviewer 与该作用域的 summarize/title
共用**同一个** `SystemModelCallService`（start / `/agent` 切换 / 子代理自动
跟随；不新建第二服务）：

| 键 | 说明 |
|----|------|
| `enabled` | 默认 false（不介入）；true 且 `[approval].enabled` 时才生效 |
| `provider` | 缺省 = **当前会话供应商**（与 `model` **成对**——2026-10-16 裁定）；显式写则用它 |
| `model` | 缺省 = **当前会话模型**（与 `provider` **成对**——2026-10-16 裁定；2026-10-19 补齐本通道）。二者都不写时**跟随会话**，而非落到供应商 `default_model` |
| `api_key` | 缺省 = 该供应商 `api_key`（**凭证只从环境读**） |
| `prompt_system` / `prompt_system_file` | system 层覆盖（二选一；身份/安全基线/输出契约，**禁止数据占位符**）——**仅 `backend="llm"`** |
| `prompt_user` / `prompt_user_file` | user 层覆盖（二选一；占位符 {tool}/{args}/{reason}/{risk}）——**仅 `backend="llm"`** |
| `fallback` | 备用**供应商** id 列表（按序重试；全失败仍 → ask） |
| `no_response_timeout_s` | 无响应/连接挂起 **inactivity**（秒；缺省 180 单源）——**两种后端同一语义**：LLM 型落 SDK read 超时，判别型落其传输层 read 超时（每数据块重置，不是总时长） |
| `max_tokens` | 仅 `backend="llm"`：输出上限（缺省 = 目标模型配置）；判别型配它 → 构造期报错 |
| `backend` | `"llm"`（默认，通道 C 对话型）/ `"discriminator"`（判别型——官方 SDK） |
| `uncertain_band` | 仅判别型：`[low, high]`；P(allow) 落带内 → ask（默认 `[0.30, 0.70]`） |
| `instructions` | 仅判别型：覆盖默认问句 |

无配置 API key / 调用失败 / 超时 / 输出不符合 JSON 契约 → **ask** + 可见警告
（不静默、**永不默认放行**）。配置非法 → 构造期 ValueError（fail-visible；
错误信息含完整键路径 `model_calls.reviewer.*`）。
"""

from __future__ import annotations

import warnings
from typing import Any

from deeparche.product.orch.model_calls import SystemModelCallService

_SPEC_NAME = "reviewer"


class ApprovalReviewer:
    """reviewer 决策器（无状态单次调用）。

    构造即校验（fail-visible）；`decide()` 只做一次调用 + 决策映射——
    调用路径由 `backend` 决定（通道 C 对话型 / 判别型官方 SDK）。
    """

    def __init__(self, *, work_dir: str, cfg: dict | None = None,
                 service: SystemModelCallService | None = None,
                 include_user: bool = True,
                 tool_getter: Any | None = None) -> None:
        self.work_dir = str(work_dir)
        # 工具定义取值（`name -> ToolDef`）——决策时取风险元数据（只读/写/网/执行
        # + 等级）传给模型：**这是事实，不是让模型猜**（2026-10-03 用户实测：
        # 只给工具名时 reviewer 会把 `file_read ..` 也拒掉）
        self._tool_getter = tool_getter
        self._service = service or SystemModelCallService(
            self.work_dir, include_user=include_user,
            overrides=({_SPEC_NAME: cfg} if cfg else None))
        # 构造期校验（配置非法 → SpecError(fail-visible)；不建连/不读密钥）
        self._service.validate(_SPEC_NAME)

        # 后端选择（2026-10-14）：判别型走 TypeSafe 官方 SDK（**不经通道 C**）。
        # 配置读取经 `service.call_config`——**单源**（唯一真源
        # `[model_calls.reviewer]` + overrides；旧别名已删除）。
        self._discriminator = None
        cfg_all = self._service.call_config(_SPEC_NAME)
        if str(cfg_all.get("backend", "llm")).strip().lower() == "discriminator":
            from deeparche.product.orch.model_calls.discriminator import (
                DiscriminatorReviewer,
            )
            self._discriminator = DiscriminatorReviewer(
                work_dir=self.work_dir, cfg=cfg_all,
                service=self._service, tool_getter=tool_getter)

    # ------------------------------------------------------------------
    # 装配（按定稿决策链判定是否安装 reviewer）
    # ------------------------------------------------------------------

    @classmethod
    def from_config(cls, work_dir: str, *,
                    require_approval: bool | None = None,
                    include_user: bool = True,
                    enabled_override: bool | None = None,
                    fallback_provider: Any = "",
                    fallback_model: Any = "",
                    tool_getter: Any | None = None,
                    model_calls_service: SystemModelCallService | None = None,
                    ) -> ApprovalReviewer | None:
        """读配置并按定稿决策链判定是否安装 reviewer（None = 不介入）。

        - `[approval].enabled`（或显式覆盖）为 false → None（现语义）；
        - reviewer `enabled` 非 true → None（完全不介入；唯一真源
          `[model_calls.reviewer].enabled`；旧别名已删除）；
        - 均满足 → 构造（配置非法 → ValueError fail-visible）。

        `model_calls_service`（0.50.0 Phase 2 closeout）：传入**当前作用域**的
        共享服务（主代理 start / `/agent` 切换后的同一实例 / 子代理自己的
        child 服务）时，enabled/配置读取/invoke/fallback 全部走它——agent
        提供 `[model_calls]` section 覆盖即在此生效。不传 = 旧行为（本类自建服务，
        读磁盘全局节）。

        `fallback_provider`（2026-10-03 T7）：未配 `[model_calls.reviewer].provider`
        时继承的**当前会话供应商**——可传 `str` 或 `Callable[[], str]`（live 取值，
        会话内切供应商后跟随）；`make_checker` 传的是后者。传入共享服务时
        该继承源由共享服务自身持有（不再另建）。

        `fallback_model`（2026-10-19）：未配 `model` 时继承的**当前会话模型**——
        与 `fallback_provider` **成对**（2026-10-16 用户裁定：「供应商继承与模型继承
        必须成对才叫继承会话」）。此前 reviewer 只接了供应商继承 ⇒ 落该供应商的
        `default_model`，与 title/summarize 两条通道不一致。

        `enabled_override`（2026-09-29——`/approval mode reviewer` 会话级切换）：
        - None：完全按配置（默认——与历史行为逐字节一致）；
        - False：强制不介入（`/approval mode manual|full` 时用）；
        - True：强制构造（配置未启用也构造，**可见告警**；运行期不可用 →
          决策退回 ask——沿用"永不默认放行"的既有语义）。
        """
        from deeparche.orch.approval import load_permission_config
        from deeparche.product.orch.approval import permission_sources

        cfg_all = load_permission_config(
            permission_sources(work_dir, include_user=include_user))
        approval_cfg = cfg_all.get("approval") or {}
        enabled = (require_approval if require_approval is not None
                   else bool(approval_cfg.get("enabled", False)))
        if enabled_override is False:
            return None
        if not enabled:
            if enabled_override is not True:
                return None
            enabled = True              # /approval mode reviewer：显式要求 → 继续构造
        if model_calls_service is not None:
            service = model_calls_service
        else:
            service = SystemModelCallService(
                work_dir, include_user=include_user,
                fallback_provider=fallback_provider,
                fallback_model=fallback_model)
        if not service.is_enabled(_SPEC_NAME):
            if enabled_override is not True:
                return None
            warnings.warn(
                "reviewer 未配置（`[model_calls.reviewer]` 缺省）——"
                "本次 `/approval mode reviewer` 的未命中决策将**退回 ask**（不静默放行）；"
                "请在 deeparche.toml 配置 `[model_calls.reviewer]` "
                "(enabled/provider/model)",
                RuntimeWarning, stacklevel=2)
        return cls(work_dir=work_dir, service=service, tool_getter=tool_getter)

    def is_enabled(self) -> bool:
        """当前生效 `[model_calls.reviewer].enabled`（共享服务时随 agent 切换）。"""
        return self._service.is_enabled(_SPEC_NAME)

    # ------------------------------------------------------------------
    # 决策（单次调用——无状态；签名与返回零变化）
    # ------------------------------------------------------------------

    def decide(self, action: str, resources: list, *,
               base_reason: str = "") -> tuple[str, str]:
        """reviewer 决策（仅未命中 rules 的 ask 场景调用）。

        Returns:
            ("allow" | "deny" | "ask", reason)
        """
        args_summary = ", ".join(
            f"{getattr(r, 'kind', '?')}:{getattr(r, 'pattern', '?')}"
            for r in (resources or [])) or "（无）"
        from deeparche.product.orch.tool_risk import risk_line
        tool_def = None
        if self._tool_getter is not None:
            try:
                tool_def = self._tool_getter(action)
            except Exception:   # noqa: BLE001 —— 取不到定义 = 风险未知（不阻断决策）
                tool_def = None
        risk = risk_line(tool_def)
        if self._discriminator is not None:
            # 判别型后端（TypeSafe 官方 SDK——不经通道 C）；返回词表与下方同一契约
            return self._discriminator.decide(
                action=action, args=args_summary,
                reason=base_reason or "", risk=risk)
        result = self._service.invoke_detailed(
            _SPEC_NAME, tool=action, args=args_summary,
            reason=base_reason or "", risk=risk)
        if not result.ok:
            err = result.error or "失败"
            if "凭证" in err or "不可用" in err:
                # 与批2 同文案（enabled=true 但不可用——可见警告 + ask）
                warnings.warn(
                    f"[审批] reviewer 已启用但不可用（{err}）——退回 ask",
                    RuntimeWarning, stacklevel=2)
                return "ask", f"reviewer 不可用（{err}）"
            return "ask", f"reviewer {err}——退回 ask"
        value = result.value if isinstance(result.value, dict) else {}
        decision = str(value.get("decision") or "ask").strip().lower()
        if decision == "ask":
            return "ask", "reviewer 交由用户确认"
        if decision not in ("allow", "deny"):
            return "ask", "reviewer 输出无法识别——退回 ask"
        return decision, f"reviewer 判定（{result.provider}）"
