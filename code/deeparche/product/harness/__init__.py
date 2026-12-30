"""`deeparche.product.harness`：唯一渠道公共 PyAPI（PLAN-000406 §15.6）。

本包是产品层**公共 facade**——渠道/CLI 只依赖这里，不直接依赖
`ProductRuntime` / `CommandContext` / 内部 `product.orch` 实现。

    from deeparche.product.harness import HarnessService, SessionRef

    service = HarnessService("/path/to/workspace")
    handle = service.session.open(SessionRef("/path/to/workspace", sid, 0))
    service.turn.run(handle, "你好")
    service.session.close(handle)

分层（实现仍在 product 层，本包只组合）：

    workspace/session 结构      -> product.orch WorkspaceService/SessionService
    open/resume/close/create    -> product.host HarnessHost + ProductRuntime
    fork/workspace.use          -> 既有 fork_session / reload_workspace 单源
    bootstrap                   -> 启动前只读投影（不建 runtime/journal）
    turn.submit/run/stream      -> 现有 InputQueue + run_turn（DisplayEvent 流）
    turn.stream.accepted        -> 入队结果（返回流对象前可见；迭代用法不变）
    turn.drive                  -> 驱动已入队 FIFO 队首（user_text 事件 /
                                   command 结果；不 enqueue、不跳队）
    driver lease                -> stream/drive/run 同会话单 driver；
                                   第二个 -> HarnessError("turn_busy")
    queue.create/get/list/...   -> InputQueue 公共 CRUD（唯一业务队列；
                                   create 仅 user_text/command；in_flight 只读；
                                   list 与 list_items 同形同源 =
                                   PageResult[QueueItemInfo, QueuePageMeta]；
                                   get 与页内条目同一 QueueItemInfo 形状；
                                   turn.status pending 首页同形有界）
    turn.run(on_event=...)      -> 透传现有 DisplayEvent 回调
    on_approval(ApprovalInfo)   -> 单参审批回调（身份+展示；无五参门面）
    command.execute             -> 现有命令注册表/handler/审计（CommandOutcome）
    startup/capabilities        -> 当前运行时只读投影（含 agent_options/
                                   model_efforts/providers/media）
    event/queue/approval/
    attachment/config/cost/
    input_history               -> 现有 ProductRuntime 单源
                                   （config.backups 游标分页为
                                     PageResult[dict, EntityPageMeta]；
                                      input_history 已有 200 条/1MB 硬上限，不分页）
    session.read / SessionReadHandle -> 三档只读连接（字段仅
                                   session_ref/mode/live/runtime_attached）：
                                   durable (F,F)、feed-live (T,F)、
                                   runtime-live (T,T)；durable 仅支持
                                   session.state/show 与 event.snapshot/
                                   history/since/detail；feed-live 另支持
                                   event.follow，runtime-only 读统一
                                   read_only_live_unavailable（details
                                   feed_only=True），session.close 仅释放自身
                                   feed 订阅；runtime-live 复用
                                   Attachment.role=observer（无 lease、不组装
                                   tools/模型），支持现有只读 Harness API 与
                                   event.follow；mutation 统一 read_only；
                                   event.stream 保持原样（有限/轮询/EventLog 单源）
    HarnessHost                  -> 进程级共享只读入口（公开导出）：组合方
                                   创建一个 Host 并显式传给同进程多个
                                   HarnessService(..., host=shared_host)；
                                   Host 内含 live feed 注册表（键
                                   canonical_work_dir + session_id，精确查找、
                                   不枚举/不跨 root/无公开列表；只定位不授权）；
                                   未共享 Host 各自隔离并回退 durable；
                                   运行中 child（background/nested/fork/resume）
                                   启动即注册 feed + 最小 durable meta/index，
                                   session.read(child) → (T,F)+event.follow，
                                   同 Host 已打开 child runtime 仍 (T,T)
    event.follow / LiveEvent     -> 同进程实时只读事件流（durable 原 EventLog
                                   seq + ephemeral live_seq/durable_anchor_seq）；
                                   durable (F,F) 报 read_only_live_unavailable；
                                   ring/订阅有界，慢消费不阻塞 writer，
                                   游标过期/缺口 resync_required，generation
                                   切换 stale_generation；不是 HTTP/SSE/Auth/跨进程
    state.list/read/watch        -> 只读工具持久化的会话 `.state/`（StateRecord/
                                   MetadataView/StateWatch）；与
                                   `session.state`（会话运行态/索引投影）不同；
                                   无 write/delete、无模型事件/自动 UI 推送；
                                   list/watch 只给元数据，read 返回完整 data
    approval.publish/wait       -> 既有 approval_pending/FileApprovalBus 单源
                                   （请求方侧 transport；审计内部完成）
    approval.audit_local        -> 本地确认审计（audit_decision 单源；不发总线）
    agents.options              -> agent 预设 live 只读投影（每次调用重扫）
    media.capabilities/build    -> 既有 model_config + build_media_parts 单源
    input                       -> T6 InputAttachmentService（对话输入附件）

附件媒体（DEC-000128）：`turn.*` 的 `attachment_media` 默认 `path`（所有附件
文本路径块）；显式 `auto` 才在 turn 组装期按模型 capabilities 生成 media_parts。
渠道工具（`channel.toml [channel].tools`）的解析/安装/卸载/回滚归
`product.process`（E5 经 runtime_factory/宿主装配落地）；本 facade 只消费
已初始化 runtime，不提供 channel tools 构造绑定或 install/uninstall 面。

范围外（显式 `unsupported_capability`，不伪造）：运行时 attachment 的
list/storage/cleanup、turn idempotency。网络 HTTP/SSE/Auth 不属于
Harness PyAPI；对话输入附件（attach/drop/storage/cleanup）走 `input.*`，
不是通用文件管理器。
"""

from __future__ import annotations

from deeparche.product.harness.bootstrap import BootstrapInfo, bootstrap
from deeparche.product.harness.cmd_service import CommandService
from deeparche.product.orch.approval_api import (
    APPROVAL_LIST_DEFAULT_LIMIT,
    APPROVAL_LIST_MAX_LIMIT,
)
from deeparche.product.orch.config_manager import (
    CONFIG_BACKUPS_DEFAULT_LIMIT,
    CONFIG_BACKUPS_MAX_LIMIT,
)
from deeparche.product.orch.input_queue import (
    QUEUE_LIST_DEFAULT_LIMIT,
    QUEUE_LIST_MAX_LIMIT,
)
from deeparche.product.orch.session_service import (
    SESSION_LIST_DEFAULT_LIMIT,
    SESSION_LIST_MAX_LIMIT,
)
from deeparche.product.orch.workspace_service import (
    WORKSPACE_LIST_DEFAULT_LIMIT,
    WORKSPACE_LIST_MAX_LIMIT,
)
from deeparche.product.harness.contracts import (
    UNSUPPORTED_CAPABILITIES,
    AgentInfo,
    ApprovalDecisionInfo,
    ApprovalInfo,
    ApprovalRequestSpec,
    ApprovalTicketInfo,
    Attachment,
    CapabilitiesInfo,
    CleanupInfo,
    CommandInfo,
    CommandOutcome,
    CommandOutput,
    CommandResultInfo,
    CompactionInfo,
    ConfigPathInfo,
    ConfigSourceInfo,
    CostComponentInfo,
    CostReportInfo,
    HarnessError,
    InputAttachmentRef,
    InputStorageInfo,
    LiveEvent,
    McpServerInfo,
    MediaBuildInfo,
    MediaCapabilities,
    ModelEffortsInfo,
    MoneyInfo,
    PricingInfo,
    PresetInfo,
    ProviderInfo,
    QueueAccepted,
    QueueItemInfo,
    QueueItemResult,
    SessionCopyInfo,
    SessionDeleteInfo,
    SessionDetail,
    SessionHandle,
    SessionReadHandle,
    SessionInfo,
    SessionRef,
    SessionRestoreInfo,
    SessionRuntimeState,
    SessionSkipInfo,
    SessionState,
    SkillCapability,
    StartupInfo,
    TargetRow,
    TurnAccepted,
    TurnCostInfo,
    TurnInput,
    TurnResultInfo,
    UsageInfo,
    TurnStatus,
    WorkspaceBinding,
    WorkspaceCreateInfo,
    WorkspaceInfo,
    WorkspaceStartupTrust,
    WorkspaceTrustInfo,
)
from deeparche.product.harness.page import (
    BoundedView,
    CompletionView,
    CostPageMeta,
    EntityPageMeta,
    EventPageMeta,
    InteractionPageMeta,
    InteractionUnit,
    MetadataView,
    PageCursor,
    PageMeta,
    PageResult,
    QueuePageMeta,
    SessionPageMeta,
)
from deeparche.product.harness.service import HarnessService
from deeparche.product.host.harness_host import HarnessHost
from deeparche.product.harness.state_access import (
    StateAccessService,
    StateRecord,
)
from deeparche.product.harness.state_watch import (
    StateChange,
    StateWatch,
    StateWatchConfig,
    StateWatchHub,
    get_default_state_watch_hub,
)
from deeparche.product.api.display import (
    EventEnvelope,
    Snapshot,
)

__all__ = [
    "AgentInfo",
    "ApprovalDecisionInfo",
    "ApprovalInfo",
    "ApprovalRequestSpec",
    "ApprovalTicketInfo",
    "Attachment",
    "BootstrapInfo",
    "BoundedView",
    "CapabilitiesInfo",
    "CleanupInfo",
    "CommandInfo",
    "CommandOutcome",
    "CommandOutput",
    "CommandResultInfo",
    "CommandService",
    "CompactionInfo",
    "CompletionView",
    "ConfigPathInfo",
    "ConfigSourceInfo",
    "CostComponentInfo",
    "CostPageMeta",
    "CostReportInfo",
    "EntityPageMeta",
    "EventEnvelope",
    "EventPageMeta",
    "HarnessError",
    "HarnessHost",
    "HarnessService",
    "InputAttachmentRef",
    "InputStorageInfo",
    "InteractionPageMeta",
    "InteractionUnit",
    "LiveEvent",
    "McpServerInfo",
    "MediaBuildInfo",
    "MediaCapabilities",
    "MetadataView",
    "ModelEffortsInfo",
    "MoneyInfo",
    "PageCursor",
    "PageMeta",
    "PageResult",
    "PricingInfo",
    "PresetInfo",
    "ProviderInfo",
    "QueueAccepted",
    "QueueItemInfo",
    "QueueItemResult",
    "QueuePageMeta",
    "SessionCopyInfo",
    "SessionDeleteInfo",
    "SessionDetail",
    "SessionHandle",
    "SessionReadHandle",
    "SessionInfo",
    "SessionPageMeta",
    "SessionRef",
    "SessionRestoreInfo",
    "SessionRuntimeState",
    "SessionSkipInfo",
    "SessionState",
    "SkillCapability",
    "Snapshot",
    "StartupInfo",
    "StateAccessService",
    "TargetRow",
    "StateChange",
    "StateRecord",
    "StateWatch",
    "StateWatchConfig",
    "StateWatchHub",
    "get_default_state_watch_hub",
    "TurnAccepted",
    "TurnCostInfo",
    "TurnInput",
    "TurnResultInfo",
    "TurnStatus",
    "UsageInfo",
    "UNSUPPORTED_CAPABILITIES",
    "WorkspaceBinding",
    "WorkspaceCreateInfo",
    "WorkspaceInfo",
    "WorkspaceStartupTrust",
    "WorkspaceTrustInfo",
    "SESSION_LIST_DEFAULT_LIMIT",
    "SESSION_LIST_MAX_LIMIT",
    "WORKSPACE_LIST_DEFAULT_LIMIT",
    "WORKSPACE_LIST_MAX_LIMIT",
    "QUEUE_LIST_DEFAULT_LIMIT",
    "QUEUE_LIST_MAX_LIMIT",
    "APPROVAL_LIST_DEFAULT_LIMIT",
    "APPROVAL_LIST_MAX_LIMIT",
    "CONFIG_BACKUPS_DEFAULT_LIMIT",
    "CONFIG_BACKUPS_MAX_LIMIT",
    "bootstrap",
]