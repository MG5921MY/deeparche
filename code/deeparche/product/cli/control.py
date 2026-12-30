"""CLI 控制面：唯一依赖 `deeparche.product.harness` 的会话/回合/命令适配。

CLI 不再直接持有 ProductRuntime / CommandContext / session_mgr / workspaces /
EventLog / FileApprovalBus：启动、工作区信任、新会话、恢复、关闭、turn 流、
命令分发、启动/能力投影、事件/队列/审批/配置/成本/输入历史全部经
`HarnessService` 公共面（T4.1 契约）。

本模块只做**组合与句柄采用**，不复制 turn/queue/command/approval 业务。
"""

from __future__ import annotations

import threading
from typing import Any

from deeparche.product.harness import (
    APPROVAL_LIST_DEFAULT_LIMIT,
    APPROVAL_LIST_MAX_LIMIT,
    QUEUE_LIST_DEFAULT_LIMIT,
    QUEUE_LIST_MAX_LIMIT,
    SESSION_LIST_DEFAULT_LIMIT,
    SESSION_LIST_MAX_LIMIT,
    WORKSPACE_LIST_DEFAULT_LIMIT,
    BoundedView,
    HarnessError,
    HarnessService,
    SessionHandle,
    SessionRef,
)

__all__ = ["CliControl"]


def _next_cursor(page: Any) -> Any:
    """PageResult 的 typed next_cursor → 下一次请求使用的边界值。"""
    cursor = page.page.next_cursor
    return None if cursor is None else cursor.value


class CliControl:
    """CLI 会话控制面（一个 CLI 进程一个活动句柄）。"""

    def __init__(self, work_dir: str, *, owner_id: str = "cli") -> None:
        self.service = HarnessService(work_dir)
        self.work_dir = str(self.service.work_dir)
        self.owner_id = str(owner_id or "cli")
        self.handle: SessionHandle | None = None
        self._cancel_event = threading.Event()

    # ---- 生命周期 -------------------------------------------------

    def trust(self, path: str | None = None) -> Any:
        return self.service.workspace.trust(path)

    def startup_trust(self, path: str | None = None, *, interactive: bool,
                      allow_flag: bool = False, confirm: Any = None) -> Any:
        """启动信任决策（只转发 Harness `workspace.startup_trust` 单源）。

        CLI 不 import `TrustDecision`/`workspaces` 私有面；`y` 的写登记
        语义由 canonical 决策入口负责。
        """
        return self.service.workspace.startup_trust(
            path, interactive=interactive,
            allow_flag=allow_flag, confirm=confirm)

    def start(self) -> SessionHandle:
        self.handle = self.service.session.create(
            self.work_dir, owner_id=self.owner_id)
        return self.handle

    def adopt(self, handle: SessionHandle) -> SessionHandle:
        self.handle = handle
        # `/cd`、`/workspace use`、resume 后工作区基准以新句柄为真源。
        _wd = str(getattr(handle.session_ref, "work_dir", "") or "")
        if _wd:
            self.work_dir = _wd
        return handle

    def close(self) -> None:
        if self.handle is None:
            return
        try:
            self.service.session.close(self.handle)
        except HarnessError:
            pass
        finally:
            self.handle = None

    @property
    def session_id(self) -> str:
        return (str(self.handle.session_ref.session_id)
                if self.handle is not None else "")

    def require_handle(self) -> SessionHandle:
        if self.handle is None:
            raise HarnessError("session_not_open", "CLI 尚未打开会话")
        return self.handle

    # ---- 启动/能力/事件/队列/审批/成本/历史 -----------------------

    def startup(self) -> Any:
        return self.service.startup(self.require_handle())

    def capabilities(self) -> Any:
        return self.service.capabilities(self.require_handle())

    def event_since(self, cursor: int, *, limit: int | None = None) -> Any:
        return self.service.event.since(self.require_handle(), cursor, limit)

    def event_history(self, *, limit: int = 20) -> Any:
        """交互页（limit = InteractionUnit 数，默认 20，范围 1..100）。"""
        return self.service.event.history(self.require_handle(), limit=limit)

    def event_detail(self, *, event_id: str) -> Any:
        """按 event_id 读取完整原始事件（Harness `event.detail` 单源）。"""
        return self.service.event.detail(
            self.require_handle(), event_id=event_id)

    def event_targets(self, *, limit: int = 100,
                      before_seq: int | None = None) -> Any:
        """fork/revert event 目标分页（经 harness 单源；纯只读）。

        `limit` 正数且 <=500（默认 100）；`limit<=0`/超大 fail-visible。
        返回 `PageResult[TargetRow, EntityPageMeta]`。
        """
        return self.service.event.targets(
            self.require_handle(), limit=limit, before_seq=before_seq)

    def queue_page(self, *, limit: int = QUEUE_LIST_DEFAULT_LIMIT,
                   cursor: str | None = None) -> Any:
        """队列首页/指定游标页（Harness `queue.list` 单源，默认有界 50）。"""
        return self.service.queue.list(
            self.require_handle(), limit=limit, cursor=cursor)

    def iter_queue_items(
            self, *, limit: int = QUEUE_LIST_MAX_LIMIT):
        """内部消费者显式逐页遍历 pending 条目（非无界隐式返回）。"""
        cursor: str | None = None
        while True:
            page = self.queue_page(limit=limit, cursor=cursor)
            yield from page.items
            if not page.page.has_more:
                break
            cursor = _next_cursor(page)

    def queue_remove(self, item_id: str) -> bool:
        return self.service.queue.remove(self.require_handle(), item_id)

    def approval_page(self,
                      *, limit: int = APPROVAL_LIST_DEFAULT_LIMIT,
                      cursor: str | None = None) -> Any:
        """审批待决首页/指定游标页（Harness `approval.list` 单源）。"""
        return self.service.approval.list(
            self.require_handle(), limit=limit, cursor=cursor)

    def iter_approvals(
            self, *, limit: int = APPROVAL_LIST_MAX_LIMIT):
        """内部消费者显式逐页遍历待决审批（非无界隐式返回）。"""
        cursor: str | None = None
        while True:
            page = self.approval_page(limit=limit, cursor=cursor)
            yield from page.items
            if not page.page.has_more:
                break
            cursor = _next_cursor(page)

    def cost_summary(self, *, context_window: int | None = None) -> str:
        return self.service.cost.summary(
            self.require_handle(), context_window=context_window)

    def input_history_list(
            self, *, limit: int | None = None) -> BoundedView[str]:
        return self.service.input_history.list(
            self.require_handle(), limit=limit)

    def input_history_record(self, text: str) -> None:
        self.service.input_history.record(self.require_handle(), str(text))

    def session_page(self, *, view: str = "all",
                     limit: int = SESSION_LIST_DEFAULT_LIMIT,
                     cursor: str | None = None) -> Any:
        """第一页/指定游标页（公开 `session.list` 单源，默认有界 50）。"""
        return self.service.session.list(
            self.work_dir, view=view, limit=limit, cursor=cursor)

    def iter_sessions(self, *, view: str = "all",
                      limit: int = SESSION_LIST_MAX_LIMIT):
        """内部消费者（补全/落盘判定）显式逐页遍历（非无界隐式返回）。"""
        cursor: str | None = None
        while True:
            page = self.session_page(view=view, limit=limit, cursor=cursor)
            yield from page.items
            if not page.page.has_more:
                break
            cursor = _next_cursor(page)

    def sessions(self, *, view: str = "all",
                 limit: int = SESSION_LIST_DEFAULT_LIMIT,
                 cursor: str | None = None) -> tuple[Any, ...]:
        page = self.session_page(view=view, limit=limit, cursor=cursor)
        return tuple(page.items)

    def workspace_page(self, *, limit: int = WORKSPACE_LIST_DEFAULT_LIMIT,
                       cursor: str | None = None,
                       include_session_count: bool = False) -> Any:
        return self.service.workspace.list(
            limit=limit, cursor=cursor,
            include_session_count=include_session_count)

    def workspaces(self, *, limit: int = WORKSPACE_LIST_DEFAULT_LIMIT,
                   cursor: str | None = None) -> tuple[Any, ...]:
        page = self.workspace_page(limit=limit, cursor=cursor)
        return tuple(page.items)

    # ---- 回合/命令 ------------------------------------------------

    def turn_stream(self, text: str, *, media_parts: list | None = None,
                    on_approval: Any = None,
                    user_ts: str | None = None,
                    emit: Any = None,
                    notice: Any = None,
                    source: str = "cli") -> Any:
        """回合流（source 默认 `"cli"`——旧 CLI 行为；续跑回合传
        `"continuation"`，运行时据此区分用户活动/节奏）。

        `notice`：即时展示回调（节奏提示 `⏱ …` 在 interval 睡眠**之前**
        下发——`emit` 供回合边界行，可能延迟到回合收尾）。
        """
        self._cancel_event.clear()
        return self.service.turn.stream(
            self.require_handle(), str(text),
            media_parts=media_parts,
            on_approval=on_approval,
            user_ts=user_ts,
            emit=emit,
            notice=notice,
            source=source)

    def user_activity(self, *, reason: str = "") -> tuple[str, ...]:
        """B7：告知续跑来源"用户有新输入/命令"（来源自持暂停动作）。"""
        return self.service.turn.user_activity(
            self.require_handle(), reason=reason)

    def boundary(self) -> tuple[tuple[str, str], ...]:
        """空闲期回合边界 drain（幂等——无待收内容即空）。"""
        return self.service.turn.boundary(self.require_handle())

    def cancel(self) -> None:
        if self.handle is None:
            return
        self._cancel_event.set()
        try:
            self.service.turn.cancel(self.handle)
        except HarnessError:
            pass

    def turn_driver_state(self) -> str | None:
        """当前 driver 可见状态（None/running/retiring；只读投影）。"""
        if self.handle is None:
            return None
        try:
            status = self.service.turn.status(self.handle)
        except HarnessError:
            return None
        driver = getattr(status, "driver", None)
        if not driver:
            return None
        return str(driver.get("state") or "") or None

    def wait_turn_settled(self, timeout: float | None = None) -> bool:
        """等待当前 driver lease settle（Condition 唤醒，不忙等）。"""
        if self.handle is None:
            return True
        try:
            return bool(self.service.turn.wait_settled(
                self.handle, timeout=timeout))
        except HarnessError:
            return False

    def command(self, text: str, *, emit: Any = None, confirm: Any = None,
                select: Any = None, render_history: Any = None) -> Any:
        """执行命令；命令改变会话时采用 new_handle（旧句柄失效）。"""
        outcome = self.service.command.execute(
            self.require_handle(), str(text),
            emit=emit, confirm=confirm, select=select,
            render_history=render_history)
        if outcome.new_handle is not None:
            self.adopt(outcome.new_handle)
        return outcome

    def candidates(self, text: str, cursor: int | None = None) -> dict:
        return self.service.command.candidates(
            self.require_handle(), str(text), cursor=cursor)
