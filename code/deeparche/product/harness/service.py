"""HarnessService：session.read/SessionReadHandle 只读/read_only_live_unavailable。

2026-12-07 T4（PLAN-000406 §15.6 / §18）：本模块是**产品层 facade**：

    workspace/session 结构操作      -> T1 WorkspaceService / T2 SessionService
    open/resume/close              -> T3 HarnessHost + 既有 ProductRuntime 生命周期
    turn/event/attachment/approval/
    queue/command/config/cost/
    input_history                  -> 现有 ProductRuntime 单源
    input（对话输入附件）          -> T6 InputAttachmentService 单源

硬边界：

- 不暴露 ProductRuntime / CommandContext 对象或私有属性；
- 不复制 turn/queue/approval/event 业务，不新增第二 registry；
- 不复制 command grammar/parser（`CommandService` 只调用现有能力）；
- workspace.use/session.create/session.fork/event.stream 复用既有
  reload / pending 物化 / fork / events_since 单源；
- 运行时 attachment 的 list/storage/cleanup 仍显式 `unsupported_capability`
  （见 contracts）；对话输入附件走 `input.*`，不是文件管理器。
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from deeparche.product.harness.cmd_service import CommandService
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
    CompactionInfo,
    ConfigPathInfo,
    CostReportInfo,
    HarnessError,
    InputAttachmentRef,
    InputStorageInfo,
    LiveEvent,
    McpServerInfo,
    MediaBuildInfo,
    MediaCapabilities,
    ModelEffortsInfo,
    PresetInfo,
    ProviderInfo,
    QueueAccepted,
    QueueItemInfo,
    QueueItemResult,
    SessionCopyInfo,
    SessionDeleteInfo,
    SessionDetail,
    SessionHandle,
    SessionInfo,
    SessionReadHandle,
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
    PageCursor,
    PageResult,
    QueuePageMeta,
    SessionPageMeta,
)
from deeparche.product.harness.state_access import StateAccessService
from deeparche.product.api.display import (
    AttachConflict,
    AttachmentError,
    EVENTS_SINCE_DEFAULT_LIMIT,
    EventEnvelope,
    PermissionDenied,
    SessionNotOpen,
    Snapshot,
    StaleGeneration,
    event_detail_from_journal,
    events_since_from_journal,
    interaction_window_page_from_window,
    is_event_not_found_error,
    snapshot_from_window,
    validate_events_since_limit,
    validate_history_cursor,
)
from deeparche.product.host.harness_host import HarnessHost
from deeparche.product.orch.completion_view import EVENT_TARGETS_MAX_LIMIT
from deeparche.product.orch.approval_api import (
    APPROVAL_LIST_DEFAULT_LIMIT,
)
from deeparche.product.orch.config_manager import (
    CONFIG_BACKUPS_DEFAULT_LIMIT,
)
from deeparche.product.orch.input_queue import (
    BUSINESS_KINDS,
    KIND_COMMAND,
    KIND_USER_TEXT,
    QUEUE_LIST_DEFAULT_LIMIT,
    QUEUE_LIST_MAX_LIMIT,
    payload_text,
)
from deeparche.product.orch.session_service import (
    SESSION_LIST_DEFAULT_LIMIT,
    SessionService,
    find_session_meta,
)
from deeparche.product.orch.workspace_service import (
    WORKSPACE_LIST_DEFAULT_LIMIT,
    WorkspaceAliasConflict,
    WorkspacePathMissing,
    WorkspaceService,
)
from deeparche.product.orch.workspaces import config_paths
from deeparche.orch.service.live_feed import LiveFeedError, LiveSessionFeed
from deeparche.orch.service.stream import TurnEventMailbox

__all__ = ["HarnessService"]

_VIEWS = ("main", "subagent", "all")
_ATTACHMENT_MEDIA_MODES = ("path", "auto")
_UNSET = object()
_DONE = object()


# ============================================================
# 错误映射（稳定 code；未知异常也收口为 internal_error）
# ============================================================

def _translate(exc: BaseException) -> HarnessError | None:
    """把已知领域异常映射为 HarnessError；未知返回 None（由调用方收口）。"""
    if isinstance(exc, HarnessError):
        return exc
    from deeparche.product.api.owner import WriterHeld, WriterLeaseMismatch

    code = ""
    if type(exc).__name__ == "EventNotFoundError":
        code = "event_not_found"
    elif isinstance(exc, AttachConflict):
        code = "attachment_conflict"
    elif isinstance(exc, PermissionDenied):
        code = "permission_denied"
    elif isinstance(exc, StaleGeneration):
        code = "stale_generation"
    elif isinstance(exc, SessionNotOpen):
        code = "session_not_open"
    elif isinstance(exc, AttachmentError):
        code = "attachment_error"
    elif isinstance(exc, WriterHeld):
        code = "writer_held"
    elif isinstance(exc, WriterLeaseMismatch):
        code = "permission_denied"
    elif isinstance(exc, WorkspacePathMissing):
        code = "workspace_path_missing"
    elif isinstance(exc, WorkspaceAliasConflict):
        code = "workspace_alias_conflict"
    elif type(exc).__name__ == "SessionBusy":
        code = "session_busy"
    elif isinstance(exc, LiveFeedError):
        return HarnessError(
            exc.code, exc.message, details=dict(exc.details))
    else:
        code = str(getattr(exc, "code", "") or "")
    if not code:
        return None
    return HarnessError(
        code, str(exc) or type(exc).__name__,
        details={"type": type(exc).__name__})


def _feed_error_to_harness(exc: LiveFeedError) -> HarnessError:
    details = dict(exc.details)
    details.setdefault("method", "event.follow")
    return HarnessError(exc.code, exc.message, details=details)


def _raise_mapped(exc: BaseException) -> None:
    mapped = _translate(exc)
    if mapped is not None:
        raise mapped from exc
    raise HarnessError(
        "internal_error", str(exc) or "内部错误",
        details={"type": type(exc).__name__}) from exc


@contextmanager
def _mapped():
    """服务面统一错误契约：已知领域错误保 code；其它不泄漏 traceback。"""
    try:
        yield
    except HarnessError:
        raise
    except ValueError as exc:
        if _translate(exc) is None:
            raise HarnessError("invalid_argument", str(exc)) from exc
        _raise_mapped(exc)
    except Exception as exc:                              # noqa: BLE001
        _raise_mapped(exc)


def _iter_queue_rows(runtime: Any, attachment: Any) -> Iterator[dict]:
    """显式游标遍历 pending 队列（仅内部清槽/清空用；不隐式全量单次）。"""
    cursor: str | None = None
    while True:
        page = runtime.queue_page(
            attachment.attachment_id, limit=QUEUE_LIST_MAX_LIMIT,
            cursor=cursor)
        rows = page.get("items") or ()
        yield from rows
        if not page.get("has_more"):
            return
        cursor = page.get("next_cursor")
        if not cursor:
            raise ValueError("queue page has_more 但缺少 next_cursor")


# ============================================================
# 小工具
# ============================================================

def _text(value: Any, name: str, *, required: bool = False) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise HarnessError("invalid_argument", f"{name} 不能为空")
    return text


def _nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HarnessError("invalid_argument", f"{name} 必须是非负整数")
    return value


def _attachment_ids(value: Any) -> list[str]:
    """turn attachments 参数：有序 id 数组（None/[] = 无附件）。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise HarnessError(
            "invalid_argument",
            f"attachments 必须是 attachment_id 数组，收到 "
            f"{type(value).__name__}")
    return [_text(item, "attachment_id", required=True) for item in value]


def _attachment_media_mode(value: Any) -> str:
    """附件媒体模式（DEC-000128）：`path`（默认）| `auto`。"""
    text = _text(value, "attachment_media") or "path"
    if text not in _ATTACHMENT_MEDIA_MODES:
        raise HarnessError(
            "invalid_argument",
            f"attachment_media 只允许 {'/'.join(_ATTACHMENT_MEDIA_MODES)}，"
            f"收到 {value!r}")
    return text


def _media_paths(value: Any, name: str) -> list[str]:
    """`media.build` 的路径参数：单个路径或路径数组（空 = 无）。"""
    if value is None:
        return []
    if isinstance(value, (str, os.PathLike)):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise HarnessError(
            "invalid_argument",
            f"{name} 必须是路径或路径数组，收到 {type(value).__name__}")
    out: list[str] = []
    for item in items:
        if not isinstance(item, (str, os.PathLike)):
            raise HarnessError(
                "invalid_argument",
                f"{name} 中含非路径项：{type(item).__name__}")
        text = str(item).strip()
        if not text:
            raise HarnessError("invalid_argument", f"{name} 中含空路径")
        out.append(text)
    return out


def _media_capabilities_dict(value: Any) -> dict:
    """`media.build` 的能力门控入参 → 既有 `build_media_parts` 字典形状。"""
    if value is None:
        return {}
    if isinstance(value, MediaCapabilities):
        return {"modalities": list(value.modalities)}
    if isinstance(value, dict):
        return dict(value)
    raise HarnessError(
        "invalid_argument",
        "capabilities 必须是 MediaCapabilities / dict / None，"
        f"收到 {type(value).__name__}")


def _attachment_row(ref: InputAttachmentRef) -> dict:
    """附件元数据旁的稳定 payload 行（展示/审计用；不是第二内容源）。"""
    return {
        "attachment_id": ref.attachment_id,
        "session_id": ref.session_id,
        "display_name": ref.display_name,
        "media_type": ref.media_type,
        "size_bytes": ref.size_bytes,
        "sha256": ref.sha256,
        "path": ref.workspace_relative_path,
        "status": ref.status,
        "created_at": ref.created_at,
    }


def _validate_view(view: str) -> str:
    text = _text(view, "view")
    if text not in _VIEWS:
        raise HarnessError(
            "invalid_argument",
            f"view 只允许 {'/'.join(_VIEWS)}，收到 {view!r}")
    return text


def _resolution_error(resolution: Any, *, ref: str) -> HarnessError:
    matches = [str(getattr(m, "session_id", "") or "")
               for m in (getattr(resolution, "matches", ()) or ())]
    error = str(getattr(resolution, "error", "") or "")
    if error == "not_found":
        return HarnessError(
            "session_not_found", f"会话不存在：{ref!r}",
            details={"ref": ref})
    if error == "migration_required":
        detail = str(getattr(resolution, "detail", "") or "")
        return HarnessError(
            "migration_required",
            detail or f"旧格式会话需要迁移：{ref!r}",
            details={"ref": ref, "session_id": ref,
                     "hint": detail})
    return HarnessError(
        "invalid_argument",
        f"会话引用不是完整 id：{ref!r}",
        details={"ref": ref, "matches": matches,
                 "resolution": error})


def _skip_info(skip: Any) -> SessionSkipInfo:
    return SessionSkipInfo(
        session_id=str(getattr(skip, "session_id", "") or ""),
        reason=str(getattr(skip, "reason", "") or ""),
        detail=str(getattr(skip, "detail", "") or ""))


def _keyset_cursor(cursor: Any, direction: str) -> PageCursor | None:
    """不透明 keyset 游标 → typed PageCursor（None 保持 None）。"""
    if cursor is None:
        return None
    return PageCursor(kind="keyset", value=str(cursor), direction=direction)


def _seq_cursor(seq: Any) -> PageCursor | None:
    """事件 seq 边界 → typed PageCursor（before_seq 的下一页更旧）。"""
    if seq is None:
        return None
    return PageCursor(kind="seq", value=int(seq), direction="backward")


def _entity_page(items: Any, *, has_more: Any,
                 next_cursor: PageCursor | None,
                 total: int | None = None,
                 ) -> PageResult[Any, EntityPageMeta]:
    """实体页统一 envelope（无字节预算；total 未知保持 None）。"""
    return PageResult(
        items=tuple(items),
        page=EntityPageMeta(
            kind="entity", has_more=bool(has_more),
            next_cursor=next_cursor, total=total))


def _interaction_page(
        page: Any, *, direction: str,
) -> PageResult[InteractionUnit, InteractionPageMeta]:
    """窗口交互页 → 公共 `PageResult[InteractionUnit, InteractionPageMeta]`。

    items 是完整 unit（records 为展示 dict；不按字节裁切）；`next_cursor`
    只在 has_more 时给出：backward = 本页最旧 unit start_seq，forward =
    本页最新 unit end_seq。没有 max_bytes/字节预算。
    """
    from deeparche.product.api.display import compaction_operation_view
    from deeparche.product.orch.transcript_view import display_record

    units: list[InteractionUnit] = []
    for unit in getattr(page, "units", ()) or ():
        units.append(InteractionUnit(
            start_event_id=unit.start_event_id,
            end_event_id=unit.end_event_id,
            start_seq=int(unit.start_seq),
            end_seq=int(unit.end_seq),
            records=tuple(display_record(record)
                          for record in unit.records)))
    has_more = bool(getattr(page, "has_more", False))
    next_cursor = None
    if has_more:
        if direction == "backward":
            value = units[0].start_seq if units else int(page.start_seq)
        else:
            value = units[-1].end_seq if units else int(page.end_seq)
        next_cursor = PageCursor(
            kind="unit", value=value, direction=direction)
    return PageResult(
        items=tuple(units),
        page=InteractionPageMeta(
            kind="interaction",
            has_more=has_more,
            next_cursor=next_cursor,
            direction=direction,
            view_epoch=int(getattr(page, "view_epoch", 0) or 0),
            tool_timings=tuple(
                dict(row) for row in getattr(page, "tool_timings", ()) or ()),
            compaction_operations=tuple(
                compaction_operation_view(op)
                for op in getattr(page, "compaction_operations", ()) or ()),
        ),
    )


def _snapshot_with_interaction_page(snapshot: Any) -> Snapshot:
    """Snapshot 复合 envelope 保留；只把 state.transcript 改为交互页。"""
    page = snapshot.state.get("transcript")
    if page is None:
        return snapshot
    state = dict(snapshot.state)
    state["transcript"] = _interaction_page(page, direction="backward")
    return Snapshot(
        session_ref=snapshot.session_ref,
        cursor=snapshot.cursor,
        state=state,
        ts=snapshot.ts,
        before_cursor=snapshot.before_cursor,
        has_more=snapshot.has_more,
        view_epoch=snapshot.view_epoch,
        latest_seq=snapshot.latest_seq,
    )


def _session_page(page: Any) -> PageResult[SessionInfo, SessionPageMeta]:
    """`SessionListPage` → 公共实体页（session.list/workspace.sessions 单源）。"""
    total_known = int(page.total_known)
    return PageResult(
        items=tuple(_session_info(meta) for meta in page.sessions),
        page=SessionPageMeta(
            kind="entity",
            has_more=bool(page.has_more),
            next_cursor=_keyset_cursor(page.next_cursor, "backward"),
            total=total_known,
            view=str(page.view),
            total_known=total_known,
            skipped=tuple(_skip_info(item) for item in page.skipped),
            legacy_ids=tuple(str(sid) for sid in page.legacy_ids),
            errors=tuple(str(item) for item in page.errors),
        ),
    )


def _session_info(meta: Any) -> SessionInfo:
    """`orch.SessionMeta` → 稳定 DTO（字段缺省不猜测业务含义）。"""
    return SessionInfo(
        session_id=str(getattr(meta, "session_id", "") or ""),
        name=str(getattr(meta, "name", "") or ""),
        role=str(getattr(meta, "role", "") or ""),
        agent=str(getattr(meta, "agent", "") or ""),
        agent_kind=str(getattr(meta, "agent_kind", "") or "primary"),
        parent_session_id=str(getattr(meta, "parent_session_id", "") or ""),
        root_session_id=str(getattr(meta, "root_session_id", "") or ""),
        depth=int(getattr(meta, "depth", 0) or 0),
        created_at=float(getattr(meta, "created_at", 0.0) or 0.0),
        last_active=float(getattr(meta, "last_active", 0.0) or 0.0),
        message_count=int(getattr(meta, "message_count", 0) or 0),
        count_is_estimate=bool(
            getattr(meta, "count_is_estimate", False)),
        count_stale=bool(getattr(meta, "count_stale", False)),
        fork_parent_session_id=str(
            getattr(meta, "fork_parent_session_id", "") or ""),
        fork_root_session_id=str(
            getattr(meta, "fork_root_session_id", "") or ""),
        forked_from_event_id=str(
            getattr(meta, "forked_from_event_id", "") or ""),
        forked_at_seq=int(getattr(meta, "forked_at_seq", 0) or 0),
        fork_name=str(getattr(meta, "fork_name", "") or ""),
    )


def _raise_use_failure(result: dict) -> None:
    """`reload_workspace` 失败契约 → 稳定 HarnessError（hint 可直接展示）。"""
    error = str(result.get("error") or "")
    hint = str(result.get("hint") or "")
    path = str(result.get("work_dir") or "")
    if error == "not_a_dir":
        raise HarnessError(
            "workspace_path_missing", hint or f"目录不存在：{path}",
            details={"path": path})
    if error == "untrusted":
        raise HarnessError(
            "workspace_not_trusted", hint or f"未登记为工作区：{path}",
            details={"path": path})
    raise HarnessError(
        "workspace_use_failed", hint or "工作区切换失败",
        details={"error": error, "path": path})


def _turn_result_info(result: Any) -> TurnResultInfo:
    """回合结果稳定投影（`turn.run` / `turn.drive` 共用，不暴露内部对象）。"""
    return TurnResultInfo(
        final_content=str(getattr(result, "final_content", "") or ""),
        reasoning_text=str(getattr(result, "reasoning_text", "") or ""),
        cancelled=bool(getattr(result, "cancelled", False)),
        abort_reason=getattr(result, "abort_reason", None),
        dropped=int(getattr(result, "dropped", 0) or 0),
    )


# ============================================================
# HarnessService
# ============================================================

class HarnessService:
    """渠道公共控制面/执行 facade（进程内 PyAPI；不创建第二套业务）。

    Args:
        work_dir: 工作区基准（相对路径/缺省 = 当前目录；T1 同源归一）。
        runtime_factory: 可选的 runtime 构造缝（测试/嵌入注入）；签名
            `factory(ref, *, restore: bool)`——`session.open` 传 False、
            `session.resume` 传 True、`session.create` 传 False（0 兼容）。
            缺省用 `ProductRuntime(work_dir=..., session_id=..., ...)` 既有
            生命周期。`session.create` 以空 `SessionRef.session_id` 调用它建
            pending；注入实现必须让 runtime 自己生成内部 ID 并在
            `runtime.session_ref` 暴露，否则 create 可见失败。
        host: 可选的 `HarnessHost` 实例（进程级共享只读入口；公开导出）。
            同进程多个 service 显式传入同一 Host 即共享已打开 runtime
            observer 与 live feed 注册表；缺省自建独立 Host（未共享 ⇒
            彼此隔离并回退 durable）。不新增全局单例。
        attachment_media: 渠道级附件默认媒体模式（`path` | `auto`；默认
            `path`）。回合级 `attachment_media` 参数优先。

    渠道工具（`channel.toml [channel].tools`）的解析/安装/卸载/回滚归
    `product.process`（E5 经 runtime_factory/宿主装配落地）；本 facade 只
    消费已初始化 runtime，不提供 channel tools 构造绑定或 install/uninstall。
    """

    def __init__(self, work_dir: str | None = None, *,
                 runtime_factory: Callable[..., Any] | None = None,
                 host: HarnessHost | None = None,
                 attachment_media: str = "path") -> None:
        from deeparche.product.orch.workspaces import normalize_path

        self.work_dir = normalize_path(
            os.path.abspath(str(work_dir or os.getcwd())))
        self._workspace_service = WorkspaceService(self.work_dir)
        self._runtime_factory = runtime_factory
        self._host = host if host is not None else HarnessHost()
        self.attachment_media = _attachment_media_mode(attachment_media)
        # 进程内 driver lease（每 ProductRuntime 一个槽；不持久化/不跨进程）。
        # stream/drive/run 共用同一 acquire；第二个 driver 可见 turn_busy。
        # holder 保留至 worker 真正 settle；取消后 state=retiring 可见。
        self._driver_lock = threading.Condition()
        self._driver_leases: dict[int, dict] = {}
        # per-runtime driver gate：acquire/cancel/生命周期 mutation 串行化
        # （锁序固定 gate → _driver_lock；_release_driver 不拿 gate；
        # 引用计数回收，无 gate 字典泄漏/无并发重复创建）。
        self._driver_gate_lock = threading.Lock()
        self._driver_gates: dict[int, dict] = {}
        # queue.create 的 per-item 回调转发槽（只路由事件/审批/展示，
        # 不是第二业务队列；条目删除/消费后清理）。
        self._drive_slot_lock = threading.Lock()
        self._drive_slots: dict[tuple[int, str], "_DriveCallbacks"] = {}
        # Live SessionReadHandle -> observer attachment（身份映射；非 DTO 字段；
        # 同一 session 可多个 observer；close 只释放自身 attachment）。
        self._read_lock = threading.RLock()
        self._live_reads: dict[int, dict[str, Any]] = {}

        self.workspace = _WorkspaceAPI(self)
        self.session = _SessionAPI(self)
        self.state = StateAccessService(self, error_scope=_mapped)
        self.turn = _TurnAPI(self)
        self.media = _MediaAPI(self)
        self.event = _EventAPI(self)
        self.attachment = _AttachmentAPI(self)
        self.input = _InputAPI(self)
        self.approval = _ApprovalAPI(self)
        self.queue = _QueueAPI(self)
        self.command = CommandService(
            self._runtime, error_scope=_mapped, rekey=self._rekey_after_command,
            write_runtime_for=self._runtime_mutation,
            attachment_for=self._command_attachment)
        self.config = _ConfigAPI(self)
        self.agents = _AgentsAPI(self)
        self.cost = _CostAPI(self)
        self.input_history = _InputHistoryAPI(self)

    # ---- 内部：路径/工作区/存储 ----

    def _canonical_work_dir(self, path: Any, *, required: bool = False) -> str:
        text = _text(path, "work_dir", required=required)
        return self._workspace_service.path_candidate(text or self.work_dir)

    def _catalog(self, root: str) -> SessionService:
        """T2 领域服务（存储构造经 WorkspaceService.catalog 单源）。"""
        return self._workspace_service.catalog(root)

    def _read_only_error(self, method: str, *, kind: str = "live") -> HarnessError:
        if kind == "mutation":
            return HarnessError(
                "read_only",
                f"只读会话句柄不允许写操作：{method}",
                details={"method": method, "mode": "read_only"})
        if kind == "unsupported":
            return HarnessError(
                "read_only_unsupported",
                f"只读会话视图不支持该方法：{method}",
                details={"method": method, "mode": "read_only"})
        return HarnessError(
            "read_only_live_unavailable",
            f"只读会话视图未连接运行态（live=False）：{method}",
            details={"method": method, "live": False,
                     "runtime_attached": False})

    def _reject_read_handle(self, handle: Any, method: str, *,
                            kind: str = "live") -> None:
        if isinstance(handle, SessionReadHandle):
            raise self._read_only_error(method, kind=kind)

    def _live_unavailable_error(self, handle: SessionReadHandle,
                                method: str) -> HarnessError:
        live = bool(getattr(handle, "live", False))
        attached = bool(getattr(handle, "runtime_attached", False))
        details = {"method": method, "live": live,
                   "runtime_attached": attached}
        if live and not attached:
            details["feed_only"] = True
        return HarnessError(
            "read_only_live_unavailable",
            f"只读会话视图未连接运行态：{method}",
            details=details)

    @staticmethod
    def _read_handle_claims_live(handle: SessionReadHandle) -> bool:
        return bool(handle.live or handle.runtime_attached)

    def _check_read_only_layer_a(self, handle: SessionReadHandle,
                                 method: str) -> None:
        if handle.mode != "read_only":
            raise HarnessError(
                "invalid_argument",
                f"SessionReadHandle.mode 必须为 'read_only'：{handle.mode!r}")
        if handle.live or handle.runtime_attached:
            details = {"method": method, "live": bool(handle.live),
                       "runtime_attached": bool(handle.runtime_attached)}
            if handle.live and not handle.runtime_attached:
                details["feed_only"] = True
            raise HarnessError(
                "read_only_live_unavailable",
                f"只读会话视图未连接运行态（live=False）：{method}",
                details=details)

    def _live_read_entry(self, handle: SessionReadHandle) -> dict | None:
        with self._read_lock:
            entry = self._live_reads.get(id(handle))
            if entry is not None and entry.get("handle") is handle:
                return entry
        return None

    def _register_live_read(self, handle: SessionReadHandle,
                            attachment_id: str,
                            runtime_ref: SessionRef) -> None:
        with self._read_lock:
            self._live_reads[id(handle)] = {
                "handle": handle,
                "kind": "runtime_attached",
                "attachment_id": str(attachment_id),
                "runtime_ref": runtime_ref,
                "subscriptions": set(),
            }

    def _register_feed_only_read(self, session_ref: SessionRef,
                                 feed: LiveSessionFeed) -> SessionReadHandle:
        """注册 feed-live 只读句柄（`session.read` 命中共享 Host feed 时使用）。

        只生成 `(live=True, runtime_attached=False)` 句柄并绑定给定 feed；
        不打开 runtime/lease；不改变 feed 生命周期（close 只释放自身订阅）。
        """
        if not isinstance(session_ref, SessionRef):
            raise HarnessError(
                "invalid_argument",
                f"需要 SessionRef，收到 {type(session_ref).__name__}")
        if not isinstance(feed, LiveSessionFeed):
            raise HarnessError(
                "invalid_argument",
                f"需要 LiveSessionFeed，收到 {type(feed).__name__}")
        root = self._canonical_work_dir(session_ref.work_dir, required=True)
        sid = _text(session_ref.session_id, "session_id", required=True)
        if str(feed.session_id) != sid:
            raise HarnessError(
                "invalid_argument",
                "feed.session_id 与 session_ref 不一致",
                details={"session_id": sid,
                         "feed_session_id": str(feed.session_id)})
        feed_gen = int(feed.generation)
        ref_gen = int(session_ref.generation or 0)
        if ref_gen not in (0, feed_gen):
            raise HarnessError(
                "invalid_argument",
                "feed.generation 与 session_ref 不一致",
                details={"session_ref_generation": ref_gen,
                         "feed_generation": feed_gen})
        if feed.closed:
            if feed.close_reason == "stale_generation":
                raise HarnessError(
                    "stale_generation",
                    "feed 已因 generation 切换失效")
            raise HarnessError(
                "invalid_argument",
                "feed 已关闭，不能注册只读句柄",
                details={"close_reason": feed.close_reason})
        handle_ref = SessionRef(root, sid, feed_gen)
        handle = SessionReadHandle(
            session_ref=handle_ref, mode="read_only",
            live=True, runtime_attached=False)
        with self._read_lock:
            self._live_reads[id(handle)] = {
                "handle": handle,
                "kind": "feed_only",
                "runtime_ref": handle_ref,
                "feed": feed,
                "subscriptions": set(),
            }
        return handle

    def _resolve_feed_read(self, handle: SessionReadHandle,
                           method: str) -> tuple[Any, dict]:
        """feed-live `SessionReadHandle(T,F)` -> (当前有效 feed, registry entry)。"""
        if (not isinstance(handle, SessionReadHandle)
                or not handle.live or handle.runtime_attached):
            raise self._live_unavailable_error(handle, method)
        entry = self._live_read_entry(handle)
        if entry is None or entry.get("kind") != "feed_only":
            raise self._live_unavailable_error(handle, method)
        feed = entry.get("feed")
        if not isinstance(feed, LiveSessionFeed):
            raise self._live_unavailable_error(handle, method)
        ref = handle.session_ref
        if not isinstance(ref, SessionRef):
            raise self._live_unavailable_error(handle, method)
        feed_gen = int(feed.generation)
        ref_gen = int(ref.generation or 0)
        if (feed_gen != ref_gen
                or str(feed.session_id) != str(ref.session_id or "")):
            raise HarnessError(
                "stale_generation",
                "feed generation 与只读句柄不匹配",
                details=self._feed_stale_details(
                    feed, ref_gen, method,
                    reason="feed_generation_mismatch"))
        if feed.closed:
            reason = str(feed.close_reason or "")
            if reason == "stale_generation":
                raise HarnessError(
                    "stale_generation",
                    "feed 已因 generation 切换失效",
                    details=self._feed_stale_details(
                        feed, ref_gen, method, reason=reason))
            raise HarnessError(
                "read_only_live_unavailable",
                f"只读会话视图未连接运行态：{method}",
                details={"method": method, "live": True,
                         "runtime_attached": False, "feed_only": True,
                         "reason": "feed_closed",
                         "feed_close_reason": reason})
        return feed, entry

    def _feed_stale_details(self, feed: LiveSessionFeed, handle_gen: int,
                            method: str, *, reason: str) -> dict:
        """stale_generation details：携带 live_seq/范围/generation/现状。"""
        live_seq = int(feed.latest_live_seq)
        earliest = int(feed.earliest_live_seq)
        feed_gen = int(feed.generation)
        return {
            "method": method,
            "live": True,
            "runtime_attached": False,
            "feed_only": True,
            "reason": str(reason),
            "session_id": str(feed.session_id),
            "generation": feed_gen,
            "feed_generation": feed_gen,
            "handle_generation": int(handle_gen),
            "live_seq": live_seq,
            "earliest_live_seq": earliest,
            "latest_live_seq": live_seq,
            "ring_earliest_live_seq": earliest,
            "ring_latest_live_seq": live_seq,
            "resync_required": True,
        }

    def _runtime_live_feed(self, runtime: Any, method: str) -> LiveSessionFeed:
        """runtime-attached 路径取当前 generation feed（缺 feed fail-visible）。"""
        getter = getattr(runtime, "_live_feed_current", None)
        if not callable(getter):
            raise HarnessError(
                "read_only_live_unavailable",
                f"只读会话视图未连接运行态：{method}",
                details={"method": method, "live": True,
                         "runtime_attached": True, "feed_only": False,
                         "reason": "feed_unavailable"})
        try:
            feed = getter()
        except HarnessError:
            raise
        except Exception as exc:                           # noqa: BLE001
            _raise_mapped(exc)
        if not isinstance(feed, LiveSessionFeed):
            raise HarnessError(
                "read_only_live_unavailable",
                f"只读会话视图未连接运行态：{method}",
                details={"method": method, "live": True,
                         "runtime_attached": True, "feed_only": False,
                         "reason": "feed_unavailable"})
        if feed.closed:
            reason = str(feed.close_reason or "")
            if reason == "stale_generation":
                live_seq = int(feed.latest_live_seq)
                earliest = int(feed.earliest_live_seq)
                raise HarnessError(
                    "stale_generation",
                    "live feed generation 已失效",
                    details={"method": method, "live": True,
                             "runtime_attached": True, "feed_only": False,
                             "reason": reason,
                             "session_id": str(feed.session_id),
                             "generation": int(feed.generation),
                             "feed_generation": int(feed.generation),
                             "live_seq": live_seq,
                             "earliest_live_seq": earliest,
                             "latest_live_seq": live_seq,
                             "ring_earliest_live_seq": earliest,
                             "ring_latest_live_seq": live_seq,
                             "resync_required": True})
            raise HarnessError(
                "read_only_live_unavailable",
                f"只读会话视图未连接运行态：{method}",
                details={"method": method, "live": True,
                         "runtime_attached": True, "feed_only": False,
                         "reason": "feed_closed",
                         "feed_close_reason": reason})
        runtime_ref = getattr(runtime, "session_ref", None)
        if isinstance(runtime_ref, SessionRef) and (
                feed.session_id != str(runtime_ref.session_id or "")
                or int(feed.generation) != int(runtime_ref.generation or 0)):
            live_seq = int(feed.latest_live_seq)
            earliest = int(feed.earliest_live_seq)
            raise HarnessError(
                "stale_generation",
                "live feed generation 与 runtime 不匹配",
                details={"method": method, "live": True,
                         "runtime_attached": True, "feed_only": False,
                         "reason": "feed_generation_mismatch",
                         "session_id": str(feed.session_id),
                         "generation": int(feed.generation),
                         "feed_generation": int(feed.generation),
                         "live_seq": live_seq,
                         "earliest_live_seq": earliest,
                         "latest_live_seq": live_seq,
                         "ring_earliest_live_seq": earliest,
                         "ring_latest_live_seq": live_seq,
                         "resync_required": True})
        return feed

    def _track_read_subscription(self, handle: SessionReadHandle,
                                 subscription: Any) -> None:
        """把 event.follow 订阅挂到只读句柄（session.close 只释放自身订阅）。"""
        with self._read_lock:
            entry = self._live_reads.get(id(handle))
            ok = entry is not None and entry.get("handle") is handle
            if ok:
                subs = entry.setdefault("subscriptions", set())
                subs.add(subscription)
        if not ok:
            try:
                subscription.close()
            except Exception:                          # noqa: BLE001
                pass
            raise self._live_unavailable_error(handle, "event.follow")

    def _untrack_read_subscription(self, handle: SessionReadHandle,
                                   subscription: Any) -> None:
        with self._read_lock:
            entry = self._live_reads.get(id(handle))
            if entry is not None and entry.get("handle") is handle:
                subs = entry.get("subscriptions")
                if isinstance(subs, set):
                    subs.discard(subscription)

    def _resolve_live_read(self, handle: SessionReadHandle,
                           method: str) -> tuple[Any, Attachment]:
        """Live observer read handle -> (已打开 runtime, observer attachment)。"""
        if (not isinstance(handle, SessionReadHandle)
                or not handle.live or not handle.runtime_attached):
            raise self._live_unavailable_error(handle, method)
        entry = self._live_read_entry(handle)
        if entry is None:
            raise self._live_unavailable_error(handle, method)
        runtime_ref = entry["runtime_ref"]
        try:
            runtime = self._host.get(runtime_ref)
            attachment = runtime.get_attachment(entry["attachment_id"])
            if attachment is None:
                if entry["attachment_id"] in getattr(
                        runtime, "_stale_attachments", {}):
                    raise HarnessError(
                        "stale_generation",
                        "observer attachment 已因 generation 切换失效")
                raise HarnessError(
                    "attachment_not_found",
                    f"attachment 不存在：{entry['attachment_id']!r}")
            if attachment.session_ref != runtime.session_ref:
                raise HarnessError(
                    "stale_generation", "attachment 与当前 session generation 不匹配")
            if attachment.role != "observer":
                raise HarnessError(
                    "permission_denied", "只读会话句柄的 attachment 不是 observer")
            return runtime, attachment
        except HarnessError:
            raise
        except Exception as exc:                           # noqa: BLE001
            _raise_mapped(exc)

    def _close_live_read(self, handle: SessionReadHandle, *, method: str) -> None:
        """释放单个 live 只读句柄（observer attachment 或 feed 订阅）。

        - `(T,F)` feed-live：只关闭该句柄名下 event.follow 订阅并移除注册项，
          不关闭 feed、不影响 writer/runtime；
        - `(T,T)` runtime-live：关闭该句柄名下订阅并 detach 自身 observer
          attachment；writer/runtime 继续。
        """
        if not isinstance(handle, SessionReadHandle):
            raise HarnessError(
                "invalid_argument",
                f"需要 SessionReadHandle，收到 {type(handle).__name__}")
        entry = self._live_read_entry(handle)
        if entry is None or not handle.live:
            raise self._live_unavailable_error(handle, method)
        kind = str(entry.get("kind") or "")
        if kind == "runtime_attached":
            if not handle.runtime_attached:
                raise self._live_unavailable_error(handle, method)
        elif kind == "feed_only":
            if handle.runtime_attached:
                raise self._live_unavailable_error(handle, method)
        else:
            raise self._live_unavailable_error(handle, method)
        with self._read_lock:
            current = self._live_reads.get(id(handle))
            if current is not entry:
                raise self._live_unavailable_error(handle, method)
            self._live_reads.pop(id(handle), None)
            subscriptions = list(entry.get("subscriptions") or ())
        for subscription in subscriptions:
            try:
                subscription.close()
            except Exception:                          # noqa: BLE001
                pass
        if kind == "feed_only":
            return
        try:
            runtime = self._host.get(entry["runtime_ref"])
        except (SessionNotOpen, StaleGeneration):
            return
        try:
            found = runtime.get_attachment(entry["attachment_id"])
            if found is not None and found.role == "observer":
                runtime.detach(entry["attachment_id"])
        except (AttachmentError, ValueError, KeyError):
            return

    def _reject_controller_only_read_handle(self, handle: Any,
                                            method: str) -> None:
        """controller-only 方法：durable 句柄仍 live_unavailable；live 句柄 read_only。"""
        if isinstance(handle, SessionReadHandle):
            kind = ("mutation" if self._read_handle_claims_live(handle)
                    else "live")
            self._reject_read_handle(handle, method, kind=kind)

    def _session_count(self, root: str) -> tuple[int | None, bool]:
        try:
            return len(self._catalog(root).sessions()), True
        except Exception:                                  # noqa: BLE001
            return None, False

    def _same_path(self, left: str, right: str) -> bool:
        from deeparche.product.orch.workspaces import path_key
        return path_key(left) == path_key(right)

    def _workspace_info(
            self, path: str, *,
            entry: Any = None,
            include_session_count: bool = True,
            session_count: Any = _UNSET,
            readable: bool = True) -> WorkspaceInfo:
        status = self._workspace_service.trust_status(path)
        active = self._same_path(path, self.work_dir)
        if session_count is _UNSET:
            if include_session_count:
                session_count, count_readable = self._session_count(path)
                count_state = "known" if count_readable else "unreadable"
                readable = readable and count_readable
            else:
                session_count = None
                count_state = "not_requested"
        else:
            count_state = "known" if session_count is not None else "unreadable"
        if entry is None:
            name = os.path.basename(str(path).rstrip("\\/")) or str(path)
            return WorkspaceInfo(
                workspace_id=str(path), root=str(path), name=name,
                alias="", source=("active" if active else "unregistered"),
                pinned=False, trusted=status.trusted, active=active,
                session_count=session_count, session_count_state=count_state,
                readable=readable)
        return WorkspaceInfo(
            workspace_id=str(entry.path), root=str(entry.path),
            name=(str(getattr(entry, "name", "") or "")
                  or os.path.basename(str(entry.path).rstrip("\\/"))
                  or str(entry.path)),
            alias=str(getattr(entry, "alias", "") or ""),
            source=str(getattr(entry, "source", "") or ""),
            pinned=bool(getattr(entry, "pinned", False)),
            trusted=status.trusted, active=active,
            session_count=session_count, session_count_state=count_state,
            readable=readable)

    def _entry(self, ref: str) -> Any:
        """已登记条目（路径精确 > alias > name；歧义/未命中可见拒绝）。"""
        try:
            entry = self._workspace_service.resolve(ref)
        except ValueError as exc:
            raise HarnessError("workspace_ambiguous", str(exc)) from exc
        if entry is None:
            raise HarnessError(
                "workspace_not_found", f"工作区未登记：{ref!r}",
                details={"ref": str(ref)})
        return entry

    def _resolve_workspace(self, ref: str, *,
                           include_session_count: bool = True) -> WorkspaceInfo:
        """引用解析：已登记（别名/名称/路径）或现存未登记目录。"""
        text = _text(ref, "workspace_ref", required=True)
        try:
            entry = self._workspace_service.resolve(text)
        except ValueError as exc:
            raise HarnessError("workspace_ambiguous", str(exc)) from exc
        if entry is not None:
            return self._workspace_info(
                entry.path, entry=entry,
                include_session_count=include_session_count)
        candidate = self._workspace_service.path_candidate(text)
        if os.path.isdir(candidate):
            return self._workspace_info(
                candidate, include_session_count=include_session_count)
        raise HarnessError(
            "workspace_not_found", f"工作区不存在：{ref!r}",
            details={"ref": text})

    # ---- 内部：session/runtime ----

    def _open_ref(self, ref: SessionRef, *, restore: bool,
                  owner_id: str) -> SessionHandle:
        root = self._canonical_work_dir(ref.work_dir, required=True)
        sid = _text(ref.session_id, "session_id", required=True)
        catalog = self._catalog(root)
        resolution = catalog.resolve(sid)
        if resolution.error:
            raise _resolution_error(resolution, ref=sid)
        target = SessionRef(root, sid, 0)
        factory = self._factory(restore=restore)
        result = self._host.open(target, runtime_factory=factory)
        runtime = result.runtime
        actual_ref = runtime.session_ref
        owner = _text(owner_id, "owner_id") or f"harness-{uuid.uuid4().hex}"
        lease = self._host.acquire_writer(actual_ref, owner)
        try:
            attachment = runtime.attach("controller")
        except BaseException:
            # 只在本次调用**新建** runtime 时回滚 writer；复用既有 runtime
            # 时释放会把原持有者的 lease 静默撤掉（同 owner 重复 open）。
            if result.created:
                self._host.release_writer(actual_ref, owner)
            raise
        return SessionHandle(
            session_ref=actual_ref,
            attachment=attachment,
            owner_id=owner,
            lease_id=str(getattr(lease, "lease_id", "") or ""),
            created=bool(result.created),
        )

    def _factory(self, *, restore: bool) -> Callable[[SessionRef], Any]:
        if self._runtime_factory is not None:
            injected = self._runtime_factory

            def _injected(ref: SessionRef) -> Any:
                # open/resume 意图必须传给注入 factory（0 兼容协议升级）：
                # 渠道 host/嵌入方据此决定是否应用产品配置恢复。
                return injected(ref, restore=restore)

            return _injected

        def _make(ref: SessionRef) -> Any:
            from deeparche.product.api import ProductRuntime
            if not str(ref.session_id or ""):
                # pending：内部 session_id 由装配生成（客户端不可指定）；
                # 不传 session_id ⇒ 只建内存 pending，不做 resume/落盘。
                return ProductRuntime(
                    work_dir=ref.work_dir,
                    restore_product_state=False,
                )
            return ProductRuntime(
                work_dir=ref.work_dir,
                session_id=ref.session_id,
                restore_product_state=bool(restore),
            )

        return _make

    def _open_pending(self, root: str, owner_id: str) -> SessionHandle:
        """建 pending runtime 并纳入 Host（首次 turn 才物化）。

        内部 ID 由装配生成（`SessionRef.session_id`），不接受客户端自定义；
        失败路径关闭已构造 runtime，不留未登记活引用。
        """
        runtime = self._factory(restore=False)(SessionRef(root, "", 0))
        if runtime is None:
            raise HarnessError(
                "internal_error", "pending runtime 构造返回 None")
        ref = getattr(runtime, "session_ref", None)
        if ref is None or not str(getattr(ref, "session_id", "") or ""):
            try:
                runtime.close()
            except Exception:                              # noqa: BLE001
                pass
            raise HarnessError(
                "internal_error",
                "pending session 未生成内部 session_id")
        try:
            self._host.adopt(runtime, session_ref=ref)
        except BaseException:
            try:
                runtime.close()
            except Exception:                              # noqa: BLE001
                pass
            raise
        owner = _text(owner_id, "owner_id") or f"harness-{uuid.uuid4().hex}"
        try:
            lease = self._host.acquire_writer(ref, owner)
            attachment = runtime.attach("controller")
        except BaseException:
            try:
                self._host.close(ref)
            except Exception:                              # noqa: BLE001
                pass
            raise
        return SessionHandle(
            session_ref=ref,
            attachment=attachment,
            owner_id=owner,
            lease_id=str(getattr(lease, "lease_id", "") or ""),
            created=True,
        )

    def _switch_base(self, root: str) -> None:
        """切换 facade 默认工作区（不触碰已打开 runtime 的装配）。"""
        self.work_dir = self._workspace_service.path_candidate(root)
        self._workspace_service = WorkspaceService(self.work_dir)

    def _resolve_handle(
            self, handle: SessionHandle, *, on_read_only: str = "live",
            method: str = "runtime") -> tuple[Any, Attachment]:
        """句柄 → 活跃 runtime + 仍有效的 attachment（generation 单源校验）。

        - `SessionHandle`：原 controller/observer attachment 路径；
        - live `SessionReadHandle(live=True, runtime_attached=True)`：解析为
          已打开的同一 runtime + 其专属 observer attachment（只读）；
        - durable `SessionReadHandle`：runtime-only 读 `read_only_live_unavailable`；
        - read handle 的 mutation 路径统一 `read_only`。
        """
        if isinstance(handle, SessionReadHandle):
            if on_read_only in ("mutation", "unsupported"):
                self._reject_read_handle(
                    handle, method, kind=on_read_only)
            runtime, attachment = self._resolve_live_read(handle, method)
            return runtime, attachment
        if not isinstance(handle, SessionHandle):
            raise HarnessError(
                "invalid_argument",
                f"需要 SessionHandle，收到 {type(handle).__name__}")
        try:
            runtime = self._host.get(handle.session_ref)
            attachment = runtime.get_attachment(
                handle.attachment.attachment_id)
            if attachment is None:
                raise HarnessError(
                    "attachment_not_found",
                    f"attachment 不存在："
                    f"{handle.attachment.attachment_id!r}")
            if attachment.session_ref != runtime.session_ref:
                raise HarnessError(
                    "stale_generation",
                    "attachment 与当前 session generation 不匹配")
            return runtime, attachment
        except HarnessError:
            raise
        except Exception as exc:                           # noqa: BLE001
            _raise_mapped(exc)

    def _runtime(self, handle: SessionHandle, *,
                 on_read_only: str = "live",
                 method: str = "runtime") -> Any:
        runtime, _attachment = self._resolve_handle(
            handle, on_read_only=on_read_only, method=method)
        return runtime

    def _runtime_mutation(self, handle: SessionHandle) -> Any:
        """写操作/命令执行路径的 runtime 访问（只读句柄统一 read_only）。"""
        runtime = self._runtime(
            handle, on_read_only="mutation",
            method="command.execute")
        self._lifecycle_guard(runtime, "command.execute")
        return runtime

    def _command_attachment(self, handle: Any) -> Attachment:
        _runtime, attachment = self._resolve_handle(
            handle, method="command.candidates")
        return attachment

    def _require_controller(
            self, handle: SessionHandle, *, method: str = "runtime"
    ) -> tuple[Any, Attachment]:
        if isinstance(handle, SessionReadHandle):
            self._reject_read_handle(
                handle, method, kind="mutation")
        runtime, attachment = self._resolve_handle(handle)
        if attachment.role != "controller":
            raise HarnessError(
                "permission_denied", "observer attachment 只读")
        return runtime, attachment

    # ---- 内部：driver lease（同会话单 driver；turn_busy 可见） ----

    @staticmethod
    def _driver_key(runtime: Any) -> int:
        """lease 作用域 = 本进程 ProductRuntime（rekey 后仍是同一队列 owner）。"""
        return id(runtime)

    @contextmanager
    def _runtime_driver_gate(self, runtime: Any) -> Iterator[None]:
        """per-runtime driver 串行化 gate（锁序 gate → _driver_lock）。

        每个 runtime 独立 gate，慢取消只阻塞同 runtime，不阻塞其他会话；
        引用计数最后持有者释放后回收条目（无 gate 字典泄漏、无并发重复
        创建）。`_release_driver` 不拿 gate（旧 worker 不被取消路径反等）。
        """
        key = self._driver_key(runtime)
        with self._driver_gate_lock:
            entry = self._driver_gates.get(key)
            if entry is None:
                entry = {"lock": threading.Lock(), "users": 0}
                self._driver_gates[key] = entry
            entry["users"] += 1
        gate = entry["lock"]
        acquired = False
        try:
            gate.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                gate.release()
            with self._driver_gate_lock:
                entry["users"] -= 1
                if entry["users"] <= 0:
                    if self._driver_gates.get(key) is entry:
                        del self._driver_gates[key]

    def _acquire_driver(self, runtime: Any, kind: str,
                        item_id: str = "") -> str:
        """取得唯一 driver lease；已有 driver → HarnessError(turn_busy)。"""
        key = self._driver_key(runtime)
        token = uuid.uuid4().hex
        with self._runtime_driver_gate(runtime):
            with self._driver_lock:
                holder = self._driver_leases.get(key)
                if holder is not None:
                    state = str(holder.get("state", "running") or "running")
                    retiring = state == "retiring"
                    reason = "retiring" if retiring else "busy"
                    raise HarnessError(
                        "turn_busy",
                        (f"会话正在取消收尾（retiring）："
                         f"{holder.get('kind', '')}"
                         if retiring else
                         f"会话已有 driver 在运行：{holder.get('kind', '')}"),
                        details={"kind": str(holder.get("kind", "")),
                                 "item_id": str(holder.get("item_id", "")),
                                 "state": state,
                                 "reason": reason,
                                 "retiring": retiring})
                self._driver_leases[key] = {
                    "token": token, "kind": str(kind),
                    "item_id": str(item_id or ""),
                    "state": "running",
                    "cancel_event": threading.Event(),
                    "waiter": None}
        return token

    def _set_driver_item(self, runtime: Any, token: str,
                         item_id: str) -> None:
        """入队后补登 driver 正在驱动的条目 id（仅诊断投影）。"""
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is not None and holder.get("token") == token:
                holder["item_id"] = str(item_id or "")

    def _bind_driver_waiter(self, runtime: Any, token: str,
                            callback: Callable[[], None]) -> None:
        """绑定本 driver 的取消唤醒回调（已 retiring 立即触发，不丢取消）。"""
        key = self._driver_key(runtime)
        retiring = False
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is not None and holder.get("token") == token:
                holder["waiter"] = callback
                retiring = holder.get("state") == "retiring"
        if retiring:
            try:
                callback()
            except Exception:                         # noqa: BLE001
                pass

    def _driver_cancel_event(self, runtime: Any,
                             token: str) -> threading.Event | None:
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is not None and holder.get("token") == token:
                return holder.get("cancel_event")
            return None

    def _driver_state(self, runtime: Any, token: str | None = None
                      ) -> str | None:
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is None:
                return None
            if token is not None and holder.get("token") != token:
                return None
            return str(holder.get("state", "running") or "running")

    def _cancel_driver_in_gate(
            self, runtime: Any, token: str | None = None
    ) -> tuple[bool, Callable[[], None] | None, str]:
        """gate 已持有：匹配/置 retiring/唤醒 + runtime.cancel。

        返回 `(matched, waiter, target_token)`；waiter 交由调用方在释放
        `_driver_lock` 与 gate 之后执行（锁外、异常隔离）。
        `token=None` 无 holder 时仍调 runtime.cancel（保留后台取消语义）；
        指定 token 且无 holder/不匹配时不调用 runtime.cancel。
        """
        key = self._driver_key(runtime)
        waiter = None
        matched = False
        target_token = ""
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is not None and (token is None
                                       or holder.get("token") == token):
                matched = True
                target_token = str(holder.get("token") or "")
                holder["state"] = "retiring"
                event = holder.get("cancel_event")
                if event is not None:
                    event.set()
                waiter = holder.get("waiter")
                self._driver_lock.notify_all()
        if token is None or matched:
            try:
                runtime.cancel()
            except Exception:                         # noqa: BLE001
                pass
        return matched, waiter, target_token

    @staticmethod
    def _run_driver_waiter(waiter: Callable[[], None] | None) -> None:
        if waiter is None:
            return
        try:
            waiter()
        except Exception:                             # noqa: BLE001
            pass

    def _request_driver_cancel(self, runtime: Any,
                               token: str | None = None) -> bool:
        """请求取消 driver：置 retiring/唤醒 waiter + gate 内 runtime.cancel。

        `token=None` = 取消当前 driver（无 driver 时仍调 runtime.cancel——
        `turn.cancel` 幂等路径）；指定 token 时只作用于本 token（旧 close
        不得触碰新 driver）。per-runtime gate 串行化 acquire/cancel：旧 token
        在取消期间释放后，新 driver 必须等 runtime.cancel 完成才能 acquire；
        waiter 在释放 `_driver_lock` 与 gate 之后调用。不 join、不释放 lease
        （worker finally 释放）。
        """
        with self._runtime_driver_gate(runtime):
            matched, waiter, _target = self._cancel_driver_in_gate(
                runtime, token)
        self._run_driver_waiter(waiter)
        return matched

    def _release_driver(self, runtime: Any, token: str) -> None:
        """释放本 driver 的 lease（幂等；token 不匹配不误放他人；不拿 gate）。"""
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is not None and holder.get("token") == token:
                del self._driver_leases[key]
                self._driver_lock.notify_all()

    def _owns_driver(self, runtime: Any, token: str) -> bool:
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            return holder is not None and holder.get("token") == token

    def _driver_status(self, runtime: Any) -> dict | None:
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is None:
                return None
            return {"kind": str(holder.get("kind", "")),
                    "item_id": str(holder.get("item_id", "")),
                    "state": str(holder.get("state", "running")
                                 or "running")}

    def _wait_driver_settled(self, runtime: Any,
                             timeout: float | None = None) -> bool:
        """等待当前 driver lease 释放（worker settle 后）；返回是否已空。"""
        key = self._driver_key(runtime)
        deadline = (None if timeout is None
                    else time.monotonic() + float(timeout))
        with self._driver_lock:
            while key in self._driver_leases:
                if deadline is None:
                    self._driver_lock.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._driver_lock.wait(remaining)
            return True

    def _wait_driver_token_settled(self, runtime: Any, token: str,
                                   timeout: float | None = None) -> bool:
        """等待指定 token 释放（token-scoped；新 driver 不被误等）。"""
        key = self._driver_key(runtime)
        deadline = (None if timeout is None
                    else time.monotonic() + float(timeout))
        with self._driver_lock:
            while True:
                holder = self._driver_leases.get(key)
                if holder is None or holder.get("token") != token:
                    return True
                if deadline is None:
                    self._driver_lock.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._driver_lock.wait(remaining)

    def _cancel_and_wait_driver(self, runtime: Any,
                                timeout: float | None = None) -> bool:
        """同步取消并等待本回 driver settle（语义 A；controller-only 外层）。

        有 holder：per-runtime gate 内按该 token 取消（runtime.cancel 在
        gate 内完成），释放 gate/waiter 后按 token 等待 settle；返回 True
        表示该前景 driver 已 settle；timeout 到期未 settle 返回 False（仍
        retiring，不伪造）。无 holder：仍在 gate 内调用 runtime.cancel（同
        turn.cancel 清理后台任务/子代理/审批）后返回 True；wait 只等前景
        driver lease，不等待后台任务完成。
        """
        key = self._driver_key(runtime)
        waiter = None
        had_holder = False
        target_token = ""
        with self._runtime_driver_gate(runtime):
            with self._driver_lock:
                holder = self._driver_leases.get(key)
                if holder is not None:
                    had_holder = True
                    target_token = str(holder.get("token") or "")
            if had_holder and target_token:
                _matched, waiter, target = self._cancel_driver_in_gate(
                    runtime, target_token)
                if target:
                    target_token = target
            else:
                _matched, waiter, _target = self._cancel_driver_in_gate(
                    runtime, None)
        self._run_driver_waiter(waiter)
        if not had_holder:
            return True
        return self._wait_driver_token_settled(
            runtime, target_token, timeout)

    def _driver_busy_snapshot(self, runtime: Any) -> dict | None:
        key = self._driver_key(runtime)
        with self._driver_lock:
            holder = self._driver_leases.get(key)
            if holder is None:
                return None
            return {
                "kind": str(holder.get("kind", "")),
                "item_id": str(holder.get("item_id", "")),
                "state": str(holder.get("state", "running") or "running"),
            }

    @staticmethod
    def _raise_lifecycle_busy(snapshot: dict | None, method: str, *,
                              only_retiring: bool = False) -> None:
        if snapshot is None:
            return
        state = snapshot["state"]
        if only_retiring and state != "retiring":
            return
        retiring = state == "retiring"
        reason = "retiring" if retiring else "busy"
        message = (
            f"会话正在取消收尾（retiring），生命周期操作已拒绝：{method}"
            if retiring else
            f"会话回合运行中（{state}），生命周期操作已拒绝：{method}")
        raise HarnessError(
            "turn_busy", message,
            details={"method": method, **snapshot,
                     "reason": reason, "retiring": retiring})

    def _lifecycle_guard(self, runtime: Any, method: str, *,
                         only_retiring: bool = False) -> None:
        """生命周期闸：driver active/retiring 未 settle 时 fail-visible turn_busy。

        driver 已 retiring 时立即 fail-visible（不被慢 cancel 阻塞）；无
        driver 时持同 per-runtime gate 与进行中的 token=None cancel 串行化。
        """
        snapshot = self._driver_busy_snapshot(runtime)
        self._raise_lifecycle_busy(
            snapshot, method, only_retiring=only_retiring)
        with self._runtime_driver_gate(runtime):
            snapshot = self._driver_busy_snapshot(runtime)
            self._raise_lifecycle_busy(
                snapshot, method, only_retiring=only_retiring)

    @contextmanager
    def _lifecycle_mutation(self, runtime: Any, method: str, *,
                            only_retiring: bool = False) -> Iterator[None]:
        """生命周期 mutation：guard + 操作全程持 per-runtime gate。

        runtime.cancel 完成前不允许同 runtime 生命周期操作把 driver 视为
        空闲而关闭/重建；driver retiring 时立即 fail-visible turn_busy。
        """
        snapshot = self._driver_busy_snapshot(runtime)
        self._raise_lifecycle_busy(
            snapshot, method, only_retiring=only_retiring)
        with self._runtime_driver_gate(runtime):
            snapshot = self._driver_busy_snapshot(runtime)
            self._raise_lifecycle_busy(
                snapshot, method, only_retiring=only_retiring)
            yield

    # ---- 内部：queue.create 回调转发槽（仅事件/审批/展示路由） ----

    def _register_drive_slot(self, runtime: Any, item_id: str,
                             slot: "_DriveCallbacks") -> None:
        key = (self._driver_key(runtime), str(item_id))
        with self._drive_slot_lock:
            self._drive_slots[key] = slot

    def _pop_drive_slot(self, runtime: Any,
                        item_id: str) -> "_DriveCallbacks | None":
        key = (self._driver_key(runtime), str(item_id))
        with self._drive_slot_lock:
            return self._drive_slots.pop(key, None)

    def _discard_drive_slots(self, runtime: Any, item_ids: Any) -> None:
        runtime_key = self._driver_key(runtime)
        with self._drive_slot_lock:
            for item_id in item_ids:
                self._drive_slots.pop(
                    (runtime_key, str(item_id)), None)

    def _discard_all_drive_slots(self, runtime: Any) -> None:
        """会话切换：旧 pending 被旧队列丢弃 ⇒ 对应转发槽一并清理。"""
        runtime_key = self._driver_key(runtime)
        with self._drive_slot_lock:
            stale = [key for key in self._drive_slots
                     if key[0] == runtime_key]
            for key in stale:
                del self._drive_slots[key]

    def _prune_drive_slots(self, runtime: Any, attachment: Attachment) -> None:
        """清理该 runtime 已不在 pending/in_flight 的槽。"""
        pending = {
            str(row.get("item_id") or "")
            for row in _iter_queue_rows(runtime, attachment)}
        queue_obj = getattr(runtime, "input_queue", None)
        flying = (queue_obj.in_flight_item
                  if queue_obj is not None else None)
        if flying:
            pending.add(str(flying.get("item_id") or ""))
        runtime_key = self._driver_key(runtime)
        with self._drive_slot_lock:
            stale = [key for key in self._drive_slots
                     if key[0] == runtime_key and key[1] not in pending]
            for key in stale:
                del self._drive_slots[key]

    def _unsupported(self, name: str) -> None:
        reason = UNSUPPORTED_CAPABILITIES.get(name, "当前无底层能力")
        raise HarnessError(
            "unsupported_capability",
            f"{name} 不在当前公共面：{reason}",
            details={"capability": name, "reason": reason})

    def _input_attachments(self, runtime: Any) -> Any:
        """InputAttachmentService（工作区单源；配置从当前来源层读取）。"""
        from deeparche.product.orch.config import load_config
        from deeparche.product.orch.input_attachment import (
            InputAttachmentService,
        )

        work_dir = str(getattr(runtime, "work_dir", "") or "")
        if not work_dir:
            raise HarnessError(
                "internal_error", "runtime 缺少 work_dir（既有契约）")
        return InputAttachmentService(
            work_dir, toml_config=load_config(work_dir))

    def _rekey_after_command(self, handle: SessionHandle, runtime: Any,
                             new_ref: SessionRef) -> SessionHandle:
        """命令改变会话后的 Host 接续（不复制命令 handler 业务）。

        `/new`、`/sessions resume|fork`、`/cd`、`/workspace use` 会在同一
        runtime 上换 session/work_dir/generation：旧 attachment 已不可用
        （或已由命令自身 detach），这里统一失效旧句柄、把 Host registry
        key/writer lease 迁到新坐标，并用同一 writer 重新取 controller。
        """
        with self._lifecycle_mutation(
                runtime, "session.rebind", only_retiring=True):
            runtime.detach_all()
            # 会话切换：旧队列 pending 不迁移，其 drive 回调槽一并失效。
            self._discard_all_drive_slots(runtime)
            try:
                self._host.rekey(handle.session_ref, new_ref)
            except ValueError as exc:
                raise HarnessError(
                    "command_session_rekey_failed", str(exc),
                    details={"session_id": str(new_ref.session_id)}) from exc
            attachment = runtime.attach("controller")
            if self._same_path(handle.session_ref.work_dir, self.work_dir):
                self._switch_base(new_ref.work_dir)
            return SessionHandle(
                session_ref=new_ref,
                attachment=attachment,
                owner_id=handle.owner_id,
                lease_id=handle.lease_id,
                created=False,
            )

    # ---- 启动/能力只读投影（CLI 启动台；不暴露内部对象） ----

    def startup(self, handle: SessionHandle | SessionReadHandle) -> StartupInfo:
        """当前会话启动台投影（provider/model/agent/sandbox/trust/能力面）。"""
        with _mapped():
            runtime, _attachment = self._resolve_handle(
                handle, method="startup")
            return self._startup_info(runtime)

    def capabilities(
            self, handle: SessionHandle | SessionReadHandle) -> CapabilitiesInfo:
        """当前会话能力只读投影（tools/commands/skills/mcp/presets/压缩）。"""
        with _mapped():
            runtime, _attachment = self._resolve_handle(
                handle, method="capabilities")
            return self._capabilities_info(runtime)

    @staticmethod
    def _runtime_thinking(runtime: Any) -> tuple[bool, str]:
        """runtime 的 live thinking 投影（F0/PLAN-000422 T1 单一真源）。

        优先 `components.adapter.thinking`（`/thinking` 的实际写入点，与
        `llm.adapter` 同一实例）；adapter/thinking 不可用才回退启动 args。
        本层不重算模型配置——模型默认档位只作为命令面/adapter 的解析输入。
        """
        from deeparche.product.api.runtime import live_thinking_state

        live = live_thinking_state(getattr(runtime, "components", None))
        if live is not None:
            return live
        args = getattr(runtime, "args", None)
        return (bool(getattr(args, "thinking", False)),
                str(getattr(args, "thinking_effort", "") or ""))

    def _restore_info(self, runtime: Any, session_id: str = "") -> SessionRestoreInfo:
        """把 runtime 的恢复记录（或现场 active 值）投影为稳定 DTO。

        `open`/新会话/未请求恢复（无 `_restore_info` 记录）→
        `restore_requested=False`、`restore_skipped_reason="open_no_restore"`；
        `resume` 记录存在 → requested=True，按既有 source/restored 语义映射
        applied 与 skipped_reason（`no_checkpoint` / `fallback` / 空）。
        渠道 runtime 与普通 session 走同一投影，不建渠道专用状态。
        """
        info = getattr(runtime, "_restore_info", None)
        if isinstance(info, dict) and (
                not session_id
                or str(info.get("session_id") or "") == str(session_id)):
            source = str(info.get("source") or "none")
            restored = bool(info.get("restored", False))
            if restored:
                skipped_reason = ""
            elif source == "fallback":
                skipped_reason = "fallback"
            else:
                skipped_reason = "no_checkpoint"
            return SessionRestoreInfo(
                source=source,
                restored=restored,
                fallback_reason=str(info.get("fallback_reason") or ""),
                saved_provider=str(info.get("saved_provider") or ""),
                saved_model=str(info.get("saved_model") or ""),
                saved_agent=str(info.get("saved_agent") or ""),
                saved_effort=str(info.get("saved_effort") or ""),
                active_provider=str(info.get("active_provider") or ""),
                active_model=str(info.get("active_model") or ""),
                active_agent=str(info.get("active_agent") or ""),
                active_effort=str(info.get("active_effort") or ""),
                restore_requested=True,
                restore_applied=restored,
                restore_skipped_reason=skipped_reason)
        # open / 新会话 / 会话已切走：不冒充恢复结果；只报 checkpoint 与
        # 当前运行时实际值（saved_* 仅作只读对照，restored=False）。
        components = getattr(runtime, "components", None)
        session = getattr(components, "session", None)
        checkpoint = (getattr(session, "checkpoint", None)
                      if session is not None else None)
        checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
        _thinking, _effort = self._runtime_thinking(runtime)
        return SessionRestoreInfo(
            source="none",
            restored=False,
            fallback_reason="",
            saved_provider=str(checkpoint.get("provider") or ""),
            saved_model=str(checkpoint.get("model") or ""),
            saved_agent=str(checkpoint.get("agent") or ""),
            saved_effort=str(checkpoint.get("thinking_effort") or ""),
            active_provider=str(getattr(runtime, "_active_provider", "")
                                or getattr(runtime, "_provider", "") or ""),
            active_model=str(getattr(runtime, "_active_model", "")
                             or getattr(runtime, "_model", "") or ""),
            active_agent=str(getattr(runtime, "_active_agent", "") or ""),
            active_effort=_effort,
            restore_requested=False,
            restore_applied=False,
            restore_skipped_reason="open_no_restore")

    @staticmethod
    def _live_pricing_source(runtime: Any, spec: Any, model: str) -> str:
        """启动台 Pricing 投影：与 `/config` 同一现场解析入口。

        OUT-000671 / PLAN-000424 T1：`/sessions resume`（`cmd_resume`）会
        重建 adapter/pricing，但不保证回写 `runtime._pricing_source`——启动台
        若读该缓存就会显示启动模型的陈旧来源。这里用 active spec +
        active model + cost presets 现场 `resolve_pricing`（与 `/config`
        `cmd_config` 同一函数），不把缓存当唯一来源。
        spec/model 不完整或解析不可用时沿用既有缓存值/空占位——纯展示投影
        不崩溃，也不新增第二 pricing 状态。
        """
        if spec is not None and model:
            try:
                from deeparche.orch.providers import resolve_pricing
                return str(resolve_pricing(
                    spec, model, getattr(runtime, "_cost_presets", None))[1]
                    or "")
            except Exception:                            # noqa: BLE001
                pass
        return str(getattr(runtime, "_pricing_source", "") or "")

    def _startup_info(self, runtime: Any) -> StartupInfo:
        providers = getattr(runtime, "_providers", None) or {}
        provider_id = str(
            getattr(runtime, "_active_provider", "")
            or getattr(runtime, "_provider", "")
            or "")
        spec = providers.get(provider_id) if isinstance(providers, dict) else None
        model = str(
            getattr(runtime, "_active_model", "")
            or getattr(runtime, "_model", "")
            or "")
        components = getattr(runtime, "components", None)
        adapter = getattr(getattr(components, "llm", None), "adapter", None)
        compaction = getattr(components, "compaction", None)
        work_dir = str(getattr(runtime, "work_dir", "") or "")
        status = self._workspace_service.trust_status(work_dir)
        assembly = getattr(runtime, "assembly", None)
        start_preset = getattr(assembly, "start_preset", None)
        sandbox = getattr(runtime, "sandbox", None)
        max_output = getattr(adapter, "max_output_tokens", None)
        # F0（PLAN-000422 T1）：thinking 与命令面同一 live 真源，args 只作
        # 兜底（不再唯一读陈旧 args）。
        _thinking, _thinking_effort = self._runtime_thinking(runtime)
        subagent_configs = tuple(sorted(
            str(name) for name in
            (getattr(assembly, "subagent_configs", None) or {})))
        subagent_policy = dict(
            getattr(assembly, "subagent_policy", None) or {})
        trust_paths = tuple(
            _config_path_info(cp)
            for cp in config_paths(work_dir)
        ) if work_dir else ()
        return StartupInfo(
            session_ref=runtime.session_ref,
            work_dir=work_dir,
            provider=provider_id,
            model=model,
            protocol=str(getattr(spec, "protocol", "") or ""),
            endpoint=str(getattr(spec, "base_url", "") or ""),
            thinking=_thinking,
            thinking_effort=_thinking_effort,
            context_window=int(getattr(compaction, "max_tokens", 0) or 0),
            max_output_tokens=(
                int(max_output) if isinstance(max_output, int)
                and not isinstance(max_output, bool) else None),
            agent=str(
                getattr(runtime, "_active_agent", "")
                or getattr(start_preset, "name", "")
                or ""),
            sandbox_mode=str(getattr(runtime, "sandbox_mode", "") or ""),
            sandbox_effective=(type(sandbox).__name__
                               if sandbox is not None else ""),
            sandbox_source=str(
                getattr(runtime, "_sandbox_source", "") or ""),
            trust_policy=str(getattr(runtime, "trust_policy", "") or ""),
            trust=WorkspaceTrustInfo(
                path=str(status.path),
                trusted=bool(status.trusted),
                exact=bool(status.exact),
                active=self._same_path(str(status.path), self.work_dir)),
            provider_name=str(getattr(spec, "name", "") or ""),
            model_map=dict(getattr(spec, "model_map", None) or {}),
            pricing_source=self._live_pricing_source(runtime, spec, model),
            subagent_configs=subagent_configs,
            subagent_policy=subagent_policy,
            trust_paths=trust_paths,
            snapshot_unavailable_reason=str(
                getattr(components, "snapshot_unavailable_reason", "") or ""),
            capabilities=self._capabilities_info(runtime),
        )

    def _capabilities_info(self, runtime: Any) -> CapabilitiesInfo:
        components = getattr(runtime, "components", None)
        tools = getattr(runtime, "tools", None)
        tool_names = tuple(sorted(
            str(name) for name in (getattr(tools, "names", ()) or ())))
        rows: list[CommandInfo] = []
        list_commands = getattr(tools, "list_commands", None)
        if callable(list_commands):
            for spec in (list_commands() or ()):
                name = str(getattr(spec, "name", "") or "")
                if name:
                    rows.append(CommandInfo(
                        name=name,
                        help=str(getattr(spec, "help", "") or ""),
                        grammar=getattr(spec, "grammar", None)))
        skills = tuple(
            SkillCapability(
                name=str(getattr(skill, "name", "") or ""),
                description=str(getattr(skill, "description", "") or ""))
            for skill in (getattr(components, "discovered_skills", ()) or ()))
        mcp_rows: list[McpServerInfo] = []
        for item in (getattr(components, "mcp_results", ()) or ()):
            try:
                name, connected, error = item
            except (TypeError, ValueError):
                continue
            mcp_rows.append(McpServerInfo(
                name=str(name), connected=bool(connected),
                error=str(error or "")))
        presets_map = getattr(runtime, "agent_presets", None) or {}
        active_agent = str(getattr(runtime, "_active_agent", "") or "")
        assembly = getattr(runtime, "assembly", None)
        default_preset = getattr(assembly, "default_preset", None)
        default_name = str(getattr(default_preset, "name", "") or "")
        presets = tuple(
            PresetInfo(
                name=str(name),
                description=str(getattr(preset, "description", "") or ""),
                mode=str(getattr(preset, "mode", "") or ""),
                active=(str(name) == active_agent),
                default=(str(name) == default_name))
            for name, preset in sorted(presets_map.items()))
        from deeparche.product.orch.agents import agent_options
        agents = tuple(
            AgentInfo(name=str(name), description=str(desc or ""))
            for name, desc in agent_options(presets_map))
        model_name = str(
            getattr(runtime, "_active_model", "")
            or getattr(getattr(getattr(components, "llm", None),
                               "adapter", None), "model", "")
            or "")
        providers_map = getattr(runtime, "_providers", None) or {}
        active_provider = str(getattr(runtime, "_active_provider", "") or "")
        active_spec = (providers_map.get(active_provider)
                       if isinstance(providers_map, dict) else None)
        from deeparche.orch.model_config import resolve_model_config
        model_cfg = resolve_model_config(
            model_name, getattr(runtime, "_toml_config", None) or {}, {},
            model_map=getattr(active_spec, "model_map", None))
        efforts = tuple(
            str(item) for item in (model_cfg.get("thinking_efforts") or ()))
        provider_rows = tuple(
            ProviderInfo(
                name=str(getattr(spec, "id", "") or pid),
                display=str(getattr(spec, "name", "") or
                            getattr(spec, "id", "") or pid),
                default_model=str(getattr(spec, "default_model", "") or ""),
                models=tuple(
                    str(m) for m in (getattr(spec, "models", ()) or ())),
                base_url=str(getattr(spec, "base_url", "") or ""))
            for pid, spec in
            (sorted(providers_map.items())
             if isinstance(providers_map, dict) else ()))
        media_caps = getattr(getattr(runtime, "loop", None),
                             "capabilities", None) or {}
        modalities = tuple(
            str(item) for item in (media_caps.get("modalities") or ()))
        compaction = getattr(components, "compaction", None)
        return CapabilitiesInfo(
            tools=tool_names,
            commands=tuple(rows),
            skills=skills,
            mcp=tuple(mcp_rows),
            presets=presets,
            compaction=CompactionInfo(
                soft=float(getattr(compaction, "soft_ratio", 0.0) or 0.0),
                hard=float(getattr(compaction, "hard_ratio", 0.0) or 0.0),
                force=float(getattr(compaction, "force_ratio", 0.0) or 0.0),
                tail_tokens=int(
                    getattr(compaction, "tail_tokens", 0) or 0),
                tail_turns=int(
                    getattr(compaction, "tail_turns", 0) or 0),
                max_tokens=int(
                    getattr(compaction, "max_tokens", 0) or 0)),
            user_tools=tuple(
                str(name)
                for name in (getattr(components, "user_tools", ()) or ())),
            agent_options=agents,
            model_efforts=ModelEffortsInfo(
                model=model_name, efforts=efforts),
            providers=provider_rows,
            media=MediaCapabilities(
                modalities=modalities,
                attachment_media=self.attachment_media),
        )


# ============================================================
# Workspace API
# ============================================================

def _config_path_info(cp: Any) -> ConfigPathInfo:
    """`workspaces.ConfigPath` → 公共 `ConfigPathInfo`（展示数据投影单源）。"""
    return ConfigPathInfo(
        tier=str(cp.tier),
        label=str(cp.label),
        name=str(cp.name),
        path=(str(cp.path) if cp.path is not None else None),
        exists=bool(cp.exists),
        root=str(cp.root),
    )


class _WorkspaceAPI:
    """T1 WorkspaceService 的稳定投影（登记/解析/树/信任）。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def list(self, *, limit: int = WORKSPACE_LIST_DEFAULT_LIMIT,
             cursor: str | None = None,
             include_session_count: bool = False,
             ) -> PageResult[WorkspaceInfo, EntityPageMeta]:
        """已登记工作区分页（置顶优先 + 路径 tie-break；默认不统计会话数）。

        `limit` 正整数（默认 50、上限 500）；`cursor` 不透明、服务端校验；
        `include_session_count=False` 时 `session_count=None` 且
        `session_count_state="not_requested"`，不扫描会话目录。
        """
        with _mapped():
            if not isinstance(include_session_count, bool):
                raise HarnessError(
                    "invalid_argument",
                    "include_session_count 必须是 bool")
            ws = self._service._workspace_service
            page = ws.list(limit=limit, cursor=cursor)
            items = tuple(
                self._service._workspace_info(
                    entry.path, entry=entry,
                    include_session_count=include_session_count)
                for entry in page.entries)
            return _entity_page(
                items,
                has_more=page.has_more,
                next_cursor=_keyset_cursor(page.next_cursor, "forward"))

    def get(self, ref: str) -> WorkspaceInfo:
        """按引用取工作区（现有目录或已登记；不存在 ⇒ workspace_not_found）。"""
        with _mapped():
            return self._service._resolve_workspace(ref)

    def resolve(self, ref: str) -> WorkspaceInfo:
        """路径精确 > alias > name（歧义可见拒绝）。"""
        with _mapped():
            return self._service._resolve_workspace(ref)

    def create(self, path: str | None = None) -> WorkspaceCreateInfo:
        """登记路径（缺省 = 服务 work_dir；只写登记，不建目录/不建会话）。"""
        with _mapped():
            ws = self._service._workspace_service
            result = ws.create(path or self._service.work_dir)
            info = self._service._workspace_info(
                result.entry.path, entry=result.entry,
                include_session_count=True)
            return WorkspaceCreateInfo(
                path=str(result.path), created=bool(result.created),
                workspace=info)

    def update(self, ref: str, alias: str) -> WorkspaceInfo:
        """设置/清除别名（唯一性校验由 T1 单源；冲突 ⇒ workspace_alias_conflict）。"""
        with _mapped():
            entry = self._service._entry(ref)
            ws = self._service._workspace_service
            updated = ws.update(entry, str(alias or ""))
            if updated is None:
                raise HarnessError(
                    "workspace_not_found", f"工作区未登记：{ref!r}")
            # set_alias 返回同源回读条目；重新取当前真源条目保证完整投影。
            full = ws.get(updated.path) or updated
            return self._service._workspace_info(full.path, entry=full)

    def delete(self, ref: str) -> dict:
        """摘除当前真源登记（不删目录/会话；写当前 work_dir 的读写目标）。"""
        with _mapped():
            entry = self._service._entry(ref)
            ws = self._service._workspace_service
            try:
                result = ws.delete(entry)
            except ValueError as exc:
                raise HarnessError(
                    "workspace_not_removable", str(exc)) from exc
            if result is None:
                raise HarnessError(
                    "workspace_not_found", f"工作区未登记：{ref!r}")
            return dict(result)

    def sessions(self, ref: str, *, view: str = "main",
                 limit: int = SESSION_LIST_DEFAULT_LIMIT,
                 cursor: str | None = None,
                 ) -> PageResult[SessionInfo, SessionPageMeta]:
        """工作区会话页（与 `session.list` 统一 PageResult/分页/诊断单源）。"""
        with _mapped():
            view = _validate_view(view)
            root = self._service._resolve_workspace(
                ref, include_session_count=False).root
            page = self._service._workspace_service.sessions(
                root, view=view, limit=limit, cursor=cursor)
            return _session_page(page)

    def trust(self, ref: str | None = None) -> WorkspaceTrustInfo:
        """路径信任状态（登记 + 精确 work_dir；子目录不继承）。"""
        with _mapped():
            path = (self._service._resolve_workspace(
                ref, include_session_count=False).root
                    if ref else self._service.work_dir)
            status = self._service._workspace_service.trust_status(path)
            return WorkspaceTrustInfo(
                path=str(status.path), trusted=bool(status.trusted),
                exact=bool(status.exact),
                active=self._service._same_path(
                    str(status.path), self._service.work_dir))

    def startup_trust(
            self, path: str | None = None, *,
            interactive: bool,
            allow_flag: bool = False,
            confirm: Any = None,
    ) -> WorkspaceStartupTrust:
        """启动信任决策（canonical `WorkspaceService.startup_trust` 单源）。

        `y` ⇒ `joined`（写目标自身 `config_write_target` 真源）；
        `--allow-workdir` ⇒ `allow-flag`（一次性放行、不写）；`n`/非交互 ⇒
        `refused`。内部 `TrustDecision` 只在本层映射为公共 DTO，CLI 不接触
        orch 私有面。
        """
        with _mapped():
            ws = self._service._workspace_service
            target = ws.path_candidate(path or self._service.work_dir)
            decision = ws.startup_trust(
                target, interactive=interactive,
                allow_flag=allow_flag, confirm=confirm)
            entry = None
            if decision.entry is not None:
                entry = self._service._workspace_info(
                    decision.entry.path, entry=decision.entry,
                    include_session_count=False)
            return WorkspaceStartupTrust(
                allowed=bool(decision.allowed),
                mode=str(decision.mode),
                path=str(target),
                entry=entry,
                fix_hint=str(decision.fix_hint),
                paths=tuple(_config_path_info(cp) for cp in decision.paths),
            )

    def use(self, ref: str, *,
            handle: SessionHandle | None = None) -> WorkspaceBinding:
        """切换工作区（`/workspace use` 同一 reload 单源）。

        - 不给 `handle`：只切换 facade 的默认工作区（下一条 `session.create`
          用它）；仍走 `product/orch/reload.py` 的归一化/信任门禁/幂等/
          结果契约，不重装配任何已打开 runtime。
        - 给 `handle`：对该会话 runtime 执行既有 reload 生命周期（重装配 +
          新会话）；Host registry key/lease 迁到新 session_ref，返回可用于
          后续 turn 的新句柄。旧句柄随 generation 失效。

        未登记目标 ⇒ `workspace_not_trusted`；目录不存在 ⇒
        `workspace_path_missing`；重装配失败原样可见。
        """
        with _mapped():
            root = self._service._resolve_workspace(ref).root
            if handle is None:
                from deeparche.product.api import reload_workspace as _seq

                service = self._service

                def _rebuild(resolved: str) -> dict:
                    service._switch_base(resolved)
                    return {
                        "rebuilt": ["workspace"],
                        "not_rebuilt": [{
                            "item": "session",
                            "reason": ("facade 未绑定运行中会话；"
                                       "新会话由 session.create 创建"),
                        }],
                    }

                result = _seq(target=root, rebuild=_rebuild,
                              current=service.work_dir)
                if not result.get("ok"):
                    _raise_use_failure(result)
                return WorkspaceBinding(
                    workspace=service._workspace_info(
                        str(result.get("work_dir") or root)),
                    noop=bool(result.get("noop")),
                    rebuilt=tuple(result.get("rebuilt") or ()),
                    not_rebuilt=tuple(result.get("not_rebuilt") or ()),
                )

            runtime, _attachment = self._service._require_controller(handle)
            with self._service._lifecycle_mutation(runtime, "workspace.use"):
                old_root = str(runtime.work_dir)
                result = runtime.reload_workspace(root)
                if not isinstance(result, dict) or not result.get("ok"):
                    _raise_use_failure(
                        result if isinstance(result, dict) else {})
                new_ref = runtime.session_ref
                new_sid = str(result.get("session_id") or "")
                if not new_sid or str(new_ref.session_id) != new_sid:
                    raise HarnessError(
                        "workspace_use_failed",
                        "重装配未产生与 runtime 一致的 session id",
                        details={"session_id": new_sid,
                                 "runtime_session_id": str(new_ref.session_id)})
                if result.get("noop"):
                    return WorkspaceBinding(
                        workspace=self._service._workspace_info(
                            str(result.get("work_dir") or old_root)),
                        noop=True, session_handle=handle)
                try:
                    self._service._host.rekey(handle.session_ref, new_ref)
                except ValueError as exc:
                    raise HarnessError(
                        "workspace_use_failed", str(exc),
                        details={"session_id": str(new_ref.session_id)}) from exc
                if self._service._same_path(old_root, self._service.work_dir):
                    self._service._switch_base(
                        str(result.get("work_dir") or root))
                attachment = runtime.attach("controller")
                new_handle = SessionHandle(
                    session_ref=new_ref,
                    attachment=attachment,
                    owner_id=handle.owner_id,
                    lease_id=handle.lease_id,
                    created=False)
                return WorkspaceBinding(
                    workspace=self._service._workspace_info(
                        str(result.get("work_dir") or root)),
                    noop=False,
                    rebuilt=tuple(result.get("rebuilt") or ()),
                    not_rebuilt=tuple(result.get("not_rebuilt") or ()),
                    session_handle=new_handle,
                )
# ============================================================
# Session API
# ============================================================

class _SessionAPI:
    """T2 目录服务 + T3 Host 生命周期的稳定投影。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    # ---- 只读目录 ----

    def list(self, workspace_ref: str, *, view: str = "main",
             limit: int = SESSION_LIST_DEFAULT_LIMIT,
             cursor: str | None = None,
             ) -> PageResult[SessionInfo, SessionPageMeta]:
        """会话列表页（持久化目录；keyset 游标 + 诊断；不打开 runtime）。

        `limit` 必须为 1..500 正整数（默认 50；`limit=0`/负数/超限失败）；
        `cursor` 不透明且绑定工作区/视图，非法或不匹配 fail-visible。
        """
        with _mapped():
            view = _validate_view(view)
            root = self._service._resolve_workspace(
                workspace_ref, include_session_count=False).root
            page = self._service._catalog(root).list(
                view=view, limit=limit, cursor=cursor)
            return _session_page(page)

    def get(self, session_ref: SessionRef) -> SessionDetail:
        """只读会话 metadata + checkpoint（不加载历史、不打开 runtime）。"""
        with _mapped():
            if isinstance(session_ref, SessionReadHandle):
                self._service._reject_read_handle(
                    session_ref, "session.get", kind="unsupported")
            root, sid = self._ref_parts(session_ref)
            view = self._service._catalog(root).get(sid)
            self._raise_view_error(view, sid=sid)
            return SessionDetail(
                session_ref=SessionRef(
                    root, sid, int(session_ref.generation or 0)),
                info=(_session_info(view.meta)
                      if view.meta is not None else None),
                checkpoint=dict(view.checkpoint or {}),
            )

    def read(self, session_ref: SessionRef) -> SessionReadHandle:
        """构造只读会话视图句柄（三档：durable / feed-live / runtime-live）。

        - 共享 `HarnessHost` 已打开该 session 的 runtime ⇒ 复用现有
          `Attachment.role="observer"`（无 writer lease、无 controller、
          不加载工具/模型、不触发 runtime 装配），返回
          `SessionReadHandle(live=True, runtime_attached=True)`（T,T）；
        - Host live feed registry 按 canonical root + session_id 精确命中
          （运行中 AgentLoop child / 仅 feed 来源）⇒ 绑定该 feed 返回
          `SessionReadHandle(live=True, runtime_attached=False)`（T,F），
          不打开 runtime/lease；
        - 未命中 ⇒ 返回 Layer A durable
          `SessionReadHandle(live=False, runtime_attached=False)`（F,F），
          不自动 open/runtime/lease；缺会话/旧格式/损坏 fail-visible。

        权限沿用 PyAPI 进程内可信模型：合法 canonical `SessionRef` 即访问
        凭据；registry 只定位不授权（无枚举/无公开列表/无新增用户 ACL）。
        """
        with _mapped():
            if isinstance(session_ref, SessionReadHandle):
                raise HarnessError(
                    "invalid_argument",
                    "session.read 需要 SessionRef（不能传入 SessionReadHandle）")
            root, sid = self._ref_parts(session_ref)
            ref = SessionRef(
                root, sid, int(session_ref.generation or 0))
            attachment = self._service._host.attach_observer(ref)
            if attachment is not None:
                actual_ref = getattr(attachment, "session_ref", None)
                if not isinstance(actual_ref, SessionRef):
                    actual_ref = ref
                handle = SessionReadHandle(
                    session_ref=actual_ref, mode="read_only",
                    live=True, runtime_attached=True)
                self._service._register_live_read(
                    handle, attachment.attachment_id, actual_ref)
                return handle
            feed = self._service._host._lookup_live_feed(ref)
            if feed is not None:
                return self._service._register_feed_only_read(ref, feed)
            catalog = self._service._catalog(root)
            resolution = catalog.resolve(sid)
            if resolution.error:
                raise _resolution_error(resolution, ref=sid)
            view = catalog.get(sid)
            self._raise_view_error(view, sid=sid)
            return SessionReadHandle(
                session_ref=ref, mode="read_only",
                live=False, runtime_attached=False)

    def show(self, session_ref: SessionRef | SessionReadHandle, *,
             cursor: int | None = None,
             limit: int = 20,
             ) -> PageResult[InteractionUnit, InteractionPageMeta]:
        """会话只读交互页（`limit` = InteractionUnit 数；不打开 runtime）。

        `cursor=None` 读尾页；否则读 cursor（不含）之前的一页。`limit`
        默认 20、范围 1..100；单 unit 多大都完整返回，没有 max_bytes/
        8 MiB 页预算。`has_more` 按 backward 方向表示仍有更旧 unit。
        """
        with _mapped():
            read_handle = isinstance(session_ref, SessionReadHandle)
            if read_handle:
                if session_ref.live and session_ref.runtime_attached:
                    self._service._resolve_live_read(
                        session_ref, "session.show")
                elif session_ref.live:
                    self._service._resolve_feed_read(
                        session_ref, "session.show")
                else:
                    self._service._check_read_only_layer_a(
                        session_ref, "session.show")
                ref = session_ref.session_ref
            else:
                ref = session_ref
            root, sid = self._ref_parts(ref)
            view = self._service._catalog(root).show(
                sid, limit=limit, cursor=cursor)
            self._raise_view_error(view, sid=sid)
            if view.page is None:
                raise HarnessError(
                    "internal_error", "session.show 缺少交互页",
                    details={"session_id": sid})
            return _interaction_page(view.page, direction="backward")

    def state(self, session_ref: SessionRef | SessionReadHandle) -> SessionState:
        """轻量最新状态（durable 索引投影 + 可选已打开 runtime 的 live 投影）。"""
        with _mapped():
            read_handle = isinstance(session_ref, SessionReadHandle)
            live_runtime = None
            if read_handle:
                if session_ref.live and session_ref.runtime_attached:
                    live_runtime, _attachment = (
                        self._service._resolve_live_read(
                            session_ref, "session.state"))
                elif session_ref.live:
                    self._service._resolve_feed_read(
                        session_ref, "session.state")
                else:
                    self._service._check_read_only_layer_a(
                        session_ref, "session.state")
                ref = session_ref.session_ref
            else:
                ref = session_ref
            root, sid = self._ref_parts(ref)
            view = self._service._catalog(root).state(sid)
            self._raise_view_error(view, sid=sid)
            if view.meta is None:
                raise HarnessError(
                    "internal_error", "会话元数据缺失",
                    details={"session_id": sid})
            runtime_state = None
            if live_runtime is not None:
                runtime_state = self._runtime_state_for(live_runtime)
            elif not read_handle:
                runtime_state = self._runtime_state(root, sid)
            return SessionState(
                session_ref=SessionRef(
                    root, sid, int(ref.generation or 0)),
                info=_session_info(view.meta),
                latest_seq=int(view.latest_seq),
                latest_compaction_seq=(
                    int(view.latest_compaction_seq)
                    if view.latest_compaction_seq is not None else None),
                view_epoch=int(view.view_epoch),
                count_state=str(view.count_state),
                count_is_estimate=bool(view.count_is_estimate),
                count_stale=bool(view.count_stale),
                last_event_at=view.last_event_at,
                updated_at=view.updated_at,
                runtime=runtime_state,
            )

    # ---- 结构写操作（T2） ----

    def rename(self, session_ref: SessionRef, name: str) -> SessionInfo:
        """设置会话名（完整 id；未命中/前缀/歧义可见拒绝）。"""
        with _mapped():
            root, sid = self._ref_parts(
                session_ref, method="session.rename")
            catalog = self._service._catalog(root)
            result = catalog.rename(sid, str(name or ""))
            if result.resolution.error:
                raise _resolution_error(result.resolution, ref=sid)
            if not result.renamed:
                raise HarnessError(
                    "session_rename_failed",
                    f"会话改名失败：{sid!r}",
                    details={"session_id": sid})
            meta = find_session_meta(catalog.sessions(), sid)
            if meta is None:
                raise HarnessError(
                    "internal_error", "改名后未找到会话元数据",
                    details={"session_id": sid})
            return _session_info(meta)

    def copy(self, session_ref: SessionRef, target_ref: str, *,
             move: bool = False) -> SessionCopyInfo:
        """复制（缺省）/移动会话到已登记目标工作区（T2 单源）。"""
        with _mapped():
            root, sid = self._ref_parts(
                session_ref, method="session.copy")
            result = self._service._catalog(root).copy(
                sid, target_ref, move=bool(move))
            if result.status == "ok":
                return SessionCopyInfo(
                    session_id=sid,
                    target_workspace=str(result.target_display or ""),
                    target_path=str(result.target_path or ""),
                    moved=bool(result.moved),
                    copied=int(result.copied))
            status = str(result.status)
            if status == "target_unregistered":
                raise HarnessError(
                    "workspace_not_found",
                    f"目标工作区未登记：{target_ref!r}")
            if status == "target_missing":
                raise HarnessError(
                    "workspace_path_missing",
                    f"目标工作区目录不存在：{result.target_path!r}")
            if status == "target_invalid":
                raise HarnessError(
                    "workspace_ambiguous", str(result.detail or ""))
            if status == "ref_error":
                raise _resolution_error(result.resolution, ref=sid)
            if status == "exists":
                raise HarnessError(
                    "session_exists",
                    f"目标工作区已有会话：{sid!r}",
                    details={"session_id": sid,
                             "target": str(result.target_path or "")})
            if status == "no_current":
                raise HarnessError("invalid_argument", "未指定源会话")
            raise HarnessError(
                "session_copy_failed",
                f"会话搬运失败：{status or 'unknown'}",
                details={"session_id": sid,
                         "reason": str(result.reason or "")})

    def move(self, session_ref: SessionRef,
             target_ref: str) -> SessionCopyInfo:
        """显式移动（= copy(move=True)；存储层校验全过后才删源）。"""
        return self.copy(session_ref, target_ref, move=True)

    def delete(self, session_ref: SessionRef) -> SessionDeleteInfo:
        """删除会话及全部产物（不删工作区；运行中会话先 close）。"""
        with _mapped():
            root, sid = self._ref_parts(
                session_ref, method="session.delete")
            catalog = self._service._catalog(root)
            resolution = catalog.resolve(sid)
            if resolution.error:
                raise _resolution_error(resolution, ref=sid)
            open_rows = [
                row for row in self._service._host.list_sessions()
                if row.get("session_id") == sid
                and self._service._same_path(
                    str(row.get("work_dir") or ""), root)]
            if open_rows:
                for row in open_rows:
                    try:
                        runtime = self._service._host.get(SessionRef(
                            str(row.get("work_dir") or root), sid,
                            int(row.get("generation") or 0)))
                    except (SessionNotOpen, StaleGeneration):
                        continue
                    self._service._lifecycle_guard(runtime, "session.delete")
                raise HarnessError(
                    "session_busy",
                    f"会话仍在运行，先 session.close：{sid!r}",
                    details={"session_id": sid})
            deleted = catalog.delete(sid)
            if not deleted:
                raise HarnessError(
                    "session_delete_failed",
                    f"会话删除失败：{sid!r}",
                    details={"session_id": sid})
            return SessionDeleteInfo(session_id=sid, deleted=True)

    # ---- 生命周期（T3 Host + 既有 ProductRuntime） ----

    def open(self, session_ref: SessionRef, *,
             owner_id: str = "") -> SessionHandle:
        """打开既有会话（不应用产品恢复语义；runtime 配置由调用方控制）。"""
        with _mapped():
            if isinstance(session_ref, SessionReadHandle):
                self._service._reject_read_handle(
                    session_ref, "session.open", kind="mutation")
            return self._service._open_ref(
                session_ref, restore=False, owner_id=owner_id)

    def resume(self, session_ref: SessionRef, *,
               owner_id: str = "") -> SessionHandle:
        """续接既有会话并应用产品恢复语义（与 `/sessions resume` 同源）。"""
        with _mapped():
            if isinstance(session_ref, SessionReadHandle):
                self._service._reject_read_handle(
                    session_ref, "session.resume", kind="mutation")
            return self._service._open_ref(
                session_ref, restore=True, owner_id=owner_id)

    def restore_info(
            self, handle: SessionHandle | SessionReadHandle
    ) -> SessionRestoreInfo:
        """最近一次 open/resume 的配置恢复结果（只读；不改变会话状态）。

        `resume` 返回该会话恢复时记录的 saved/active 对比；
        `open`/新会话/无快照会话 → `source="none"`、`restored=False`。
        `restore_requested`/`restore_applied`/`restore_skipped_reason`
        区分 open（`open_no_restore`）、resume 无快照（`no_checkpoint`）、
        resume 应用（空）与 fallback（`fallback`）；同时给出当前实际
        active 值（saved 值从 checkpoint 只读投影）。
        """
        with _mapped():
            runtime, _attachment = self._service._resolve_handle(
                handle, method="session.restore_info")
            return self._service._restore_info(
                runtime, str(handle.session_ref.session_id or ""))

    def close(self, handle: SessionHandle | SessionReadHandle) -> None:
        """关闭会话 runtime（幂等；释放 writer/attachment；数据继续持久化）。

        live `SessionReadHandle` 的 close 只释放自身能力：`(T,F)` 关闭其
        feed 订阅并移除句柄注册（不关 feed/不碰 writer/runtime）；`(T,T)`
        detach 自身 observer attachment 并关订阅（不释放 writer lease/不关闭
        writer runtime）；durable read handle 仍按 mutation 统一 `read_only` 拒绝。
        """
        with _mapped():
            if isinstance(handle, SessionReadHandle):
                if self._service._read_handle_claims_live(handle):
                    self._service._close_live_read(
                        handle, method="session.close")
                    return None
                self._service._reject_read_handle(
                    handle, "session.close", kind="mutation")
            if not isinstance(handle, SessionHandle):
                raise HarnessError(
                    "invalid_argument",
                    f"需要 SessionHandle，收到 {type(handle).__name__}")
            try:
                runtime = self._service._host.get(handle.session_ref)
            except (SessionNotOpen, StaleGeneration):
                runtime = None
            if runtime is not None:
                with self._service._lifecycle_mutation(
                        runtime, "session.close"):
                    self._service._host.release_writer(
                        handle.session_ref, handle.owner_id)
                    self._service._host.close(handle.session_ref)
            else:
                self._service._host.release_writer(
                    handle.session_ref, handle.owner_id)
                self._service._host.close(handle.session_ref)

    # ---- 保存 / 时间线分支（现有 ProductRuntime 单源） ----

    def save(self, handle: SessionHandle) -> None:
        """按既有统一落盘入口保存当前会话（不复制持久化逻辑）。"""
        with _mapped():
            runtime, _attachment = self._service._require_controller(
                handle, method="session.save")
            catalog = self._service._catalog(runtime.work_dir)
            catalog.save(runtime.command_context())

    def revert_plan(self, handle: SessionHandle, *,
                    event_id: str | None = None,
                    turn: int | None = None,
                    checkpoint: str | None = None,
                    scope: str) -> dict:
        """生成只读回退计划（事件/轮次/检查点三选一；scope 必填）。"""
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            with self._service._lifecycle_mutation(
                    runtime, "session.revert_plan"):
                plan = runtime.revert_plan(
                    attachment.attachment_id, event_id=event_id, turn=turn,
                    checkpoint=checkpoint, scope=str(scope))
                return dict(plan.to_dict())

    def revert_commit(self, handle: SessionHandle, plan_id: str) -> dict:
        """提交由同会话 revert_plan 生成的计划（view/head 变化可见拒绝）。"""
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            with self._service._lifecycle_mutation(
                    runtime, "session.revert_commit"):
                return dict(runtime.revert_commit(
                    attachment.attachment_id, str(plan_id)).to_dict())

    def revert_undo(self, handle: SessionHandle,
                    steps: int | str = 1) -> dict:
        """撤销已有回退（空栈 no-op；performed=False）。"""
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            with self._service._lifecycle_mutation(
                    runtime, "session.revert_undo"):
                return dict(runtime.revert_undo(
                    attachment.attachment_id, steps).to_dict())

    def branch_info(self, handle: SessionHandle | SessionReadHandle) -> dict:
        """当前会话分支/成本/回退栈只读信息。"""
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, method="session.branch_info")
            return dict(runtime.branch_info(
                attachment.attachment_id).to_dict())

    def create(self, workspace_ref: str | None = None, *,
               owner_id: str = "") -> SessionHandle:
        """新建 pending 会话（内部生成 ID；首次 turn 才物化）。

        - `workspace_ref` 缺省 = facade 当前工作区；已登记引用或现存路径均可；
        - 不接受客户端自定义 session_id（本方法没有该参数）；
        - 返回 controller 句柄，可直接用于 `turn.*`；pending 期间
          `session.list/get` 看不到（未落盘），`session.close` 也不落盘。
        """
        with _mapped():
            root = (self._service._resolve_workspace(workspace_ref).root
                    if _text(workspace_ref, "workspace_ref")
                    else self._service.work_dir)
            return self._service._open_pending(root, owner_id)

    def fork(self, handle: SessionHandle, *,
             event_id: str | None = None) -> SessionHandle:
        """从当前时间线分叉（复用既有 `fork_session`；不复制 branch 逻辑）。

        `event_id` 只接受可见 user turn start；缺省从会话头分叉。
        成功后同一个 runtime 切到新 session id/generation：Host registry
        key 与 writer lease 迁到新 ref；旧句柄失效（generation 保护）。
        """
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            event = _text(event_id, "event_id") or None
            with self._service._lifecycle_mutation(runtime, "session.fork"):
                result = runtime.fork_session(
                    attachment.attachment_id, event_id=event)
                new_ref = getattr(runtime, "session_ref", None)
                new_sid = str(getattr(result, "new_session_id", "") or "")
                if (new_ref is None or not new_sid
                        or str(new_ref.session_id) != new_sid):
                    raise HarnessError(
                        "fork_failed", "fork 未产生一致的 session id",
                        details={"session_id": new_sid})
                try:
                    self._service._host.rekey(handle.session_ref, new_ref)
                except ValueError as exc:
                    raise HarnessError(
                        "fork_failed", str(exc),
                        details={"session_id": new_sid}) from exc
                attachment_id = str(
                    getattr(result, "new_attachment_id", "") or "")
                forked = (runtime.get_attachment(attachment_id)
                          if attachment_id else None)
                if forked is None:
                    forked = runtime.attach("controller")
                return SessionHandle(
                    session_ref=new_ref,
                    attachment=forked,
                    owner_id=handle.owner_id,
                    lease_id=handle.lease_id,
                    created=False,
                )

    # ---- 内部 ----

    def _ref_parts(self, ref: SessionRef, *, method: str = "session",
                   on_read_handle: str = "mutation") -> tuple[str, str]:
        if isinstance(ref, SessionReadHandle):
            self._service._reject_read_handle(
                ref, method, kind=on_read_handle)
        if not isinstance(ref, SessionRef):
            raise HarnessError(
                "invalid_argument",
                f"需要 SessionRef，收到 {type(ref).__name__}")
        root = self._service._canonical_work_dir(ref.work_dir, required=True)
        sid = _text(ref.session_id, "session_id", required=True)
        return root, sid

    def _raise_view_error(self, view: Any, *, sid: str) -> None:
        error = str(getattr(view, "error", "") or "")
        if not error:
            return
        if error == "not_found":
            raise HarnessError(
                "session_not_found", f"会话不存在：{sid!r}",
                details={"session_id": sid})
        if error == "migration_required":
            detail = str(getattr(view, "detail", "") or "")
            raise HarnessError(
                "migration_required",
                detail or f"旧格式会话需要迁移：{sid!r}",
                details={"session_id": sid, "hint": detail})
        if error == "corrupt_session":
            raise HarnessError(
                "session_corrupt", f"会话数据损坏：{sid!r}",
                details={"session_id": sid,
                         "detail": str(getattr(view, "detail", "") or "")})
        if error == "unavailable":
            raise HarnessError(
                "session_load_unavailable",
                f"会话存储不可用：{sid!r}",
                details={"session_id": sid})
        raise _resolution_error(view.resolution, ref=sid)

    def _runtime_state_for(self, runtime: Any) -> SessionRuntimeState:
        driver = self._service._driver_status(runtime)
        q = getattr(runtime, "input_queue", None)
        in_flight = (getattr(q, "in_flight_item", None)
                     if q is not None else None)
        queue_depth = None
        if q is not None:
            depth = getattr(q, "depth", None)
            if isinstance(depth, int) and not isinstance(depth, bool):
                queue_depth = int(depth)
        pending_approvals = None
        counter = getattr(runtime, "_pending_approval_count", None)
        if callable(counter):
            try:
                pending_approvals = int(counter())
            except Exception:  # noqa: BLE001 —— 只读投影不可得则 None
                pending_approvals = None
        return SessionRuntimeState(
            available=True,
            driver=driver,
            in_flight=in_flight,
            queue_depth=queue_depth,
            pending_approvals=pending_approvals,
        )

    def _runtime_state(self, root: str, sid: str) -> SessionRuntimeState | None:
        try:
            runtime = self._service._host.get(SessionRef(root, sid, 0))
        except SessionNotOpen:
            return None
        return self._runtime_state_for(runtime)


# ============================================================
# Turn / Queue
# ============================================================

class _DriveCallbacks:
    """queue.create 条目的回调转发槽（只路由，不产生第二条事件时间线）。

    user_text 由既有 `_queue_user_text` 在消费时读 payload 的
    `on_event/on_approval/emit/notice`；`turn.drive` 在驱动前把调用方
    回调装到这里，payload 中的代理再把值转给当前 driver。command 只
    需要 `emit`（既有命令 handler 的输出通道）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.on_event: Callable[[Any], None] | None = None
        self.on_approval: Callable[[ApprovalInfo], str] | None = None
        self.emit: Callable[[str, str], None] | None = None
        self.notice: Callable[[str, str], None] | None = None

    def attach(
            self, *,
            on_event: Callable[[Any], None] | None = None,
            on_approval: Callable[[ApprovalInfo], str] | None = None,
            emit: Callable[[str, str], None] | None = None,
            notice: Callable[[str, str], None] | None = None) -> None:
        with self._lock:
            self.on_event = on_event
            self.on_approval = on_approval
            self.emit = emit
            self.notice = notice

    def event(self, event: Any) -> None:
        with self._lock:
            callback = self.on_event
        if callback is not None:
            callback(event)

    def approval(self, info: ApprovalInfo) -> str:
        with self._lock:
            callback = self.on_approval
        if callback is None:
            return "deny"       # 无 driver 决策方 = 既有安全拒绝语义
        return callback(info)

    def emit_line(self, text: str, level: str = "info") -> None:
        with self._lock:
            callback = self.emit
        if callback is not None:
            callback(text, level)

    def notice_line(self, text: str, level: str = "info") -> None:
        with self._lock:
            callback = self.notice
            if callback is None:
                callback = self.emit
        if callback is not None:
            callback(text, level)


class _TurnStream:
    """回合事件迭代器（事件转发邮箱不是第二业务 queue）。

    迭代产出既有 `DisplayEvent`；`close()`（含未开始迭代时的显式关闭）
    立即请求取消并返回（不 join worker）；本 token 的 driver lease 保留到
    worker 真正 settle（worker finally 幂等释放），期间状态可见 retiring。
    回合内部异常在正常迭代到结束时以 `HarnessError` 抛出；`close()` 本身
    不抛异常（对齐 generator 语义）。
    """

    def __init__(self, service: "HarnessService", runtime: Any,
                 accepted: TurnAccepted, events: Any,
                 box: dict[str, Any], worker: threading.Thread,
                 lease_token: str,
                 on_event: Callable[[Any], None] | None) -> None:
        self._service = service
        self._runtime = runtime
        self._accepted = accepted
        self._events = events
        self._box = box
        self._worker = worker
        self._lease_token = lease_token
        self._on_event = on_event
        self._closed = False
        self._cancel_requested = False
        self._early_cancelled = False

    @property
    def accepted(self) -> TurnAccepted:
        """入队结果（在返回流对象前已可见；不产任何事件）。"""
        return self._accepted

    @property
    def result(self) -> Any:
        """回合完成后的 TurnResult（未完成/提前关闭 ⇒ None，不猜）。"""
        return self._box.get("result")

    @property
    def cancelled(self) -> bool:
        """本驱动已请求取消/因取消提前结束（未完成不得伪报完成）。"""
        return bool(self._cancel_requested or self._early_cancelled)

    @property
    def retiring(self) -> bool:
        """本 token 仍在 retiring（取消已请求、worker 未 settle）。"""
        return (self._service._driver_state(
                    self._runtime, self._lease_token) == "retiring")

    def __iter__(self) -> "_TurnStream":
        return self

    def __next__(self) -> Any:
        if self._closed:
            raise StopIteration
        try:
            while True:
                item = self._events.get()
                if item is None:
                    self._closed = True
                    self._early_cancelled = True
                    self._cancel_requested = True
                    raise StopIteration
                if item is _DONE:
                    self._closed = True
                    if "error" in self._box:
                        _raise_mapped(self._box["error"])
                    raise StopIteration
                if self._on_event is not None:
                    self._on_event(item)
                return item
        except StopIteration:
            raise
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 只取消自己持有的 driver 回合；lease 已释放（回合完成）时不碰新 driver。
        if ("result" not in self._box and "error" not in self._box
                and self._service._owns_driver(
                    self._runtime, self._lease_token)):
            self._cancel_requested = True
            self._service._request_driver_cancel(
                self._runtime, self._lease_token)
        # 不 join / 不提前释放：worker finally 在真正 settle 后幂等释放本 token。

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:                             # noqa: BLE001
            pass


class _TurnDrive:
    """`turn.drive` 驱动句柄（复用既有 handler/事件流，不建第二 turn/queue）。

    - user_text：`events` 逐条产出既有 `DisplayEvent`；`result` 在事件流
      结束后为 `TurnResultInfo`；`close()` 取消**本 driver 自己的**回合并
      释放 lease。
    - command：同步执行既有命令 handler（无事件）；`result` 为
      `QueueItemResult`，lease 在返回前已释放（没有可取消的回合）。
    - 命令改变了会话（`/new`、`/sessions resume|fork`、`/cd`、
      `/workspace use`）时 `new_handle` 给出可续接句柄（旧句柄失效）。
    """

    def __init__(self, service: "HarnessService", runtime: Any,
                 lease_token: str, accepted: QueueAccepted, *,
                 events: Any = None,
                 box: dict[str, Any] | None = None,
                 worker: threading.Thread | None = None,
                 on_event: Callable[[Any], None] | None = None,
                 command_result: QueueItemResult | None = None,
                 new_handle: SessionHandle | None = None,
                 closed: bool = False) -> None:
        self._service = service
        self._runtime = runtime
        self._lease_token = lease_token
        self._accepted = accepted
        self._events = events
        self._box = box if box is not None else {}
        self._worker = worker
        self._on_event = on_event
        self._command_result = command_result
        self._new_handle = new_handle
        self._closed = closed
        self._cancel_requested = False
        self._early_cancelled = False

    @property
    def accepted(self) -> QueueAccepted:
        """驱动受理结果（FIFO 队首校验通过后立即可见）。"""
        return self._accepted

    @property
    def handle(self) -> SessionHandle | None:
        """命令改变会话时的可续接句柄（未改变 = None，旧句柄继续有效）。"""
        return self._new_handle

    @property
    def events(self) -> Iterator[Any]:
        """user_text 的 DisplayEvent 迭代器；command 为空迭代器。"""
        if self._closed or self._events is None:
            return iter(())
        return self

    @property
    def result(self) -> TurnResultInfo | QueueItemResult | None:
        """完成后的结果投影；user_text 未完成时为 None。"""
        if self._command_result is not None:
            return self._command_result
        raw = self._box.get("result")
        if raw is None:
            return None
        return _turn_result_info(raw)

    @property
    def cancelled(self) -> bool:
        """本驱动已请求取消/因取消提前结束（未完成不得伪报完成）。"""
        return bool(self._cancel_requested or self._early_cancelled)

    @property
    def retiring(self) -> bool:
        """本 token 仍在 retiring（取消已请求、worker 未 settle）。"""
        return (self._service._driver_state(
                    self._runtime, self._lease_token) == "retiring")

    def __iter__(self) -> "_TurnDrive":
        return self

    def __next__(self) -> Any:
        if self._closed or self._events is None:
            raise StopIteration
        try:
            while True:
                item = self._events.get()
                if item is None:
                    self._closed = True
                    self._early_cancelled = True
                    self._cancel_requested = True
                    raise StopIteration
                if item is _DONE:
                    self._closed = True
                    if "error" in self._box:
                        _raise_mapped(self._box["error"])
                    raise StopIteration
                if self._on_event is not None:
                    self._on_event(item)
                return item
        except StopIteration:
            raise
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if ("result" not in self._box and "error" not in self._box
                and self._service._owns_driver(
                    self._runtime, self._lease_token)):
            self._cancel_requested = True
            self._service._request_driver_cancel(
                self._runtime, self._lease_token)
        # 不 join / 不提前释放：worker finally 在真正 settle 后幂等释放本 token。

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:                             # noqa: BLE001
            pass


class _TurnAPI:
    """现有 InputQueue 的单源投影（submit 入队；run 同步驱动）。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def _prepare_attachments(self, runtime: Any, content: str,
                             attachments: Any, *,
                             extra_media_parts: list | None = None,
                             attachment_media: str | None = None
                             ) -> tuple[Any, TurnInput] | None:
        """结构化附件 → TurnInput（绑定一次；无附件返回 None）。

        `attachment_media`：回合级覆盖（None = 渠道声明/服务默认）；`auto`
        在 turn 组装时按当前模型 capabilities 生成 media_parts（路径块保留）。
        """
        ids = _attachment_ids(attachments)
        if not ids:
            return None
        session_id = str(getattr(
            getattr(runtime, "session_ref", None), "session_id", "") or "")
        if not session_id:
            raise HarnessError(
                "internal_error", "runtime 缺少 session_ref.session_id")
        loop = getattr(getattr(runtime, "components", None), "loop", None)
        capabilities = getattr(loop, "capabilities", None) or {}
        mode = (self._service.attachment_media if attachment_media is None
                else _attachment_media_mode(attachment_media))
        service = self._service._input_attachments(runtime)
        turn_input = service.start_turn(
            session_id, content, ids,
            extra_media_parts=extra_media_parts,
            capabilities=capabilities,
            attachment_media=mode)
        return service, turn_input

    @staticmethod
    def _user_payload(content: str,
                      prepared: tuple[Any, TurnInput] | None) -> dict:
        """用户输入 payload：模型文本是渲染结果，显示文本保持用户原文。"""
        payload: dict[str, Any] = {"task": content}
        if prepared is None:
            return payload
        _service, turn_input = prepared
        payload["task"] = turn_input.model_text
        if turn_input.model_text != content:
            payload["text"] = content
        if turn_input.media_parts:
            payload["media_parts"] = list(turn_input.media_parts)
        if turn_input.attachments:
            payload["attachments"] = [
                _attachment_row(ref) for ref in turn_input.attachments]
        return payload

    @staticmethod
    def _rollback(runtime: Any,
                  prepared: tuple[Any, TurnInput] | None) -> None:
        if prepared is None:
            return
        service, turn_input = prepared
        session_id = str(getattr(
            getattr(runtime, "session_ref", None), "session_id", "") or "")
        if not session_id or not turn_input.attachments:
            return
        try:
            service.rollback_turn(
                session_id,
                [ref.attachment_id for ref in turn_input.attachments])
        except Exception as exc:                         # noqa: BLE001
            warnings.warn(
                f"[harness] 附件绑定回滚失败：{exc}", RuntimeWarning)

    def _enqueue_user_text(
            self, runtime: Any, attachment_id: str, content: str, *,
            attachments: Any = None,
            attachment_media: str | None = None,
            media_parts: list | None = None,
            callbacks: "_DriveCallbacks | None" = None,
            base_payload: Mapping | None = None,
            on_event: Callable[[Any], None] | None = None,
            on_approval: Callable[[ApprovalInfo], str] | None = None,
            emit: Callable[[str, str], None] | None = None,
            notice: Callable[[str, str], None] | None = None,
            user_ts: str | None = None,
            set_ts: bool = False,
            stream_owned: bool = False,
            cancel_flag: Any = None,
            source: str = "api") -> Any:
        """用户文本入队**单源**（附件→payload→槽→enqueue→rollback）。

        `turn.submit` / `turn.run` / `turn.stream` / `queue.create(user_text)`
        共用本原语：
        - `callbacks`（可 drive 槽）：仅 `queue.create` 注册；
        - 否则用直接回调；`stream_owned=True` 标记条目由 stream 直接消费，
          不允许后续 `turn.drive` 二次接管（避免静默空事件流）。
        """
        prepared = self._prepare_attachments(
            runtime, content, attachments,
            extra_media_parts=media_parts,
            attachment_media=attachment_media)
        payload: dict[str, Any] = dict(base_payload or {})
        payload.update(self._user_payload(content, prepared))
        if prepared is None:
            payload["media_parts"] = media_parts
        if callbacks is not None:
            payload["on_event"] = callbacks.event
            payload["on_approval"] = callbacks.approval
            payload["emit"] = callbacks.emit_line
            payload["notice"] = callbacks.notice_line
        else:
            payload["on_event"] = on_event
            payload["on_approval"] = on_approval
            payload["emit"] = emit
            payload["notice"] = notice
        if stream_owned:
            payload["_stream_owned"] = True
        if cancel_flag is not None:
            payload["_turn_cancel_flag"] = cancel_flag
        if set_ts and user_ts:
            payload["ts"] = user_ts
        try:
            result = runtime.submit(
                attachment_id, KIND_USER_TEXT, payload, source=source)
        except BaseException:
            self._rollback(runtime, prepared)
            raise
        if not result.accepted:
            self._rollback(runtime, prepared)
        return result

    def submit(self, handle: SessionHandle, text: str, *,
               attachments: list[str] | tuple[str, ...] | None = None,
               attachment_media: str | None = None,
               media_parts: list | None = None,
               on_approval: Callable[[ApprovalInfo], str] | None = None,
               source: str = "api",
               idempotency_key: str | None = None) -> TurnAccepted:
        """把用户文本放入当前会话 InputQueue（只入队，不驱动回合）。"""
        with _mapped():
            if _text(idempotency_key, "idempotency_key"):
                self._service._unsupported("turn.idempotency")
            content = _text(text, "text", required=True)
            runtime, attachment = self._service._require_controller(handle)
            result = self._enqueue_user_text(
                runtime, attachment.attachment_id, content,
                attachments=attachments,
                attachment_media=attachment_media,
                media_parts=media_parts,
                on_approval=on_approval,
                source=_text(source, "source", required=True))
            return TurnAccepted(
                accepted=bool(result.accepted),
                item_id=result.item_id,
                queued=bool(result.queued),
                ts=str(result.ts or ""),
                error=str(result.error or ""))

    def stream(self, handle: SessionHandle, text: str, *,
               attachments: list[str] | tuple[str, ...] | None = None,
               attachment_media: str | None = None,
               media_parts: list | None = None,
               on_event: Callable[[Any], None] | None = None,
               on_approval: Callable[[ApprovalInfo], str] | None = None,
               user_ts: str | None = None,
               emit: Callable[[str, str], None] | None = None,
               notice: Callable[[str, str], None] | None = None,
               source: str = "api") -> Iterator[Any]:
        """流式驱动一个完整回合（DisplayEvent 增量；不建第二 loop/queue）。

        与 `ProductRuntime.run/stream` 同源：用户文本经现有 InputQueue 入队，
        单消费者 `process_until` 驱动既有 `run_turn`；事件通过既有
        `on_event` 回调转发后逐条产出。保留：

        - token/display 增量（`TYPE_TEXT` / `TYPE_REASONING` / 工具/压缩等）；
        - 回合内审批（`on_approval(ApprovalInfo)`——与
          `ProductRuntime._make_decider` 同一适配；None = 既有默认策略）；
        - 媒体输入（`media_parts`）与用户消息 ts（`user_ts`，队列打点）；
        - `attachments`（有序 attachment_id）：所有附件默认只生成结构化
          文本路径块；`attachment_media="auto"` 时按当前模型能力在 turn
          组装期生成 media_parts（路径块保留；不支持的 modality 回退路径）；
        - `notice`（即时展示回调）：节奏提示（`⏱ …`）等**必须立刻可见**的
          行——运行时在 interval 睡眠**之前**经该回调下发（`emit` 保留为
          回合边界行，调用方很可能延迟到回合收尾才展示）。

        迭代器提前关闭（break/异常/GC）立即请求取消并返回（不 join worker）；
        driver lease 保留到 worker 真正 settle 后由 worker finally 幂等释放，
        期间 `turn.status().driver.state == "retiring"`；回合内部异常以
        `HarnessError` 可见抛出（DisplayEvent 错误事件之外）。
        """
        with _mapped():
            content = _text(text, "text", required=True)
            runtime, attachment = self._service._require_controller(handle)
            lease_token = self._service._acquire_driver(runtime, "stream")
            events = TurnEventMailbox()
            box: dict[str, Any] = {}
            try:
                cancel_event = self._service._driver_cancel_event(
                    runtime, lease_token)
                accepted = self._enqueue_user_text(
                    runtime, attachment.attachment_id, content,
                    attachments=attachments,
                    attachment_media=attachment_media,
                    media_parts=media_parts,
                    on_event=events.put,
                    on_approval=on_approval,
                    emit=emit,
                    notice=notice,
                    user_ts=user_ts,
                    set_ts=True,
                    stream_owned=True,
                    cancel_flag=cancel_event,
                    source=_text(source, "source", required=True))
                if not accepted.accepted:
                    raise HarnessError(
                        "queue_rejected",
                        str(accepted.error or "输入未被受理"),
                        details={"error": str(accepted.error or "")})
                input_queue = getattr(runtime, "input_queue", None)
                if input_queue is None:
                    raise HarnessError(
                        "internal_error",
                        "runtime 缺少 input_queue（既有契约）")

                def _produce() -> None:
                    try:
                        box["result"] = input_queue.process_until(
                            accepted.item_id,
                            drain=bool(getattr(runtime, "auto_continue", False)))
                    except BaseException as exc:          # noqa: BLE001 —— 转发
                        box["error"] = exc
                    finally:
                        # worker 真正 settle：一次幂等释放本 token driver lease，
                        # 再通知流结束（_DONE 时 driver 已可见为空）。
                        self._service._release_driver(runtime, lease_token)
                        events.put(_DONE)

                worker = threading.Thread(target=_produce, daemon=True)
                self._service._bind_driver_waiter(
                    runtime, lease_token, events.cancel)
                worker.start()
            except BaseException:
                self._service._release_driver(runtime, lease_token)
                raise
            self._service._set_driver_item(
                runtime, lease_token, str(accepted.item_id or ""))
            turn_accepted = TurnAccepted(
                accepted=bool(accepted.accepted),
                item_id=accepted.item_id,
                queued=bool(accepted.queued),
                ts=str(accepted.ts or ""),
                error=str(accepted.error or ""))
        return _TurnStream(
            self._service, runtime, turn_accepted, events, box, worker,
            lease_token, on_event)

    def run(self, handle: SessionHandle, text: str, *,
            attachments: list[str] | tuple[str, ...] | None = None,
            attachment_media: str | None = None,
            media_parts: list | None = None,
            on_event: Callable[[Any], None] | None = None,
            on_approval: Callable[[ApprovalInfo], str] | None = None,
            source: str = "api",
            timeout: float | None = None) -> TurnResultInfo:
        """同步驱动一个完整回合（= 既有入队 + 单消费者消费；不建第二 loop）。

        `on_event` 原样透传 `ProductRuntime.run(on_event=...)`（既有
        DisplayEvent 回调单源）；timeout/error/cancelled 语义不变。
        """
        with _mapped():
            content = _text(text, "text", required=True)
            runtime, attachment = self._service._require_controller(handle)
            lease_token = self._service._acquire_driver(runtime, "run")
            try:
                cancel_event = self._service._driver_cancel_event(
                    runtime, lease_token)
                accepted = self._enqueue_user_text(
                    runtime, attachment.attachment_id, content,
                    attachments=attachments,
                    attachment_media=attachment_media,
                    media_parts=media_parts,
                    on_event=on_event,
                    on_approval=on_approval,
                    cancel_flag=cancel_event,
                    source=_text(source, "source", required=True))
                if not accepted.accepted:
                    raise HarnessError(
                        "queue_rejected",
                        str(accepted.error or "输入未被受理"),
                        details={"error": str(accepted.error or "")})
                queue_obj = getattr(runtime, "input_queue", None)
                if queue_obj is None:
                    raise HarnessError(
                        "internal_error",
                        "runtime 缺少 input_queue（既有契约）")
                result = queue_obj.process_until(
                    accepted.item_id, timeout=timeout,
                    drain=bool(getattr(runtime, "auto_continue", False)))
                if result is None:
                    raise HarnessError(
                        "turn_timeout", "回合未在指定时间内完成",
                        details={"item_id": str(accepted.item_id or "")})
            finally:
                self._service._release_driver(runtime, lease_token)
            return _turn_result_info(result)

    def drive(self, handle: SessionHandle, item_id: str, *,
              on_event: Callable[[Any], None] | None = None,
              on_approval: Callable[[ApprovalInfo], str] | None = None,
              emit: Callable[[str, str], None] | None = None,
              notice: Callable[[str, str], None] | None = None,
              confirm: Callable[..., bool] | None = None,
              select: Callable[..., Any] | None = None,
              render_history: Callable[..., Any] | None = None
              ) -> _TurnDrive:
        """驱动**已入队**的业务条目（只允许 FIFO 队首；不 enqueue）。

        - 驱动前经 `InputQueue.claim_head` **原子认领**（队首校验与置
          in_flight 同一锁）——并发 remove/clear 不得让 drive 消费非目标
          条目；非队首/在途/不存在 → `queue_not_ready`（不跳队）；
        - user_text：复用既有事件流（DisplayEvent）与审批适配；
        - command：复用既有命令 handler（返回 `QueueItemResult`），
          `confirm/select/render_history` 与 `command.execute` 同源注入；
        - 同会话第二个 driver（stream/drive/run）→ `turn_busy`；
        - `accepted.ts` 取目标条目真实受理 ts（不是入队后补的空字符串）；
        - 无驱动槽（submit 条目）⇒ 可见 warning 后由 drive 直接接管事件，
          绝不空流静默；`turn.stream` 条目（一次性直接回调）拒绝二次 drive；
        - `close()` 只取消本 driver 自己的回合。
        """
        with _mapped():
            runtime, _attachment = self._service._require_controller(handle)
            needle = _text(item_id, "item_id", required=True)
            lease_token = self._service._acquire_driver(
                runtime, "drive", needle)
            try:
                queue_obj = getattr(runtime, "input_queue", None)
                if queue_obj is None:
                    raise HarnessError(
                        "internal_error",
                        "runtime 缺少 input_queue（既有契约）")
                claim = queue_obj.claim_head(needle)
                if not claim.accepted:
                    raise HarnessError(
                        "queue_not_ready", claim.error or "条目不可驱动",
                        details={"item_id": needle,
                                 "reason": claim.reason,
                                 "in_flight": claim.reason == "in_flight"})
                if claim.kind not in BUSINESS_KINDS:
                    queue_obj.abandon_claim(claim)
                    raise HarnessError(
                        "queue_not_ready",
                        f"条目类型 {claim.kind!r} 不能驱动",
                        details={"item_id": needle, "kind": claim.kind})
                payload = getattr(getattr(claim, "_item", None),
                                  "payload", {}) or {}
                slot = self._service._pop_drive_slot(runtime, needle)
                slot_missing = slot is None
                accepted = QueueAccepted(
                    accepted=True, item_id=claim.item_id, queued=True,
                    ts=claim.ts, error="", kind=claim.kind)
                if claim.kind == KIND_COMMAND:
                    if slot is not None:
                        slot.attach(emit=emit)
                    # 命令上下文回调与 command.execute **同源注入**。
                    ctx_kwargs = dict(payload.get("ctx_kwargs") or {})
                    if emit is not None:
                        ctx_kwargs["emit"] = emit
                    if confirm is not None:
                        ctx_kwargs["confirm"] = confirm
                    if select is not None:
                        ctx_kwargs["select"] = select
                    if render_history is not None:
                        ctx_kwargs["render_history"] = render_history
                    payload["ctx_kwargs"] = ctx_kwargs
                    try:
                        result, new_handle = self._drive_command(
                            runtime, queue_obj, claim, handle)
                    except BaseException:
                        queue_obj.abandon_claim(claim)
                        raise
                    # 命令同步完成：lease 在返回前释放（没有可取消回合）。
                    self._service._release_driver(runtime, lease_token)
                    return _TurnDrive(
                        self._service, runtime, lease_token, accepted,
                        command_result=result, new_handle=new_handle,
                        closed=True)
                if slot_missing:
                    if payload.get("_stream_owned"):
                        queue_obj.abandon_claim(claim)
                        raise HarnessError(
                            "queue_not_ready",
                            "该条目由 turn.stream 直接消费——不允许二次 drive",
                            details={"item_id": needle,
                                     "reason": "stream_owned"})
                    message = ("[harness] 队列条目没有驱动回调槽——drive 直接"
                               "接管事件（不空流静默）")
                    warnings.warn(message, RuntimeWarning, stacklevel=2)
                    if emit is not None:
                        try:
                            emit(f"⚠ {message}", "warn")
                        except Exception:                 # noqa: BLE001
                            pass
                    slot = _DriveCallbacks()
                events = TurnEventMailbox()
                cancel_event = self._service._driver_cancel_event(
                    runtime, lease_token)
                if cancel_event is not None:
                    payload["_turn_cancel_flag"] = cancel_event
                slot.attach(
                    on_event=events.put, on_approval=on_approval,
                    emit=emit, notice=notice)
                if slot_missing:
                    # submit 条目没有槽代理：直接注入 driver 回调（事件完整）。
                    payload["on_event"] = events.put
                    if on_approval is not None:
                        payload["on_approval"] = on_approval
                    if emit is not None:
                        payload["emit"] = emit
                    if notice is not None:
                        payload["notice"] = notice
                box: dict[str, Any] = {}

                def _produce() -> None:
                    try:
                        box["result"] = queue_obj.process_claimed(
                            claim,
                            drain=bool(getattr(runtime, "auto_continue", False)))
                    except BaseException as exc:          # noqa: BLE001 —— 转发
                        box["error"] = exc
                    finally:
                        # worker 真正 settle：一次幂等释放本 token driver lease。
                        self._service._release_driver(runtime, lease_token)
                        events.put(_DONE)

                worker = threading.Thread(target=_produce, daemon=True)
                self._service._bind_driver_waiter(
                    runtime, lease_token, events.cancel)
                try:
                    worker.start()
                except BaseException:
                    queue_obj.abandon_claim(claim)
                    raise
            except BaseException:
                self._service._release_driver(runtime, lease_token)
                raise
            return _TurnDrive(
                self._service, runtime, lease_token, accepted,
                events=events, box=box, worker=worker, on_event=on_event)

    def _drive_command(self, runtime: Any, queue_obj: Any, claim: Any,
                       handle: SessionHandle
                       ) -> tuple[QueueItemResult, SessionHandle | None]:
        """同步消费已认领的 command 条目（既有 `_queue_command` handler）。

        `queue_obj` 必须是**认领该条目的队列**（会话切换会在命令 handler
        执行中替换 `runtime.input_queue`——旧 in_flight 仍由旧队列完成）。
        """
        before_ref = getattr(runtime, "session_ref", None)
        try:
            runtime._last_command_cancelled = False
        except Exception:                                  # noqa: BLE001
            pass
        ok = False
        error = ""
        try:
            ok = bool(queue_obj.process_claimed(claim))
        except Exception as exc:                          # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        after_ref = getattr(runtime, "session_ref", None)
        changed = (after_ref is not None and before_ref is not None
                   and after_ref != before_ref)
        new_handle: SessionHandle | None = None
        if changed:
            new_handle = self._service._rekey_after_command(
                handle, runtime, after_ref)
        cancelled = bool(
            getattr(runtime, "_last_command_cancelled", False)) and not error
        if changed:
            status = "session_changed"
        elif cancelled:
            status = "cancelled"
        elif ok:
            status = "completed"
        else:
            status = "failed"
        return QueueItemResult(
            item_id=claim.item_id, kind=KIND_COMMAND, ok=ok,
            result=ok if ok else None, error=error,
            cancelled=cancelled, status=status), new_handle

    def status(self, handle: SessionHandle | SessionReadHandle, *,
               limit: int = QUEUE_LIST_DEFAULT_LIMIT,
               cursor: str | None = None) -> TurnStatus:
        """当前会话队列状态（in_flight 不可编辑；pending 为有界首页）。"""
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, method="turn.status")
            pending = self._service.queue._page(
                runtime, attachment, limit=limit, cursor=cursor)
            queue = getattr(runtime, "input_queue", None)
            in_flight = (queue.in_flight_item
                         if queue is not None else None)
            return TurnStatus(
                in_flight=in_flight, pending=pending,
                driver=self._service._driver_status(runtime))

    def user_activity(self, handle: SessionHandle, *,
                      reason: str = "") -> tuple[str, ...]:
        """告知续跑来源"用户有新输入/命令"（B7）——委托运行时单源。

        只读/幂等：来源自行决定暂停等自持动作；返回可见提示行（通常 0/1 行）。
        交互面在发现待处理用户输入/审批时调用（用户优先——不抢跑续跑）。
        """
        with _mapped():
            self._service._reject_controller_only_read_handle(
                handle, "turn.user_activity")
            runtime, _attachment = self._service._require_controller(
                handle, method="turn.user_activity")
            return tuple(runtime.notify_user_activity(reason=reason))

    def boundary(self, handle: SessionHandle) -> tuple[tuple[str, str], ...]:
        """空闲期回合边界 drain（幂等；无待收内容即空）。

        复用运行时 `flush_boundary`（`flush_turn_boundary` 单源）——交互面
        在**下一提示前**调用（旧 CLI `_drain_background_events` 语义）。
        返回结构化 `(kind, text)` 行供展示层分派。
        """
        with _mapped():
            self._service._reject_controller_only_read_handle(
                handle, "turn.boundary")
            runtime, _attachment = self._service._require_controller(
                handle, method="turn.boundary")
            return tuple(runtime.flush_boundary())

    def cancel(self, handle: SessionHandle) -> None:
        """取消当前回合/后台任务（与 CLI Ctrl+C 同一回路）。

        立即置本 driver 为 retiring（turn.status 可见）+ 唤醒流等待方 +
        runtime.cancel（T1/T2 abort、根审批拒绝唤醒、子代理级联）；不 join
        后台 worker；lease 保留至 worker settle；幂等。
        """
        with _mapped():
            runtime, _attachment = self._service._require_controller(handle)
            self._service._request_driver_cancel(runtime)

    def cancel_and_wait(self, handle: SessionHandle, *,
                        timeout: float | None = None) -> bool:
        """同步取消并等待当前前景 driver settle（controller-only）。

        语义 A：有 driver holder 时按该 token 取消（per-runtime gate 内
        runtime.cancel 完成后释放 gate/waiter）并等待该 token 真正 settle；
        True = 前景 driver 已 settle；timeout 到期未 settle 返回 False（仍
        retiring，不伪造）。无活跃 holder 时仍在 gate 内调用 runtime.cancel
        （清理后台任务/子代理/审批，同 turn.cancel）后返回 True；本方法只
        等待前景 driver lease，不等待后台任务完成。token-scoped 判断避免
        旧 token 释放后新 driver 被误等/误取消。
        """
        with _mapped():
            if timeout is not None:
                if isinstance(timeout, bool) or not isinstance(
                        timeout, (int, float)) or timeout < 0:
                    raise HarnessError(
                        "invalid_argument", "timeout 必须是非负数字或 None",
                        details={"timeout": repr(timeout)})
            runtime, _attachment = self._service._require_controller(
                handle, method="turn.cancel_and_wait")
            return self._service._cancel_and_wait_driver(
                runtime, None if timeout is None else float(timeout))

    def wait_settled(self, handle: SessionHandle | SessionReadHandle, *,
                     timeout: float | None = None) -> bool:
        """等待当前 driver lease settle（worker 释放）后返回 True。

        `timeout=None` 表示无界等待（Condition 唤醒，不忙等）；超时未空
        返回 False（不抛 turn_busy）。供 CLI 可见等待（/exit、retiring 后
        新输入自动重试）与调用方收口。
        """
        with _mapped():
            if timeout is not None:
                if isinstance(timeout, bool) or not isinstance(
                        timeout, (int, float)) or timeout < 0:
                    raise HarnessError(
                        "invalid_argument", "timeout 必须是非负数字或 None",
                        details={"timeout": repr(timeout)})
            runtime, _attachment = self._service._resolve_handle(
                handle, method="turn.wait_settled")
            return self._service._wait_driver_settled(
                runtime, None if timeout is None else float(timeout))


class _QueueAPI:
    """InputQueue 业务项的公共 CRUD（唯一队列；in_flight 只读）。

    `create` 只接受业务类型 `user_text` / `command`；`confirm` / `cancel`
    是控制消息，仍由 turn/approval/cancel 处理，不由渠道创建。

    读取面统一为 canonical typed 游标页（CONTRACT 同源）：

    - `list` / `list_items`：同一
      `PageResult[QueueItemInfo, QueuePageMeta]`（`items`、`page.next_cursor`、
      `page.has_more`、`page.depth`）；`limit` 默认 50、上限 500，
      稳定 keyset 入队序 `(seq, item_id)`，非法 cursor/limit fail-visible；
    - `get`：typed read（与页内条目同一 `QueueItemInfo` 形状，额外覆盖
      in_flight 条目）。
    """

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    @staticmethod
    def _item_info(row: Mapping, *, in_flight: bool) -> QueueItemInfo:
        return QueueItemInfo(
            item_id=str(row.get("item_id") or ""),
            kind=str(row.get("kind") or ""),
            text=str(row.get("text") or ""),
            source=str(row.get("source") or ""),
            enqueued_at=float(row.get("enqueued_at") or 0.0),
            ts=str(row.get("ts") or ""),
            in_flight=bool(in_flight),
            attachments=tuple(
                dict(item) for item in (row.get("attachments") or ())),
            media_parts=tuple(
                dict(item) for item in (row.get("media_parts") or ())))

    def create(self, handle: SessionHandle, kind: str, payload: Any, *,
               source: str = "api",
               attachments: list[str] | tuple[str, ...] | None = None,
               attachment_media: str | None = None) -> QueueAccepted:
        """入队一条业务输入（`user_text` / `command`；只走 InputQueue.enqueue）。

        `payload` 是该 kind 的既有 handler 载荷（str 或 dict）：
        - user_text：`{"task": ...}`（str 视为 task）；可选 `attachments`
          （有序 attachment_id）与 `attachment_media` 走与 `turn.submit`
          同一入队原语（含失败回滚）；
        - command：`{"text": "/命令", "ctx_kwargs": {...}}`（str 视为 text），
          不接受附件。

        驱动侧回调（on_event/on_approval/emit/notice）由 `turn.drive`
        在驱动前注入；本方法只登记转发槽（不是第二队列）。
        队列满 → `accepted=False` + 可见 `error`（既有 max_depth 拒绝语义）。
        """
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            kind_text = str(kind or "").strip()
            if kind_text not in BUSINESS_KINDS:
                raise HarnessError(
                    "queue_kind_forbidden",
                    "queue.create 只允许 user_text / command；"
                    "confirm / cancel 是控制消息",
                    details={"kind": kind_text})
            if isinstance(payload, Mapping):
                body = dict(payload)
            elif isinstance(payload, str):
                body = {}
            else:
                raise HarnessError(
                    "invalid_argument",
                    "payload 必须是 dict 或 str，"
                    f"收到 {type(payload).__name__}")
            if isinstance(payload, str):
                body["task" if kind_text == KIND_USER_TEXT else "text"] = payload
            content = payload_text(body).strip()
            if not content:
                raise HarnessError("invalid_argument", "payload 文本不能为空")
            if kind_text != KIND_USER_TEXT:
                if attachments is not None or attachment_media is not None:
                    raise HarnessError(
                        "invalid_argument",
                        "command 条目不接受 attachments/attachment_media")
            source_text = _text(source, "source") or "api"
            self._service._prune_drive_slots(runtime, attachment)
            slot = _DriveCallbacks()
            if kind_text == KIND_USER_TEXT:
                # 单源：与 turn.submit/run/stream 共用用户文本入队原语。
                result = self._service.turn._enqueue_user_text(
                    runtime, attachment.attachment_id, content,
                    attachments=attachments,
                    attachment_media=attachment_media,
                    media_parts=body.get("media_parts"),
                    callbacks=slot,
                    base_payload=body,
                    source=source_text)
            else:
                body["text"] = content
                ctx_kwargs = dict(body.get("ctx_kwargs") or {})
                # 展示通道由 driver 提供（queue.create 只登记转发槽）；
                # 避免把渠道侧回调写进持久 payload。
                ctx_kwargs["emit"] = slot.emit_line
                body["ctx_kwargs"] = ctx_kwargs
                result = runtime.submit(
                    attachment.attachment_id, kind_text, body,
                    source=source_text)
            if result.accepted and result.item_id:
                self._service._register_drive_slot(runtime, result.item_id, slot)
            return QueueAccepted(
                accepted=bool(result.accepted),
                item_id=result.item_id,
                queued=bool(result.queued),
                ts=str(result.ts or ""),
                error=str(result.error or ""),
                kind=kind_text)

    def get(self, handle: SessionHandle | SessionReadHandle,
            item_id: str) -> QueueItemInfo | None:
        """按 id 取队列条目（pending + in_flight；in_flight 只读）。"""
        with _mapped():
            runtime, _attachment = self._service._resolve_handle(
                handle, method="queue.get")
            needle = _text(item_id, "item_id", required=True)
            queue_obj = getattr(runtime, "input_queue", None)
            if queue_obj is None:
                return None
            row = queue_obj.item_projection(needle)
            if row is None:
                return None
            return self._item_info(
                row, in_flight=(queue_obj.in_flight == needle))

    def _page(self, runtime: Any, attachment: Any, *,
              limit: int, cursor: str | None,
              ) -> PageResult[QueueItemInfo, QueuePageMeta]:
        page = runtime.queue_page(
            attachment.attachment_id, limit=limit, cursor=cursor)
        items = tuple(
            self._item_info(row, in_flight=False)
            for row in (page.get("items") or ()))
        depth = int(page.get("depth") or 0)
        return PageResult(
            items=items,
            page=QueuePageMeta(
                kind="entity",
                has_more=bool(page.get("has_more")),
                next_cursor=_keyset_cursor(
                    page.get("next_cursor"), "forward"),
                total=depth,
                depth=depth,
            ),
        )

    def list(self, handle: SessionHandle | SessionReadHandle, *,
             limit: int = QUEUE_LIST_DEFAULT_LIMIT,
             cursor: str | None = None,
             ) -> PageResult[QueueItemInfo, QueuePageMeta]:
        """pending 队列的有界 typed 游标页（`PageResult` + `QueuePageMeta`）。"""
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, method="queue.list")
            return self._page(runtime, attachment, limit=limit, cursor=cursor)

    def list_items(self, handle: SessionHandle | SessionReadHandle, *,
                   limit: int = QUEUE_LIST_DEFAULT_LIMIT,
                   cursor: str | None = None,
                   ) -> PageResult[QueueItemInfo, QueuePageMeta]:
        """与 `list` 同形同源（`PageResult` + `QueuePageMeta`）。"""
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, method="queue.list_items")
            return self._page(runtime, attachment, limit=limit, cursor=cursor)

    def update(self, handle: SessionHandle, item_id: str,
               text: str) -> bool:
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, on_read_only="mutation", method="queue.update")
            return bool(runtime.queue_update(
                attachment.attachment_id, str(item_id), str(text)))

    def remove(self, handle: SessionHandle, item_id: str) -> bool:
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, on_read_only="mutation", method="queue.remove")
            removed = bool(runtime.queue_remove(
                attachment.attachment_id, str(item_id)))
            if removed:
                self._service._discard_drive_slots(runtime, [str(item_id)])
            return removed

    def clear(self, handle: SessionHandle) -> int:
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, on_read_only="mutation", method="queue.clear")
            before = [
                str(row.get("item_id") or "")
                for row in _iter_queue_rows(runtime, attachment)]
            cleared = int(runtime.queue_clear(attachment.attachment_id))
            if cleared:
                self._service._discard_drive_slots(runtime, before)
            return cleared


class _MediaAPI:
    """媒体构建公共面（复用 `orch.service.media` / `orch.model_config` 单源）。

    CLI/渠道经此入口构建媒体（E4 迁移落地后不直连
    `deeparche.orch.service.media` / `deeparche.orch.model_config`）：

    - `capabilities(model, config=...)`：模型级配置 → 模态能力投影
      （`resolve_model_config` + `media_capabilities` 同一单源）；
    - `build(images=..., audio=..., video=..., capabilities=...)`：
      复用既有 `build_media_parts`，按能力门控——多模态模型编码；
      纯文本/不支持的 modality 返回**路径引用块**（不伪造编码），
      输入错误进入 `errors`（不吞）。
    """

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def capabilities(self, model: str = "", *, config: dict | None = None,
                     model_map: Any = None) -> MediaCapabilities:
        """模型配置 → 媒体能力投影（与运行时装配同一解析单源）。

        `resolve_model_config`（wire model + `[models.*]`）与
        `resolve_media_exts`（`[tools.media]`）复用装配路径的既有实现；
        只读投影、不读第二配置源、不写盘。`config=None` = 无配置（内置默认）。
        """
        with _mapped():
            from deeparche.orch.model_config import resolve_model_config
            from deeparche.orch.service.media import media_capabilities
            from deeparche.product.orch.config_compose import resolve_media_exts

            if config is not None and not isinstance(config, Mapping):
                raise HarnessError(
                    "invalid_argument",
                    "config 必须是 dict/Mapping 或 None，"
                    f"收到 {type(config).__name__}")
            if model_map is not None and not isinstance(model_map, Mapping):
                raise HarnessError(
                    "invalid_argument",
                    "model_map 必须是 dict/Mapping 或 None，"
                    f"收到 {type(model_map).__name__}")
            toml = dict(config or {})
            mapping = dict(model_map) if model_map else None
            model_cfg = resolve_model_config(
                str(model or ""), toml, {}, model_map=mapping)
            caps = media_capabilities(
                model_cfg, resolve_media_exts(toml.get("tools")))
            return MediaCapabilities(
                modalities=tuple(
                    str(item) for item in (caps.get("modalities") or ())),
                attachment_media=self._service.attachment_media)

    def build(self, *, images: Any = None, audio: Any = None,
              video: Any = None,
              capabilities: Any = None) -> MediaBuildInfo:
        """附件参数 → 媒体 Part（复用既有 `build_media_parts` 单源）。

        `capabilities` 接受 `MediaCapabilities` / dict / None（None = 纯文本：
        所有文件走路径引用块）。返回 `MediaBuildInfo`；不支持/失败可见，
        不伪造 Part。
        """
        with _mapped():
            from types import SimpleNamespace

            from deeparche.orch.service.media import build_media_parts

            args = SimpleNamespace(
                image=_media_paths(images, "images"),
                audio=_media_paths(audio, "audio"),
                video=_media_paths(video, "video"))
            caps = _media_capabilities_dict(capabilities)
            parts, errors = build_media_parts(args, capabilities=caps)
            return MediaBuildInfo(
                parts=tuple(parts),
                errors=tuple(str(item) for item in errors),
                modalities=tuple(
                    str(item) for item in (caps.get("modalities") or ())))


# ============================================================
# Event / Attachment / Approval
# ============================================================

class _EventAPI:
    """EventLog 派生只读视图（snapshot/since/history/detail；无第二内容源）。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def _durable_parts(self, handle: SessionReadHandle,
                       method: str, *, live_feed: bool = False
                       ) -> tuple[SessionRef, str, str]:
        if live_feed:
            self._service._resolve_feed_read(handle, method)
        else:
            self._service._check_read_only_layer_a(handle, method)
        ref = handle.session_ref
        root = self._service._canonical_work_dir(ref.work_dir, required=True)
        sid = _text(ref.session_id, "session_id", required=True)
        return SessionRef(root, sid, int(ref.generation or 0)), root, sid

    def _open_durable(self, root: str, sid: str) -> tuple[Any, Any]:
        catalog = self._service._catalog(root)
        access = catalog.open_read_access(sid)
        if access.error:
            self._service.session._raise_view_error(access, sid=sid)
        return catalog, access

    @staticmethod
    def _durable_corrupt(sid: str, exc: BaseException) -> HarnessError:
        return HarnessError(
            "session_corrupt", f"会话数据损坏：{sid!r}",
            details={"session_id": sid,
                     "detail": f"{type(exc).__name__}: {exc}"})

    def snapshot(self, handle: SessionHandle | SessionReadHandle) -> Snapshot:
        """展示快照（复合 envelope；state.transcript 为交互页 PageResult）。

        Snapshot 保留 session_ref/cursor/before_cursor/has_more/latest_seq/
        view_epoch；transcript 默认最多 20 个完整 unit（单 unit 多大都完整
        返回；没有 max_bytes/8 MiB 页预算）。
        """
        with _mapped():
            if isinstance(handle, SessionReadHandle):
                if handle.live and handle.runtime_attached:
                    runtime, attachment = self._service._resolve_handle(
                        handle, method="event.snapshot")
                    return _snapshot_with_interaction_page(
                        runtime.session_snapshot(attachment.attachment_id))
                ref, root, sid = self._durable_parts(
                    handle, "event.snapshot", live_feed=bool(handle.live))
                catalog, access = self._open_durable(root, sid)
                try:
                    config = catalog.display_config()
                    try:
                        from deeparche.product.orch.transcript_view import (
                            TranscriptWindow)
                        window = TranscriptWindow(
                            access.journal,
                            page_events=int(config.display_event_page_size),
                            max_cached_pages=int(
                                config.display_event_page_cache_pages))
                        return _snapshot_with_interaction_page(
                            snapshot_from_window(
                                window, ref, config.command_visibility))
                    except HarnessError:
                        raise
                    except Exception as exc:  # noqa: BLE001 —— 只读 fail-visible
                        raise self._durable_corrupt(sid, exc) from exc
                finally:
                    access.close()
            runtime, attachment = self._service._resolve_handle(handle)
            return _snapshot_with_interaction_page(
                runtime.session_snapshot(attachment.attachment_id))

    def detail(self, handle: SessionHandle | SessionReadHandle, *,
               event_id: str) -> EventEnvelope:
        """按 event_id 读取完整原始事件（EventEnvelope；不裁剪）。

        只经索引/端口单源取该事件（不重放全历史；不写盘/不改 runtime）；
        不存在或非法 event_id ⇒ `HarnessError("event_not_found")`。
        """
        with _mapped():
            if not isinstance(event_id, str) or not event_id.strip():
                raise HarnessError(
                    "event_not_found", "event_id 必须是非空字符串")
            if isinstance(handle, SessionReadHandle):
                if handle.live and handle.runtime_attached:
                    runtime, attachment = self._service._resolve_handle(
                        handle, method="event.detail")
                    return runtime.event_detail(
                        attachment.attachment_id, event_id)
                ref, root, sid = self._durable_parts(
                    handle, "event.detail", live_feed=bool(handle.live))
                _catalog, access = self._open_durable(root, sid)
                try:
                    try:
                        return event_detail_from_journal(
                            access.journal, ref, event_id)
                    except Exception as exc:  # noqa: BLE001
                        if is_event_not_found_error(exc):
                            raise HarnessError(
                                "event_not_found",
                                f"事件不存在：{event_id!r}",
                                details={"event_id": event_id,
                                         "session_id": sid}) from exc
                        raise self._durable_corrupt(sid, exc) from exc
                finally:
                    access.close()
            runtime, attachment = self._service._resolve_handle(handle)
            return runtime.event_detail(
                attachment.attachment_id, event_id)

    def since(self, handle: SessionHandle | SessionReadHandle, cursor: int,
              limit: int | None = None,
              ) -> PageResult[EventEnvelope, EventPageMeta]:
        """单页原始事件（`PageResult`；`limit` 是原始事件数）。

        `items` 为 `(cursor, cursor+limit]` 的完整原始事件（payload 不裁切）；
        `page.next_cursor` 只在 `has_more=True` 时给出最后一条事件 seq；
        `truncated`/`snapshot_required` 保留游标越界信号。无 `max_bytes`/
        字节预算，event.detail 仍是单事件完整读取。
        """
        with _mapped():
            if isinstance(cursor, bool) or not isinstance(cursor, int) \
                    or cursor < 0:
                raise HarnessError(
                    "invalid_argument", "cursor 必须是非负整数")
            wanted = (EVENTS_SINCE_DEFAULT_LIMIT if limit is None
                      else validate_events_since_limit(limit))
            if isinstance(handle, SessionReadHandle):
                if handle.live and handle.runtime_attached:
                    runtime, attachment = self._service._resolve_handle(
                        handle, method="event.since")
                    batch = runtime.events_since(
                        attachment.attachment_id, cursor, limit=wanted)
                    return batch
                ref, root, sid = self._durable_parts(
                    handle, "event.since", live_feed=bool(handle.live))
                _catalog, access = self._open_durable(root, sid)
                try:
                    try:
                        batch = events_since_from_journal(
                            access.journal, ref, cursor, wanted)
                    except Exception as exc:  # noqa: BLE001
                        raise self._durable_corrupt(sid, exc) from exc
                    return batch
                finally:
                    access.close()
            runtime, attachment = self._service._resolve_handle(handle)
            batch = runtime.events_since(
                attachment.attachment_id, cursor, limit=wanted)
            return batch

    def history(self, handle: SessionHandle | SessionReadHandle, *,
                cursor: int | None = None,
                direction: str = "backward",
                limit: int = 20,
                ) -> PageResult[InteractionUnit, InteractionPageMeta]:
        """交互页（`limit` = InteractionUnit 数，默认 20，范围 1..100）。

        `direction="backward"`：cursor=None 读尾页，否则读更旧一页；
        `direction="forward"`：必须给 cursor，读更新一页。items 是完整
        unit（不按字节裁切/跳过）；`page.has_more` 按 direction 表示是否
        还有下一页；`page.next_cursor` 只在 has_more 时给出。没有
        max_bytes/PageBudget/8 MiB 页预算。
        """
        with _mapped():
            from deeparche.product.orch.transcript_view import (
                validate_interaction_unit_limit)

            if direction not in ("backward", "forward"):
                raise ValueError(
                    f"非法 interaction direction={direction!r}（只允许 "
                    "backward/forward）")
            size = validate_interaction_unit_limit(limit)
            cursor_seq = validate_history_cursor(cursor)
            if direction == "forward" and cursor_seq is None:
                raise ValueError("direction='forward' 需要 cursor")
            if isinstance(handle, SessionReadHandle):
                if handle.live and handle.runtime_attached:
                    runtime, attachment = self._service._resolve_handle(
                        handle, method="event.history")
                    page = runtime.history_page(
                        attachment.attachment_id, cursor=cursor_seq,
                        direction=direction, limit=size)
                    return _interaction_page(page, direction=direction)
                ref, root, sid = self._durable_parts(
                    handle, "event.history", live_feed=bool(handle.live))
                catalog, access = self._open_durable(root, sid)
                try:
                    config = catalog.display_config()
                    try:
                        from deeparche.product.orch.transcript_view import (
                            TranscriptWindow)
                        window = TranscriptWindow(
                            access.journal,
                            page_events=int(config.display_event_page_size),
                            max_cached_pages=int(
                                config.display_event_page_cache_pages))
                        page = interaction_window_page_from_window(
                            window, cursor=cursor_seq, direction=direction,
                            unit_limit=size,
                            command_visibility=config.command_visibility)
                        return _interaction_page(page, direction=direction)
                    except HarnessError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        raise self._durable_corrupt(sid, exc) from exc
                finally:
                    access.close()
            runtime, attachment = self._service._resolve_handle(handle)
            page = runtime.history_page(
                attachment.attachment_id, cursor=cursor_seq,
                direction=direction, limit=size)
            return _interaction_page(page, direction=direction)

    def targets(self, handle: SessionHandle | SessionReadHandle, *,
                limit: int = 100,
                before_seq: int | None = None,
                ) -> PageResult[TargetRow, EntityPageMeta]:
        """fork/revert event 目标分页（完整事件时间线；纯只读）。

        `limit` 必须为 1..EVENT_TARGETS_MAX_LIMIT（默认 100/上限 500）；
        `limit<=0`/超大/非法 fail-visible；`before_seq` 是更旧一页的 seq 游标。
        实现只转发 runtime 单源（不复制事件/可见性逻辑）。
        """
        with _mapped():
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise HarnessError(
                    "invalid_argument",
                    f"limit 必须是整数，收到 {type(limit).__name__}")
            if limit < 1 or limit > EVENT_TARGETS_MAX_LIMIT:
                raise HarnessError(
                    "invalid_argument",
                    f"limit 必须在 1..{EVENT_TARGETS_MAX_LIMIT}，收到 {limit}")
            if before_seq is not None:
                before_seq = _nonneg_int(before_seq, "before_seq")
            runtime, _attachment = self._service._resolve_handle(
                handle, method="event.targets")
            page = runtime.event_targets(
                limit=limit, before_seq=before_seq)
            items = tuple(
                TargetRow(event_id=str(row[0]), label=str(row[1]),
                          footer=str(row[2]))
                for row in (page.get("rows") or ()))
            return _entity_page(
                items,
                has_more=page.get("has_more"),
                next_cursor=_seq_cursor(page.get("next_before_seq")))

    def stream(self, handle: SessionHandle | SessionReadHandle, cursor: int = 0,
               *, limit: int | None = None,
               max_batches: int | None = None,
               idle_timeout: float = 0.0,
               poll_interval: float = 0.2,
               ) -> Iterator[PageResult[EventEnvelope, EventPageMeta]]:
        """增量事件迭代（EventLog/`events_since` 单源；无第二事件总线）。

        - 每个 yield 是事件页 `PageResult[EventEnvelope, EventPageMeta]`
          （与 `since` 同一契约；`limit` 是每批原始事件数），cursor 单调
          前进；空批不 yield；
        - `limit` 是每批上限（沿用 `events_since` 的 1..2000 校验）；
        - 默认**有限**：取完当前可用事件即停；`idle_timeout>0` 时在空批后
          最多等待该秒数再结束（轻量轮询，不是网络长连接）；
        - `max_batches` 限制总批数；返回的生成器支持 `close()` 提前终止；
        - 参数/session 状态在调用时即刻校验（失败可见），不在首次 next
          才发现。
        """
        with _mapped():
            if isinstance(cursor, bool) or not isinstance(cursor, int) \
                    or cursor < 0:
                raise HarnessError(
                    "invalid_argument", "cursor 必须是非负整数")
            if limit is not None:
                limit = validate_events_since_limit(limit)
            if max_batches is not None:
                max_batches = _nonneg_int(max_batches, "max_batches")
            if (isinstance(idle_timeout, bool)
                    or not isinstance(idle_timeout, (int, float))
                    or idle_timeout < 0):
                raise HarnessError(
                    "invalid_argument", "idle_timeout 必须是非负数")
            if (isinstance(poll_interval, bool)
                    or not isinstance(poll_interval, (int, float))
                    or poll_interval <= 0):
                raise HarnessError(
                    "invalid_argument", "poll_interval 必须为正数")
            self._service._resolve_handle(handle, method="event.stream")
        return self._stream(handle, cursor, limit, max_batches,
                            float(idle_timeout), float(poll_interval))

    def _stream(self, handle: SessionHandle | SessionReadHandle, cursor: int,
                limit: int | None, max_batches: int | None,
                idle_timeout: float,
                poll_interval: float,
                ) -> Iterator[PageResult[EventEnvelope, EventPageMeta]]:
        current = int(cursor)
        batches = 0
        idle_deadline: float | None = None
        while True:
            if max_batches is not None and batches >= max_batches:
                return
            with _mapped():
                runtime, attachment = self._service._resolve_handle(
                    handle, method="event.stream")
                batch = (runtime.events_since(
                             attachment.attachment_id, current)
                         if limit is None else
                         runtime.events_since(
                             attachment.attachment_id, current,
                             limit=int(limit)))
                page = batch
            if page.items:
                yield page
                batches += 1
                current = int(page.items[-1].seq)
                idle_deadline = None
                continue
            if idle_timeout <= 0:
                return
            now = time.monotonic()
            if idle_deadline is None:
                idle_deadline = now + idle_timeout
            if now >= idle_deadline:
                return
            time.sleep(min(poll_interval, idle_deadline - now))

    def follow(self, handle: SessionHandle | SessionReadHandle, *,
               after_live_seq: int = 0,
               include_ephemeral: bool = True,
               ) -> Iterator[LiveEvent]:
        """实时事件订阅（`LiveEvent` 迭代器；durable + ephemeral 同流）。

        - 只接受 live 句柄：controller/observer `SessionHandle`、
          `(T,T)` runtime-live 或 `(T,F)` feed-live `SessionReadHandle`；
          durable `(F,F)` 明确 `read_only_live_unavailable`；伪造/未注册
          `(T,F)` fail-visible；
        - `after_live_seq` 必须落在当前 feed ring 覆盖范围内（0 = 从头，
          仅在 ring 仍保留起点时有效）；过期/缺口/未来游标 ⇒
          `HarnessError("resync_required")`（details 带 live_seq/覆盖范围/
          generation/after_live_seq/现状），stale generation ⇒
          `stale_generation`；
        - `include_ephemeral=False` 只交付 durable 事件（仍经同一 live_seq
          坐标；durable 事件 `event.seq` 为原 EventLog seq）；
        - 参数/session/游标在调用时即刻校验；返回迭代器支持 `close()`
          （只释放自身订阅；`session.close(read_handle)` 释放该句柄名下全部
          订阅）；正常结束/句柄关闭 ⇒ StopIteration；
        - 慢消费由 feed 有界队列标记 `resync_required`（发布者永不等待/
          不阻塞 writer；不伪造完整流）。
        """
        with _mapped():
            after = _nonneg_int(after_live_seq, "after_live_seq")
            if not isinstance(include_ephemeral, bool):
                raise HarnessError(
                    "invalid_argument", "include_ephemeral 必须是布尔值",
                    details={"method": "event.follow"})
            feed: LiveSessionFeed
            session_ref: SessionRef
            track_handle: SessionReadHandle | None = None
            if isinstance(handle, SessionReadHandle):
                if handle.live and handle.runtime_attached:
                    runtime, _attachment = self._service._resolve_live_read(
                        handle, "event.follow")
                    feed = self._service._runtime_live_feed(
                        runtime, "event.follow")
                    session_ref = handle.session_ref
                    track_handle = handle
                elif handle.live:
                    feed, entry = self._service._resolve_feed_read(
                        handle, "event.follow")
                    entry_ref = entry.get("runtime_ref")
                    session_ref = (entry_ref if isinstance(
                        entry_ref, SessionRef) else handle.session_ref)
                    track_handle = handle
                else:
                    raise self._service._live_unavailable_error(
                        handle, "event.follow")
            elif isinstance(handle, SessionHandle):
                runtime, _attachment = self._service._resolve_handle(
                    handle, method="event.follow")
                feed = self._service._runtime_live_feed(
                    runtime, "event.follow")
                runtime_ref = getattr(runtime, "session_ref", None)
                if not isinstance(runtime_ref, SessionRef):
                    raise HarnessError(
                        "internal_error", "runtime 缺少 session_ref",
                        details={"method": "event.follow"})
                session_ref = runtime_ref
            else:
                raise HarnessError(
                    "invalid_argument",
                    f"需要 SessionHandle 或 SessionReadHandle，收到 "
                    f"{type(handle).__name__}",
                    details={"method": "event.follow"})
            try:
                subscription = feed.subscribe(
                    after_live_seq=after,
                    include_ephemeral=include_ephemeral)
            except LiveFeedError as exc:
                raise _feed_error_to_harness(exc) from exc
            if track_handle is not None:
                self._service._track_read_subscription(
                    track_handle, subscription)
            return _LiveFollowIterator(
                self._service, subscription, session_ref, track_handle)


class _LiveFollowIterator:
    """`event.follow` 迭代器（LiveEvent 投影；close 只释放自身订阅）。"""

    def __init__(self, service: HarnessService, subscription: Any,
                 session_ref: SessionRef,
                 handle: SessionReadHandle | None) -> None:
        self._service = service
        self._subscription = subscription
        self._session_ref = session_ref
        self._handle = handle
        self._closed = False
        self._lock = threading.Lock()

    def __iter__(self) -> "_LiveFollowIterator":
        return self

    def __next__(self) -> LiveEvent:
        if self._closed:
            raise StopIteration
        try:
            item = self._subscription.next_event()
        except LiveFeedError as exc:
            self.close()
            raise _feed_error_to_harness(exc) from exc
        if item is None:
            self.close()
            raise StopIteration
        payload = dict(item.payload)
        if item.ephemeral:
            return LiveEvent(
                ephemeral=True,
                live_seq=int(item.live_seq),
                kind=str(item.kind),
                payload=payload,
                durable_anchor_seq=int(item.durable_anchor_seq))
        envelope = EventEnvelope(
            session_ref=self._session_ref,
            seq=int(item.event_seq),
            event_id=str(item.event_id),
            kind=str(item.kind),
            payload=payload,
            ts=str(item.ts))
        return LiveEvent(
            ephemeral=False,
            live_seq=int(item.live_seq),
            kind=str(item.kind),
            payload=payload,
            event=envelope)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._subscription.close()
        except Exception:                              # noqa: BLE001
            pass
        try:
            if isinstance(self._handle, SessionReadHandle):
                self._service._untrack_read_subscription(
                    self._handle, self._subscription)
        except Exception:                              # noqa: BLE001
            pass

    def __enter__(self) -> "_LiveFollowIterator":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:                              # noqa: BLE001
            pass


class _InputAPI:
    """对话输入附件（InputAttachmentService 单源；不是文件管理器）。

    - `attach` 只写 `<sessions>/<session>/attachments/uploads/<attachment>/`；
    - `storage` 只读；`cleanup` 默认 dry_run、`confirm=True` 才执行；
    - bound 附件不可 drop/cleanup；`session.delete` 随会话清理本地附件。
    """

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def attach(self, handle: SessionHandle, filename: str,
               media_type: str = "", content: Any = b"") -> InputAttachmentRef:
        """流式落盘一个附件并返回结构化 ref（当前会话 controller 才可写）。"""
        with _mapped():
            runtime, _attachment = self._service._require_controller(handle)
            session_id = str(runtime.session_ref.session_id)
            svc = self._service._input_attachments(runtime)
            return svc.attach(session_id, filename, media_type, content)

    def drop(self, handle: SessionHandle, attachment_id: str) -> bool:
        """删除 ready/unbound 附件（bound ⇒ `attachment_already_bound`）。"""
        with _mapped():
            runtime, _attachment = self._service._require_controller(handle)
            svc = self._service._input_attachments(runtime)
            return bool(svc.drop(
                str(runtime.session_ref.session_id), str(attachment_id)))

    def storage(
            self, handle: SessionHandle | SessionReadHandle
    ) -> InputStorageInfo:
        """会话附件存储统计（只读；observer 句柄亦可）。"""
        with _mapped():
            runtime, _attachment = self._service._resolve_handle(
                handle, method="input.storage")
            svc = self._service._input_attachments(runtime)
            return svc.storage(str(runtime.session_ref.session_id))

    def cleanup(self, handle: SessionHandle, *, scope: str = "unbound",
                older_than: float | None = None, dry_run: bool = True,
                confirm: bool = False) -> CleanupInfo:
        """显式清理未绑定附件（默认 dry_run；`confirm=True` 才删除）。"""
        with _mapped():
            runtime, _attachment = self._service._require_controller(handle)
            svc = self._service._input_attachments(runtime)
            return svc.cleanup(
                str(runtime.session_ref.session_id), scope=str(scope),
                older_than=older_than, dry_run=bool(dry_run),
                confirm=bool(confirm))


class _AttachmentAPI:
    """现有 attachment 能力（controller 只能由 writer lease 路径创建）。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def attach(self, handle: SessionHandle, role: str = "observer",
               after_seq: int = 0) -> Attachment:
        """创建 observer attachment（controller 由 session.open/resume 持有）。"""
        with _mapped():
            if str(role) != "observer":
                raise HarnessError(
                    "invalid_argument",
                    "controller 只能由 session.open/resume 的 writer lease "
                    "创建；已有 controller 请用 transfer_controller")
            runtime, _attachment = self._service._resolve_handle(
                handle, on_read_only="mutation", method="attachment.attach")
            return runtime.attach(
                role="observer",
                after_seq=_nonneg_int(after_seq, "after_seq"))

    def get(self, handle: SessionHandle | SessionReadHandle,
            attachment_id: str) -> Attachment:
        with _mapped():
            runtime, _attachment = self._service._resolve_handle(
                handle, method="attachment.get")
            found = runtime.get_attachment(str(attachment_id))
            if found is None:
                raise HarnessError(
                    "attachment_not_found",
                    f"attachment 不存在：{attachment_id!r}")
            return found

    def detach(self, handle: SessionHandle, attachment_id: str) -> None:
        """移除 attachment（若移除 handle 的 controller，该句柄停止可写）。"""
        with _mapped():
            runtime, _attachment = self._service._resolve_handle(
                handle, on_read_only="mutation", method="attachment.detach")
            runtime.detach(str(attachment_id))

    def transfer_controller(self, handle: SessionHandle,
                            to_attachment_id: str, *,
                            keep_as_observer: bool = False) -> SessionHandle:
        """转移 controller 并返回更新后的句柄（owner/lease 不变）。"""
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            updated = runtime.transfer_controller(
                attachment.attachment_id, str(to_attachment_id),
                keep_as_observer=bool(keep_as_observer))
            return SessionHandle(
                session_ref=handle.session_ref,
                attachment=updated,
                owner_id=handle.owner_id,
                lease_id=handle.lease_id,
                created=False)

    def list(self, *_args: Any, **_kwargs: Any) -> None:
        """[范围外] ProductRuntime 无公开 attachment 列举面。"""
        self._service._unsupported("attachment.list")

    def storage(self, *_args: Any, **_kwargs: Any) -> None:
        """[范围外] 对话输入附件存储归 T6。"""
        self._service._unsupported("attachment.storage")

    def cleanup(self, *_args: Any, **_kwargs: Any) -> None:
        """[范围外] 对话输入附件清理归 T6（默认不自动清理）。"""
        self._service._unsupported("attachment.cleanup")


class _ApprovalAPI:
    """审批待决/作答（与 `/pending` `/decide` 同一单源）。

    E2c 补齐请求方侧 transport（E4 迁移后 CLI/渠道不再直连 orch 审批业务）：

    - `publish(spec)`：经 `approval_pending.build_request/publish_request`
      发布到既有 `FileApprovalBus`（不暴露 bus 类）；
    - `wait(ticket, agent_id="", audit=True)`：经 `resolve_decision`
      （注册点优先 → 总线同步桥）取决策，并按既有 `audit_decision` /
      `audit_approver_for` 单源落审（`audit=False` 仅用于已有
      ApprovalPort/terminal 审计 owner 的路径，防止双审计）；
    - `list/get/decide` 保持既有语义（`decide` 的终态审计仍由
      `ScopedApprovalPending` 唯一 terminal 写者完成）。
    """

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def _audit(self, work_dir: Any, tool_name: Any, decision: Any, *,
               summary: Any = "", approver: Any = "user",
               session_id: Any = "", request_id: Any = "",
               actor: Any = "") -> str:
        """审批决策审计单源（`audit_decision`；不新增审计格式）。"""
        from deeparche.product.orch.approval_pending import audit_decision
        return audit_decision(
            str(work_dir or self._service.work_dir),
            str(tool_name or ""), str(decision or ""),
            summary=str(summary or ""),
            approver=str(approver or "user"),
            session_id=str(session_id or ""),
            request_id=str(request_id or ""),
            actor=str(actor or ""))

    def publish(self, spec: ApprovalRequestSpec) -> ApprovalTicketInfo:
        """发布待批请求（工具审批必须复用确认身份的 request_id/args_hash）。"""
        with _mapped():
            if not isinstance(spec, ApprovalRequestSpec):
                raise HarnessError(
                    "invalid_argument", "spec 必须是 ApprovalRequestSpec")
            from deeparche.product.orch.approval_api import DECISIONS, DENY
            from deeparche.product.orch.approval_pending import (
                build_request,
                publish_request,
            )

            timeout_s = spec.timeout_s
            if timeout_s is not None:
                if (isinstance(timeout_s, bool)
                        or not isinstance(timeout_s, (int, float))):
                    raise HarnessError(
                        "invalid_argument",
                        f"timeout_s 必须是数字或 None，收到 "
                        f"{type(timeout_s).__name__}")
                if timeout_s < 0:
                    raise HarnessError(
                        "invalid_argument", "timeout_s 不能为负")
            default = str(spec.default_on_timeout or DENY)
            if default not in DECISIONS:
                raise HarnessError(
                    "invalid_argument",
                    f"default_on_timeout 必须是 {DECISIONS} 之一，"
                    f"收到 {default!r}")
            req = build_request(
                kind=spec.kind,
                tool_name=spec.tool_name,
                args_display=spec.args_display,
                risk=spec.risk,
                system_reason=spec.system_reason,
                model_reason=spec.model_reason,
                source=spec.source or "main",
                work_dir=self._service.work_dir,
                session_id=spec.session_id,
                call_id=spec.call_id,
                request_id=spec.request_id,
                args_hash=spec.args_hash,
                timeout_s=timeout_s,
                default_on_timeout=default)
            publish_request(req)
            return ApprovalTicketInfo(
                request_id=req.request_id,
                kind=req.kind,
                tool_name=req.tool_name,
                session_id=req.session_id,
                call_id=req.call_id,
                args_hash=req.args_hash,
                requester=req.requester,
                created_at=req.created_at,
                timeout_s=req.timeout_s,
                default_on_timeout=req.default_on_timeout)

    def wait(self, ticket: ApprovalTicketInfo, *, agent_id: str = "",
             audit: bool = True) -> ApprovalDecisionInfo:
        """等待决策（超时/取消保真）；`audit=True` 时内部完成业务审计。

        `audit=False` 用于调用方已有 ApprovalPort/terminal 审计 owner 的
        路径（旧 `_bus_approve(audit_here=False)` 同义），避免同一决策
        落两条审计。
        """
        with _mapped():
            if not isinstance(ticket, ApprovalTicketInfo):
                raise HarnessError(
                    "invalid_argument", "ticket 必须是 ApprovalTicketInfo")
            request_id = _text(
                ticket.request_id, "ticket.request_id", required=True)
            from deeparche.product.orch.approval_api import (
                FileApprovalBus,
                KIND_COMMAND,
            )
            from deeparche.product.orch.approval_pending import (
                normalize_decision,
                wait_request,
            )
            from deeparche.product.orch.approval_relay import audit_approver_for

            req = FileApprovalBus(self._service.work_dir).get(request_id)
            if req is None:
                raise HarnessError(
                    "approval_not_found", f"未找到待批：{request_id!r}",
                    details={"request_id": request_id})
            dec = wait_request(req, agent_id=_text(agent_id, "agent_id"))
            mapped = str(normalize_decision(dec) or "")
            if audit:
                summary = (req.system_reason if req.kind == KIND_COMMAND
                           else req.args_display) or ""
                self._audit(
                    self._service.work_dir, req.tool_name or "", mapped,
                    summary=summary, approver=audit_approver_for(dec),
                    session_id=req.session_id, request_id=request_id,
                    actor=str(getattr(dec, "decider", "") or ""))
            return ApprovalDecisionInfo(
                request_id=request_id,
                decision=mapped,
                raw_decision=str(getattr(dec, "decision", "") or ""),
                decider=str(getattr(dec, "decider", "") or ""),
                note=str(getattr(dec, "note", "") or ""),
                decided_at=float(getattr(dec, "decided_at", 0.0) or 0.0),
                session_id=str(
                    getattr(dec, "session_id", "") or req.session_id))

    def audit_local(self, *, work_dir: str | None = None, tool_name: str = "",
                    decision: str = "", summary: str = "",
                    approver: str = "user", session_id: str = "",
                    request_id: str = "") -> str:
        """本地（TTY）确认决策审计——复用 `audit_decision` 单源。

        本地确认不发布审批总线（无 request/ticket）；本入口只落业务审计，
        字段与旧 CLI 直连 `audit_decision` 完全一致（approver 默认 `user`，
        `what` 记命令名/工具名，摘要 = 面板问句/参数）。CLI 不得再直连
        `approval_pending.audit_decision`。
        """
        with _mapped():
            return self._audit(
                work_dir, tool_name, decision, summary=summary,
                approver=approver, session_id=session_id,
                request_id=request_id)

    def list(self, handle: SessionHandle | SessionReadHandle, *,
             limit: int = APPROVAL_LIST_DEFAULT_LIMIT,
             cursor: str | None = None,
             ) -> PageResult[dict, EntityPageMeta]:
        """待决审批有界游标页（local+bus 合并；同一 DTO 行形状）。"""
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, method="approval.list")
            page = runtime.approvals(
                attachment.attachment_id, limit=limit, cursor=cursor)
            return _entity_page(
                (dict(row) for row in (page.get("items") or ())),
                has_more=page.get("has_more"),
                next_cursor=_keyset_cursor(
                    page.get("next_cursor"), "forward"))

    def get(self, handle: SessionHandle | SessionReadHandle,
            request_id: str) -> dict:
        """按 request_id 直接查 local/bus（不扫描全部待决列表）。"""
        with _mapped():
            runtime, attachment = self._service._resolve_handle(
                handle, method="approval.get")
            rid = _text(request_id, "request_id", required=True)
            row = runtime.approval_get(attachment.attachment_id, rid)
            if row is None:
                raise HarnessError(
                    "approval_not_found",
                    f"未找到待批：{rid!r}",
                    details={"request_id": rid})
            return dict(row)

    def decide(self, handle: SessionHandle, request_id: str, word: str, *,
               agent_id: str = "") -> dict:
        with _mapped():
            runtime, attachment = self._service._require_controller(handle)
            return dict(runtime.decide_approval(
                attachment.attachment_id, str(request_id), str(word),
                agent_id=str(agent_id or "")))


# ============================================================
# Agents / Config / Cost / Input history
# ============================================================

class _AgentsAPI:
    """智能体预设的 live 只读投影（每次调用重扫——与命令面同一单源）。

    与 `capabilities().agent_options` 的区别：caps 是**快照**（命令边界后
    刷新）；本面每次调用都执行 `discover_agent_options`（settings +
    discovery + options 单源），供 CLI 补全恢复「每次按键反映磁盘上
    新增/改名/删除预设」的旧语义。

    `toml_config` 是调用方的**当前会话配置快照**：传入时应用
    `[agents].directories / directories_mode`；未传入时为空配置
    （只走默认锚定）。本面不重新 load deeparche.toml——修改目录设置
    本身仍需重启/重装配后生效。
    """

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def options(self, *, work_dir: str | None = None,
                toml_config: dict | None = None,
                ) -> CompletionView[AgentInfo]:
        """agent 候选 `(name, description)` 的稳定 DTO 投影（live 重扫）。

        不是 Page：返回 `CompletionView[AgentInfo]`（mode="complete"，
        无 cursor/limit；每次调用重扫完整候选集合）。
        """
        with _mapped():
            from deeparche.product.orch.agents import discover_agent_options
            root = str(work_dir or self._service.work_dir)
            rows = tuple(
                AgentInfo(name=str(name), description=str(desc or ""))
                for name, desc in discover_agent_options(
                    root, toml_config or {}))
            return CompletionView(items=rows, mode="complete")


class _ConfigAPI:
    """运行中会话的配置读写（委托 ProductRuntime/ConfigManager 单源）。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def source(self, handle: SessionHandle | SessionReadHandle) -> dict:
        with _mapped():
            return dict(self._service._runtime(
                handle, method="config.source").config_source())

    def get(self, handle: SessionHandle | SessionReadHandle, key: str, *,
            target: str = "deeparche") -> dict:
        with _mapped():
            return dict(self._service._runtime(
                handle, method="config.get").config_get(
                str(key), target=str(target)))

    def list(self, handle: SessionHandle | SessionReadHandle,
             section: str = "", *,
             target: str = "deeparche") -> dict:
        with _mapped():
            return dict(self._service._runtime(
                handle, method="config.list").config_list(
                str(section), target=str(target)))

    def sections(self, handle: SessionHandle | SessionReadHandle, *,
                 target: str = "deeparche") -> CompletionView[str]:
        """配置节候选（`CompletionView[str]`；完整集合，无 cursor/limit）。"""
        with _mapped():
            rows = tuple(self._service._runtime(
                handle, method="config.sections").config_sections(
                target=str(target)))
            return CompletionView(items=rows, mode="complete")

    def keys(self, handle: SessionHandle | SessionReadHandle, *,
             target: str = "deeparche") -> CompletionView[str]:
        """配置键候选（`CompletionView[str]`；完整集合，无 cursor/limit）。"""
        with _mapped():
            rows = tuple(self._service._runtime(
                handle, method="config.keys").config_keys(
                target=str(target)))
            return CompletionView(items=rows, mode="complete")

    def set(self, handle: SessionHandle, key: str, value: Any, *,
            target: str = "deeparche") -> dict:
        with _mapped():
            return dict(self._service._runtime(
                handle, on_read_only="mutation", method="config.set").config_set(
                str(key), value, target=str(target)))

    def unset(self, handle: SessionHandle, key: str, *,
              target: str = "deeparche") -> dict:
        with _mapped():
            return dict(self._service._runtime(
                handle, on_read_only="mutation", method="config.unset").config_unset(
                str(key), target=str(target)))

    def backups(self, handle: SessionHandle | SessionReadHandle, *,
                limit: int = CONFIG_BACKUPS_DEFAULT_LIMIT,
                cursor: str | None = None,
                target: str = "deeparche",
                ) -> PageResult[dict, EntityPageMeta]:
        with _mapped():
            page = self._service._runtime(
                handle, method="config.backups").config_backups(
                target=str(target), limit=limit, cursor=cursor)
            return _entity_page(
                (dict(row) for row in (page.get("items") or ())),
                has_more=page.get("has_more"),
                next_cursor=_keyset_cursor(
                    page.get("next_cursor"), "backward"))

    def restore(self, handle: SessionHandle, name: str, *,
                target: str = "deeparche") -> dict:
        with _mapped():
            return dict(self._service._runtime(
                handle, on_read_only="mutation", method="config.restore").config_restore(
                str(name), target=str(target)))


class _CostAPI:
    """成本摘要/报告（事件投影单源；不建第二账本）。"""

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def summary(self, handle: SessionHandle | SessionReadHandle,
                context_window: int | None = None) -> str:
        with _mapped():
            return str(self._service._runtime(
                handle, method="cost.summary").cost_summary(
                context_window=context_window))

    def full(self, handle: SessionHandle | SessionReadHandle,
             context_window: int | None = None) -> str:
        with _mapped():
            return str(self._service._runtime(
                handle, method="cost.full").cost_full(
                context_window=context_window))

    def report(self, handle: SessionHandle | SessionReadHandle, *,
               include_turn_rows: bool = False,
               verify: bool = False) -> CostReportInfo:
        with _mapped():
            return self._service._runtime(
                handle, method="cost.report").cost_report(
                include_turn_rows=include_turn_rows, verify=verify)

    def turns(self, handle: SessionHandle | SessionReadHandle, *,
              limit: int = 50,
              before_turn_id: str | None = None,
              owner: str = "main",
              ) -> PageResult[TurnCostInfo, CostPageMeta]:
        """派生账本轮次页（`PageResult` + `CostPageMeta`；不建第二账本）。"""
        with _mapped():
            return self._service._runtime(
                handle, method="cost.turns").cost_turns(
                limit=limit, before_turn_id=before_turn_id, owner=owner)

    def steps(self, handle: SessionHandle | SessionReadHandle, *,
              turn_id: str | None = None,
              before_step_id: str | None = None,
              limit: int = 50, owner: str = "main",
              event_id: str | None = None,
              step_id: str | None = None,
              ) -> PageResult[TurnCostInfo, CostPageMeta]:
        """step 成本只读投影（与 `ProductRuntime.cost_steps` 同源同结果）。

        `event_id`/`step_id` 走当前 Context 热窗口单事件查询；`turn_id`/
        无 event 参数保持事件页分页。
        """
        with _mapped():
            return self._service._runtime(
                handle, method="cost.steps").cost_steps(
                limit=limit, turn_id=turn_id,
                before_step_id=before_step_id, owner=owner,
                event_id=event_id, step_id=step_id)


class _InputHistoryAPI:
    """工作区输入历史（不进入 EventLog/模型上下文；API 不暴露文件路径）。

    已有硬上限：`[display].input_history_max`（默认 200 条）与
    `input_history_max_bytes`（默认 1MB）；非无界集合，保持 limit 读取，
    不做 cursor 分页。
    """

    def __init__(self, service: HarnessService) -> None:
        self._service = service

    def list(self, handle: SessionHandle | SessionReadHandle, *,
             limit: int | None = None) -> BoundedView[str]:
        """工作区输入历史（`BoundedView[str]`；硬上限内完整集合，不分页）。

        `bound` = `[display].input_history_max`（默认 200 条）单源；`limit`
        只取最近 N 条（`complete=False`），不引入 cursor/PageResult。
        """
        with _mapped():
            runtime = self._service._runtime(
                handle, method="input_history.list")
            full = tuple(runtime.input_history())
            bound = int(runtime.input_history_bound)
            if limit is None:
                items = full
            else:
                if isinstance(limit, bool) or not isinstance(limit, int) \
                        or limit < 0:
                    raise HarnessError(
                        "invalid_argument",
                        "limit 必须是 >= 0 的整数或 None，"
                        f"收到 {limit!r}")
                items = full[-limit:] if limit else ()
            return BoundedView(
                items=tuple(items),
                total=len(full),
                complete=len(items) == len(full),
                bound=bound)

    def record(self, handle: SessionHandle, text: str) -> None:
        with _mapped():
            self._service._runtime(
                handle, on_read_only="mutation",
                method="input_history.record").record_input_history(str(text))

    def clear(self, handle: SessionHandle) -> None:
        with _mapped():
            self._service._runtime(
                handle, on_read_only="mutation",
                method="input_history.clear").clear_input_history()