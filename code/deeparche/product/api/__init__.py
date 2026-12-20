"""
deeparche.product.api —— 产品服务契约（多前端稳定面）。

稳定面分层（单一权威见 `CONTRACT.md`）：
- **Tier 1（渠道/服务推荐面）** `ProductRuntime`：装配 + 会话 + 命令 + 回合 +
  成本，回调注入（emit/confirm/select/on_event/on_approval）、零展示依赖——
  CLI/WebUI/服务/批处理同构复用（B3 2026-09-12）。审批回调是单参
  `on_approval(ApprovalInfo)`（DEC-000126 D2）。
- **Tier 2（受支持的进阶低层面）** `AssemblyConfig` / `assemble_session` /
  `ProductSessionAssembler`：自定义装配与子代理装配；不是渠道日常入口，
  但属于产品稳定面，第三方/高级前端可按契约使用。
- **Tier 3（内部）** `product.orch.*` 其余实现：不承诺外部稳定。

`register_commands / CommandContext / command_context_from` 是业务命令注册与
上下文桥接（实现单源 `product/orch/actions.py`）。事件/流契约已上收平台
（`deeparche.orch.service`）——经本包可直接 import 或从 `orch.service` 取
（同一对象）。

展示层（含 CLI）推荐依赖本包；确需自定义装配时使用 Tier 2；不反向依赖
`product.cli`。
"""

from deeparche.product.api.commands import (
    CommandContext,
    command_context_from,
    dispatch_command,
    register_commands,
)


def reload_workspace(*, target: str, rebuild, current: str = "") -> dict:
    """reload 序列稳定入口；rebuild 由宿主提供（API 薄包装）。"""
    from deeparche.product.orch.reload import reload_workspace as _seq
    return _seq(target=target, rebuild=rebuild, current=current)


from deeparche.product.api.runtime import ProductRuntime
from deeparche.product.api.display import (
    ApprovalInfo,
    Attachment,
    AttachmentError,
    AttachConflict,
    CompactionOperationView,
    compaction_operation_view,
    compaction_operations_from_events,
    CostComponentInfo,
    CostReportInfo,
    CostStepsPage,
    CostTurnsPage,
    EventBatch,
    EventEnvelope,
    HistoryPage,
    MoneyInfo,
    PermissionDenied,
    PricingInfo,
    record_turn_timing,
    SessionNotOpen,
    SessionRef,
    Snapshot,
    StaleGeneration,
    ToolTimingView,
    TurnCostInfo,
    TurnTimingView,
    turn_timing_view,
    UsageInfo,
)
from deeparche.product.api.owner import OpenResult, RuntimeOwner
from deeparche.product.orch.assembly import (
    AssemblyConfig,
    ProductSessionAssembler,
    assemble_session,
)

__all__ = [
    "ProductRuntime",
    "ApprovalInfo",
    "Attachment",
    "AttachmentError",
    "AttachConflict",
    "CompactionOperationView",
    "compaction_operation_view",
    "compaction_operations_from_events",
    "CostComponentInfo",
    "CostReportInfo",
    "CostStepsPage",
    "CostTurnsPage",
    "EventBatch",
    "EventEnvelope",
    "HistoryPage",
    "MoneyInfo",
    "OpenResult",
    "PermissionDenied",
    "PricingInfo",
    "record_turn_timing",
    "RuntimeOwner",
    "SessionNotOpen",
    "SessionRef",
    "Snapshot",
    "StaleGeneration",
    "ToolTimingView",
    "TurnCostInfo",
    "TurnTimingView",
    "turn_timing_view",
    "UsageInfo",
    "AssemblyConfig",
    "assemble_session",
    "ProductSessionAssembler",
    "CommandContext",
    "command_context_from",
    "dispatch_command",
    "register_commands",
    "reload_workspace",
]
