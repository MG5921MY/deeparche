"""Harness 契约：read_only/live=False/能力矩阵/跨进程只读句柄。

2026-12-07 T4（PLAN-000406 §15.6 / §18）：`deeparche.product.harness` 是唯一渠道
公共 PyAPI。本模块只定义**数据与错误**，不含任何业务：

- 值对象复用 `product.api.display` 的稳定 DTO（`SessionRef` / `Attachment` /
  `Snapshot` / `EventEnvelope`）与 T6 InputAttachment 的
  `InputAttachmentRef` / `InputStorageInfo` / `CleanupInfo` / `TurnInput`
  ——不复制第二套；
- 错误统一为 `HarnessError`（稳定 `code` + 可展示 `message` + 可选
  `details`），不把 Python traceback / 内部类名当协议；
- 当前**没有底层能力**的方法登记在 `UNSUPPORTED_CAPABILITIES`，由服务面
  以 `unsupported_capability` 显式拒绝（不伪造、不空实现）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from deeparche.product.api.display import (
    ApprovalInfo, Attachment, CostComponentInfo, CostReportInfo,
    EventEnvelope, MoneyInfo, PricingInfo, SessionRef, TurnCostInfo,
    UsageInfo)
from deeparche.product.harness.page import (
    PageResult,
    QueuePageMeta,
)
from deeparche.product.orch.input_attachment import (
    CleanupInfo,
    InputAttachmentRef,
    InputStorageInfo,
    TurnInput,
)

__all__ = [
    "AgentInfo",
    "ApprovalDecisionInfo",
    "ApprovalInfo",
    "ApprovalRequestSpec",
    "ApprovalTicketInfo",
    "Attachment",
    "CapabilitiesInfo",
    "CleanupInfo",
    "CommandInfo",
    "CommandOutcome",
    "CostComponentInfo",
    "CostReportInfo",
    "MoneyInfo",
    "PricingInfo",
    "TurnCostInfo",
    "UsageInfo",
    "CommandOutput",
    "CommandResultInfo",
    "CompactionInfo",
    "ConfigPathInfo",
    "ConfigSourceInfo",
    "HarnessError",
    "InputAttachmentRef",
    "InputStorageInfo",
    "LiveEvent",
    "McpServerInfo",
    "MediaBuildInfo",
    "MediaCapabilities",
    "ModelEffortsInfo",
    "PresetInfo",
    "ProviderInfo",
    "QueueAccepted",
    "QueueItemInfo",
    "QueueItemResult",
    "SessionCopyInfo",
    "SessionDeleteInfo",
    "SessionDetail",
    "SessionHandle",
    "SessionReadHandle",
    "SessionInfo",
    "SessionRef",
    "SessionRuntimeState",
    "SessionSkipInfo",
    "SessionState",
    "SkillCapability",
    "StartupInfo",
    "TurnAccepted",
    "TurnInput",
    "TurnResultInfo",
    "TurnStatus",
    "TargetRow",
    "UNSUPPORTED_CAPABILITIES",
    "WorkspaceBinding",
    "WorkspaceCreateInfo",
    "WorkspaceInfo",
    "WorkspaceStartupTrust",
    "WorkspaceTrustInfo",
]


class HarnessError(Exception):
    """Harness 公共错误（稳定 code；message 可直接展示）。

    调用方只依赖 `code` 分支；`details` 是补充诊断（可为空 dict）。
    已知 code 见各服务方法 docstring 与 `CONTRACT.md` 的 Harness 小节。
    """

    def __init__(self, code: str, message: str, *,
                 details: dict | None = None) -> None:
        code_text = str(code or "").strip()
        if not code_text:
            raise ValueError("HarnessError.code 不能为空")
        self.code = code_text
        self.message = str(message or "")
        self.details = dict(details or {})
        super().__init__(self.message)

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}" if self.message else self.code


# ============================================================
# Workspace
# ============================================================

@dataclass(frozen=True)
class WorkspaceInfo:
    """工作区元数据（身份 = canonical absolute path——与 T1 同源）。

    `last_used_at` 当前恒为 None：产品工作区设计为**零机写状态**（不记录
    last_seen）；保留字段是契约形状，不是伪造值。
    `session_count=None` 保留“未给出数字”语义，由 `session_count_state`
    明确区分：`known`（可读且已统计，值为 int）、`unreadable`（会话目录
    不可读，不猜测 0）、`not_requested`（未请求统计，默认不扫描）。
    """

    workspace_id: str
    root: str
    name: str = ""
    alias: str = ""
    source: str = ""            # user | local | active
    pinned: bool = False
    trusted: bool = False
    active: bool = False
    session_count: int | None = None
    session_count_state: str = "not_requested"
    readable: bool = True
    last_used_at: str | None = None


@dataclass(frozen=True)
class WorkspaceCreateInfo:
    """`workspace.create` 结果（created=False = 已登记去重）。"""

    path: str
    created: bool
    workspace: WorkspaceInfo


@dataclass(frozen=True)
class WorkspaceTrustInfo:
    """路径信任状态（登记 + 精确 work_dir 推导——无独立状态字段）。"""

    path: str
    trusted: bool
    exact: bool
    active: bool


@dataclass(frozen=True)
class WorkspaceStartupTrust:
    """启动信任决策的公共只读 DTO（canonical 决策 → 稳定投影）。

    `mode` ∈ `trusted | allow-flag | joined | refused`：
    `trusted` 已登记；`allow-flag` 显式一次性授权（不写声明）；
    `joined` 交互确认后已写目标真源（local 有配置写 local，否则 user）；
    `refused` 未放行。
    `paths` 是决策时考虑的配置/权限/.env 位置（展示数据单源）；
    `fix_hint` 是 `refused` 的可执行修复指引。内部 `TrustDecision`
    不进入 CLI 公共面。
    """

    allowed: bool
    mode: str
    path: str
    entry: WorkspaceInfo | None = None
    fix_hint: str = ""
    paths: tuple[ConfigPathInfo, ...] = ()


@dataclass(frozen=True)
class WorkspaceBinding:
    """`workspace.use` 的绑定结果（重装配生命周期结果 + 新会话句柄）。

    `noop=True` = 目标与当前相同，未触发重装配；此时 `session_handle`
    为调用方传入的原句柄（无会话时保持 None）。`rebuilt`/`not_rebuilt`
    原样来自 `product/orch/reload.py` 的结果契约（不猜未重建项）。
    """

    workspace: WorkspaceInfo
    noop: bool = False
    rebuilt: tuple[str, ...] = ()
    not_rebuilt: tuple[dict, ...] = ()
    session_handle: "SessionHandle | None" = None


# ============================================================
# Session
# ============================================================

@dataclass(frozen=True)
class SessionInfo:
    """会话元数据 DTO（`orch.SessionMeta` 的稳定投影，不暴露内部对象）。"""

    session_id: str
    name: str = ""
    role: str = ""
    agent: str = ""
    agent_kind: str = "primary"
    parent_session_id: str = ""
    root_session_id: str = ""
    depth: int = 0
    created_at: float = 0.0
    last_active: float = 0.0
    message_count: int = 0
    count_is_estimate: bool = False
    count_stale: bool = False
    fork_parent_session_id: str = ""
    fork_root_session_id: str = ""
    forked_from_event_id: str = ""
    forked_at_seq: int = 0
    fork_name: str = ""


@dataclass(frozen=True)
class SessionSkipInfo:
    """会话扫描跳过的目录诊断（legacy / unrecognized / unreadable）。"""

    session_id: str
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class SessionDetail:
    """会话只读详情（仅 metadata + checkpoint；不加载历史、不打开 runtime）。"""

    session_ref: SessionRef
    info: SessionInfo | None = None
    checkpoint: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SessionRuntimeState:
    """已打开会话的 live 运行时只读投影（未打开时外层 runtime=None）。"""

    available: bool = False
    driver: dict | None = None
    in_flight: dict | None = None
    queue_depth: int | None = None
    pending_approvals: int | None = None


@dataclass(frozen=True)
class SessionState:
    """会话轻量最新状态（durable + 可选 live runtime 投影）。

    `latest_seq` 与 `event.since` 同 seq 坐标（`snapshot.cursor` 是选中完整
    unit 的 end_seq，二者可不同）；空会话为 0。
    `latest_compaction_seq` 是最新 `sys_compaction` 事件 seq（无则 None）。
    `view_epoch` 复用展示 page_base 控制事件投影（与交互页 meta 一致）。

    `count_state` 由现有计数元数据显式映射：
    `known`（message_count>=0 且非 estimate/stale）、
    `estimate`（estimate 且计数可用）、
    `unknown`（message_count<0 或 stale 不可信）。旧字段保留不改义。

    `last_event_at` 是最新事件的 `ts`（ISO 字符串；无事件/不可得 None）；
    `updated_at` 是会话元数据 `last_active`（epoch 秒；不可得 None）。
    `runtime` 仅在 Host 已打开该会话时提供；调用 state 不创建 runtime/lease。
    """

    session_ref: SessionRef
    info: SessionInfo
    latest_seq: int = 0
    latest_compaction_seq: int | None = None
    view_epoch: int = 0
    count_state: str = "unknown"
    count_is_estimate: bool = False
    count_stale: bool = False
    last_event_at: str | None = None
    updated_at: float | None = None
    runtime: SessionRuntimeState | None = None


@dataclass(frozen=True)
class SessionRestoreInfo:
    """`session.restore_info` 的只读投影（PLAN-000418 T3 / PLAN-000422 T4）。

    `source` 的判定：

    - `"checkpoint"`：会话快照存在且已按其恢复（`restored=True`）；
    - `"fallback"`：快照存在但 provider/key/model 不可用（按启动配置继续，
      `fallback_reason` 说明原因）；
    - `"none"`：无快照（旧会话）或 `session.open`（不应用产品配置恢复）。

    `restore_requested` / `restore_applied` / `restore_skipped_reason` 是
    渠道诊断的明确状态（避免仅靠 `source="none"` 猜测）：

    - `open`/新会话：`requested=False`、`applied=False`、
      `skipped_reason="open_no_restore"`；
    - `resume` 无快照：`requested=True`、`applied=False`、
      `skipped_reason="no_checkpoint"`；
    - `resume` 已应用：`requested=True`、`applied=True`、`skipped_reason=""`；
    - `resume` fallback：`requested=True`、`applied=False`、
      `skipped_reason="fallback"`。

    `saved_*` 来自 checkpoint 快照（旧会话为空）；`active_*` 是当前运行时
    实际生效值。`thinking_effort` 只代表**用户显式选择**（非模型默认）。
    """

    source: str = "none"
    restored: bool = False
    fallback_reason: str = ""
    saved_provider: str = ""
    saved_model: str = ""
    saved_agent: str = ""
    saved_effort: str = ""
    active_provider: str = ""
    active_model: str = ""
    active_agent: str = ""
    active_effort: str = ""
    restore_requested: bool = False
    restore_applied: bool = False
    restore_skipped_reason: str = ""


@dataclass(frozen=True)
class SessionHandle:
    """已打开会话的公共连接句柄（controller attachment + writer lease）。

    句柄只含稳定 DTO 与标识；调用方不得依赖其内部 Runtime。
    `owner_id` 是本次 writer lease 的持有者；`session.close` 只接受该
    owner 释放租约（第二 writer 在 open 阶段即被拒绝）。
    """

    session_ref: SessionRef
    attachment: Attachment
    owner_id: str
    lease_id: str
    created: bool = False


@dataclass(frozen=True)
class SessionReadHandle:
    """只读会话视图句柄（连接能力，不是持久 session mode 字段）。

    沿用既有两布尔字段，三档能力：

    - `(live=False, runtime_attached=False)` durable：仅支持
      `session.state/show` 与 `event.snapshot/history/since/detail`；
    - `(live=True, runtime_attached=False)` feed-live：支持 `event.follow`
      （LiveEvent 实时流）+ 上述 durable 只读方法；runtime-only API 统一
      `read_only_live_unavailable`（details 标明 `live=True` /
      `runtime_attached=False` / `feed_only=True`）；`session.state(...).
      runtime` 仍为 None；`session.close` 仅释放自身 feed 订阅；R1 仅内部
      fake/feed-only 路径使用，R2 由共享 Host/child meta 装配；
    - `(live=True, runtime_attached=True)` runtime-live：Host 已打开该
      session runtime 时由 `session.read` 返回；复用
      `Attachment.role="observer"`（无 lease/无 controller/不加载工具/模型），
      支持 durable 方法、现有只读 Harness API 与 `event.follow`；
      `session.close(read_handle)` 只释放该 observer attachment 与其 feed
      订阅；
    - runtime-only 读取在 durable/feed-live 下按各自差异返回
      `read_only_live_unavailable`（details 带 `feed_only`），mutation 统一
      `read_only` 拒绝，矩阵外 fail-visible；不构造/暗开 runtime、不加载
      工具、不持 lease。
    """

    session_ref: SessionRef
    mode: str = "read_only"
    live: bool = False
    runtime_attached: bool = False

    def __post_init__(self) -> None:
        if self.mode != "read_only":
            raise ValueError(
                f"SessionReadHandle.mode 必须为 'read_only'：{self.mode!r}")
        if not isinstance(self.live, bool):
            raise ValueError("SessionReadHandle.live 必须是 bool")
        if not isinstance(self.runtime_attached, bool):
            raise ValueError(
                "SessionReadHandle.runtime_attached 必须是 bool")


@dataclass(frozen=True)
class LiveEvent:
    """`event.follow` 产出的实时只读事件（冻结 DTO）。

    字段（不新增第五个公共字段）：

    - `ephemeral`：True = 仅在内存实时流中可见（不落盘/不可恢复）；False =
      EventLog durable 事件（与原事件日志同源）；
    - `live_seq`：当前 feed generation 内从 1 单调递增的 live 坐标
      （不是 EventLog seq；generation 切换后重置）；
    - `kind`：事件类型（durable = EventLog kind；ephemeral = 实时事件类型，
      见 CONTRACT《Harness》小节）；
    - `payload`：事件 payload dict；
    - durable 事件附 `event: EventEnvelope`（原 EventLog seq 不变），此时
      `durable_anchor_seq is None`；
    - ephemeral 事件附 `durable_anchor_seq: int`（最近已提交 EventLog seq；
      尚无 durable 事件时为 0），此时 `event is None`。
    """

    ephemeral: bool
    live_seq: int
    kind: str
    payload: dict = field(default_factory=dict)
    event: EventEnvelope | None = None
    durable_anchor_seq: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ephemeral, bool):
            raise ValueError("LiveEvent.ephemeral 必须是 bool")
        if (isinstance(self.live_seq, bool)
                or not isinstance(self.live_seq, int)
                or self.live_seq < 1):
            raise ValueError(
                f"LiveEvent.live_seq 必须是正整数：{self.live_seq!r}")
        if not isinstance(self.kind, str) or not self.kind:
            raise ValueError("LiveEvent.kind 必须是非空字符串")
        if not isinstance(self.payload, dict):
            raise ValueError("LiveEvent.payload 必须是 dict")
        if self.ephemeral:
            if self.event is not None:
                raise ValueError(
                    "ephemeral LiveEvent 不得携带 event（EventEnvelope）")
            if (isinstance(self.durable_anchor_seq, bool)
                    or not isinstance(self.durable_anchor_seq, int)
                    or self.durable_anchor_seq < 0):
                raise ValueError(
                    "ephemeral LiveEvent 必须携带非负整数 durable_anchor_seq")
        else:
            if not isinstance(self.event, EventEnvelope):
                raise ValueError(
                    "durable LiveEvent 必须携带 event（EventEnvelope）")
            if self.durable_anchor_seq is not None:
                raise ValueError(
                    "durable LiveEvent 的 durable_anchor_seq 必须为 None")


@dataclass(frozen=True)
class SessionCopyInfo:
    """`session.copy/move` 成功结果（失败走 HarnessError）。"""

    session_id: str
    target_workspace: str
    target_path: str
    moved: bool
    copied: int


@dataclass(frozen=True)
class SessionDeleteInfo:
    """`session.delete` 结果（只删会话产物，不删工作区/附件）。"""

    session_id: str
    deleted: bool


# ============================================================
# Turn / Command
# ============================================================

@dataclass(frozen=True)
class TurnAccepted:
    """`turn.submit` 入队结果（只进当前会话 InputQueue，不驱动回合）。"""

    accepted: bool
    item_id: str | None = None
    queued: bool = False
    ts: str = ""
    error: str = ""


def _empty_pending_page() -> PageResult[QueueItemInfo, QueuePageMeta]:
    """空 pending 首页（depth=0；不是旧 tuple 形状）。"""
    return PageResult(
        items=(),
        page=QueuePageMeta(
            kind="entity", has_more=False, next_cursor=None,
            total=0, depth=0))


@dataclass(frozen=True)
class TurnStatus:
    """当前会话队列状态（in_flight 不可编辑/清空）。

    `driver` 是当前进程内 driver lease 的只读投影（`kind` = `stream` /
    `drive` / `run`，`item_id` 可为空，`state` = `running` / `retiring`）；
    None = 无 driver。driver 保留至 worker 真正 settle；取消后 `state` 可见
    `retiring`，期间第二 driver/生命周期操作 fail-visible `turn_busy`。
    `pending` 是有界首页 `PageResult[QueueItemInfo, QueuePageMeta]`：
    `pending.items` 为条目，`pending.page.has_more/next_cursor` 支持继续
    翻页（也可用 `queue.list` 同一游标），`pending.page.depth` 是精确
    pending 总数（不靠截断页猜测）。
    """

    in_flight: dict | None = None
    pending: PageResult[QueueItemInfo, QueuePageMeta] = field(
        default_factory=_empty_pending_page)
    driver: dict | None = None


@dataclass(frozen=True)
class QueueAccepted:
    """`queue.create` 入队结果（与 `TurnAccepted` 同源 EnqueueResult）。"""

    accepted: bool
    item_id: str | None = None
    queued: bool = False
    ts: str = ""
    error: str = ""
    kind: str = ""


@dataclass(frozen=True)
class QueueItemInfo:
    """队列条目只读投影（`queue.get` / `queue.list` / `queue.list_items`
    与 `turn.status.pending.items` 同一形状）。

    `in_flight=True` 表示该条目正被消费——只读，不可编辑/删除/清空。
    `ts` 是条目受理时刻（user_text = 入队 payload 单源；command = 入队
    时刻）；`enqueued_at` 是同一时刻的 epoch 浮点（既有展示字段）。
    `attachments` / `media_parts` 是 payload 单源的**只读摘要**（不含
    路径实现、base64 或内部 TurnInput 对象）。
    """

    item_id: str
    kind: str
    text: str = ""
    source: str = ""
    enqueued_at: float = 0.0
    ts: str = ""
    in_flight: bool = False
    attachments: tuple[dict, ...] = ()
    media_parts: tuple[dict, ...] = ()


@dataclass(frozen=True)
class QueueItemResult:
    """`turn.drive` 驱动 command 条目的结果（既有 handler 返回值投影）。

    `result` 是既有命令 handler 的原始返回值（不复制命令业务）；
    `ok=False` 时 `error` 携带可见失败原因。`cancelled` 是命令 handler
    显式标记的用户取消（`ok=True` 但未换会话）；`status` ∈
    `completed | cancelled | session_changed | failed`。
    """

    item_id: str
    kind: str
    ok: bool
    result: Any = None
    error: str = ""
    cancelled: bool = False
    status: str = "completed"


@dataclass(frozen=True)
class TurnResultInfo:
    """同步回合结果（`turn.run` 的稳定投影；不暴露 TurnResult 对象）。"""

    final_content: str = ""
    reasoning_text: str = ""
    cancelled: bool = False
    abort_reason: str | None = None
    dropped: int = 0


@dataclass(frozen=True)
class CommandOutput:
    """命令执行期间经既有 emit 通道产生的展示行。"""

    level: str
    text: str


@dataclass(frozen=True)
class CommandResultInfo:
    """命令 handler 结果的稳定投影（不暴露 core `CommandResult` 对象）。

    `status` 沿用命令层四种状态：`ok` / `user_error` / `internal_error` /
    `unknown_command`；`exit_code` 与既有 CLI `--exec` 聚合口径一致。
    """

    ok: bool
    status: str = ""
    code: str = ""
    message: str = ""
    exit_code: int = 0


@dataclass(frozen=True)
class CommandOutcome:
    """`command.execute` 结果（命令业务仍归既有 handler 单源）。

    - `ok` / `output`：命中/失败语义与 `ProductRuntime.execute_command` 一致；
    - `request_run`：命令请求以该文本代替本次输入驱动下一轮（CLI 同源）；
    - `last_command_result`：命令 handler 结果投影（未命中时为 None）；
    - `session_ref` / `new_handle`：命令改变会话（`/new`、`/sessions
      resume|fork`、`/cd`、`/workspace use`）时返回新坐标与可续接句柄；
      未改变会话时都为 None，旧句柄继续有效。
    """

    ok: bool
    output: tuple[CommandOutput, ...] = ()
    request_run: str = ""
    last_command_result: CommandResultInfo | None = None
    session_ref: SessionRef | None = None
    new_handle: "SessionHandle | None" = None
    #: 命令是否由用户显式取消（确认/选择被拒）——`ok=True` 不代表换会话。
    cancelled: bool = False
    #: 命令结果归类：`completed` / `cancelled` / `session_changed` / `failed`。
    status: str = "completed"
    #: 展示开关回写（命令上下文是可变状态真源——CLI 读取后门控成本/明细；
    #: None = 本次命令未提供该项状态，调用方保留现值）。
    cost_display: bool | None = None
    verbose: bool | None = None


# ============================================================
# 启动/能力只读投影（CLI 启动台；不暴露内部装配对象）
# ============================================================

@dataclass(frozen=True)
class CommandInfo:
    """已注册业务命令（canonical 名 + help + 语法；别名不重复展开）。

    `grammar` 是运行时 `CommandDef.grammar` 的只读透传（`core.command_grammar`
    定义，补全/参数候选同一 resolver 消费）——本 DTO 不复制语法，只携带。
    """

    name: str
    help: str = ""
    grammar: Any = None


@dataclass(frozen=True)
class SkillCapability:
    """已发现 Skill 的展示元数据（不携带正文/路径）。"""

    name: str
    description: str = ""


@dataclass(frozen=True)
class McpServerInfo:
    """MCP 服务器启动结果投影。"""

    name: str
    connected: bool = False
    error: str = ""


@dataclass(frozen=True)
class PresetInfo:
    """智能体预设投影（active/default 由当前运行时派生）。"""

    name: str
    description: str = ""
    mode: str = ""
    active: bool = False
    default: bool = False


@dataclass(frozen=True)
class CompactionInfo:
    """当前会话压缩策略的生效值（不暴露 policy 对象）。"""

    soft: float = 0.0
    hard: float = 0.0
    force: float = 0.0
    tail_tokens: int = 0
    tail_turns: int = 0
    max_tokens: int = 0


@dataclass(frozen=True)
class AgentInfo:
    """可选智能体候选（名称 + 描述；与 `agent_options` 同源）。"""

    name: str
    description: str = ""


@dataclass(frozen=True)
class ModelEffortsInfo:
    """当前模型的思考档位投影（model = 当前模型身份）。"""

    model: str = ""
    efforts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderInfo:
    """供应商只读投影（补全/启动台用；不含凭证）。"""

    name: str
    display: str = ""
    default_model: str = ""
    models: tuple[str, ...] = ()
    base_url: str = ""


@dataclass(frozen=True)
class MediaCapabilities:
    """当前模型/渠道的媒体能力（modalities + 附件默认媒体模式）。

    `attachment_media` 是渠道声明（`path` | `auto`）；回合级参数可覆盖。
    """

    modalities: tuple[str, ...] = ()
    attachment_media: str = "path"


@dataclass(frozen=True)
class MediaBuildInfo:
    """`media.build` 的结果投影（不伪造编码）。

    - `parts`：既有 `build_media_parts` 的产物——多模态模型得到 base64
      媒体块；纯文本/不支持 modality 的文件得到**路径引用块**
      （`media_path`），不是伪造的编码内容；
    - `errors`：输入阶段可见错误（文件不存在/格式不支持/超限）——
      对应文件不进入 `parts`；
    - `modalities`：本次门控使用的模型模态（空 = 纯文本，走路径引用）。
    """

    parts: tuple[Any, ...] = ()
    errors: tuple[str, ...] = ()
    modalities: tuple[str, ...] = ()


# ============================================================
# Approval transport（发布/等待；decision/timeout/取消保真）
# ============================================================

@dataclass(frozen=True)
class ApprovalRequestSpec:
    """`approval.publish` 的请求规格（不暴露内部 `ApprovalRequest`）。

    字段与 `product.orch.approval_pending.build_request` 同一单源：
    `kind` 只接受 `tool` / `command`；工具审批必须复用确认事件的
    `request_id`/`args_hash`（缺一即 `invalid_argument`）。
    `source` 经既有 `normalize_requester` 归一（主代理 `main`）。
    """

    kind: str
    tool_name: str = ""
    args_display: str = ""
    risk: str = ""
    system_reason: str = ""
    model_reason: str = ""
    source: str = "main"
    session_id: str = ""
    call_id: str = ""
    request_id: str = ""
    args_hash: str = ""
    timeout_s: float | None = None
    default_on_timeout: str = "deny"


@dataclass(frozen=True)
class ApprovalTicketInfo:
    """`approval.publish` 返回的待批票据（`wait` 的唯一输入）。

    票据只携带请求身份与等待参数；请求正文仍以发布出去的
    `FileApprovalBus` 文件为 transport 单源（不复制第二份 pending）。
    """

    request_id: str
    kind: str = ""
    tool_name: str = ""
    session_id: str = ""
    call_id: str = ""
    args_hash: str = ""
    requester: str = ""
    created_at: float = 0.0
    timeout_s: float | None = None
    default_on_timeout: str = "deny"


@dataclass(frozen=True)
class ApprovalDecisionInfo:
    """`approval.wait` 的决策投影（`timeout` / 取消不被降级为 deny）。

    - `decision`：落审词（`approve` / `deny` / `remember` / `timeout` /
      `cancelled`；历史 `allow` 经既有 `normalize_decision` 归一）；
    - `raw_decision`：transport 原始词（保真，便于展示/审计对照）；
    - `decider`：作答身份（`user` / `agent:<id>` / `system` 等，原样）。
    """

    request_id: str
    decision: str
    raw_decision: str = ""
    decider: str = ""
    note: str = ""
    decided_at: float = 0.0
    session_id: str = ""


@dataclass(frozen=True)
class TargetRow:
    """`event.targets` 的可见 user turn target 行（fork/revert 候选）。"""

    event_id: str
    label: str = ""
    footer: str = ""


@dataclass(frozen=True)
class ConfigSourceInfo:
    """生效配置来源投影（`resolve_config_source` 的稳定 DTO）。"""

    layer: str
    dir: str | None = None
    label: str = ""


@dataclass(frozen=True)
class CapabilitiesInfo:
    """当前会话能力面的稳定投影（工具/命令/技能/MCP/预设/压缩/候选面）。"""

    tools: tuple[str, ...] = ()
    commands: tuple[CommandInfo, ...] = ()
    skills: tuple[SkillCapability, ...] = ()
    mcp: tuple[McpServerInfo, ...] = ()
    presets: tuple[PresetInfo, ...] = ()
    compaction: CompactionInfo = CompactionInfo()
    user_tools: tuple[str, ...] = ()
    agent_options: tuple[AgentInfo, ...] = ()
    model_efforts: ModelEffortsInfo = ModelEffortsInfo()
    providers: tuple[ProviderInfo, ...] = ()
    media: MediaCapabilities = MediaCapabilities()


@dataclass(frozen=True)
class ConfigPathInfo:
    """启动台 Trusted 摘要的位置投影（`workspaces.ConfigPath` 的稳定 DTO）。"""

    tier: str
    label: str
    name: str
    path: str | None
    exists: bool
    root: str


@dataclass(frozen=True)
class StartupInfo:
    """CLI 启动台所需只读投影（模型/智能体/沙箱/信任 + 能力面）。"""

    session_ref: SessionRef
    work_dir: str
    provider: str = ""
    provider_name: str = ""
    model: str = ""
    model_map: dict = field(default_factory=dict)
    protocol: str = ""
    endpoint: str = ""
    thinking: bool = False
    thinking_effort: str = ""
    context_window: int = 0
    max_output_tokens: int | None = None
    agent: str = ""
    sandbox_mode: str = ""
    sandbox_effective: str = ""
    sandbox_source: str = ""
    trust_policy: str = ""
    trust: WorkspaceTrustInfo | None = None
    pricing_source: str = ""
    subagent_configs: tuple[str, ...] = ()
    subagent_policy: dict = field(default_factory=dict)
    trust_paths: tuple[ConfigPathInfo, ...] = ()
    snapshot_unavailable_reason: str = ""
    capabilities: CapabilitiesInfo = CapabilitiesInfo()


# ============================================================
# 显式范围外（无底层能力，不伪造）
# ============================================================

UNSUPPORTED_CAPABILITIES: dict[str, str] = {
    "attachment.list": (
        "ProductRuntime 没有公开的 attachment 列举面；不读取其私有 "
        "attachment registry 复制第二份状态"),
    "attachment.storage": (
        "运行时 attachment 没有存储面；对话输入附件使用 input.storage "
        "（InputAttachmentService 单源）"),
    "attachment.cleanup": (
        "运行时 attachment 没有清理面；对话输入附件使用 input.cleanup "
        "（默认 dry_run、bound 永不自动删）"),
    "turn.idempotency": (
        "InputQueue 没有去重能力；不新增第二套 idempotency registry"),
}
