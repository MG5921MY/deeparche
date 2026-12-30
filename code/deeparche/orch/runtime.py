"""
编排运行时（A′4 2026-09-12——底座卓越核心）。

定位：会话绑定的一等公民——把"组件 + 会话 + 存储 + 消息日志 + 参数 +
成本"收进单一对象。打开（新建/载入恢复**单源**）→ run（默认无头消费者 +
run_turn 落盘）→ 多轮/续接同一入口。

背景（安装评估发现）：此前每个消费方各自维护 8 个引用（components/
session/session_mgr/current_session_id/messages_log/cost_tracker/context/
checkpoint），resume 是四步手工配方（session_id/system/checkpoint/cost）——
CLI/门面/示例重复实现，漏一步即状态漂移。

平台零约定：存储（SessionStore）与工作目录由调用方显式传入——本模块
不发现任何路径/配置。产品语义（快照/回退永久化回退等）经构造参数注入：
`snapshot`（(checkpoint, last_seq) 回调）与 `revert_finalize`（产品 revert）。

用法（无头——仅平台）：
    rt = SessionRuntime.open(components, store)               # 新会话
    rt.run("你好")                                            # 一轮（自动落盘）
    rt = SessionRuntime.open(components2, store, session_id)  # 续接（单源恢复）
    rt.run("继续")

    # 一行版（打开 + 一轮）：
    result = run_agent_once("你好", components=components, session_mgr=store)
"""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable

from deeparche.core.compaction import (
    DEFAULT_FORCE_RATIO,
    DEFAULT_HARD_RATIO,
    DEFAULT_SOFT_RATIO,
    DEFAULT_TAIL_TOKENS,
)
from deeparche.orch.turn import TurnResult, run_turn

# run_turn 的 args 默认（消费方未提供时——display/compaction 相关字段兜底；
# 产品装配会传入完整 args）。
# A2⑦（2026-10-16）：压缩四项**引用单源** `core.compaction.DEFAULT_*`——此前
# 本处自带 0.5/0.8/0.9/16384 字面量（与 `CompactionPolicy` 的默认两份）。
_DEFAULT_TURN_ARGS = dict(
    max_turns=0, compact_soft=DEFAULT_SOFT_RATIO, compact_hard=DEFAULT_HARD_RATIO,
    compact_force=DEFAULT_FORCE_RATIO,
    compact_tail=DEFAULT_TAIL_TOKENS, auto_title=False, verbose=False,
    thinking=True,
    thinking_effort=None,
)


def default_consume(loop: Any, user_input: str, media_parts: Any,
                    subagent_mgr: Any, cost_tracker: Any, messages_log: Any,
                    *, on_confirm: Callable[[Any], str] | None = None,
                    on_event: Callable[[Any], None] | None = None
                    ) -> tuple[str, list, str]:
    """官方无头消费者（A′4）：StreamSession 规范化 + 审批/事件回调。

    - 成本记账由内核 usage_sink 自动完成（A′2）——此处不做
    - on_confirm(event) -> "approve"|"deny"|"remember"（None = 不干预：
      loop 对审批请求走安全默认拒绝）
    - on_event(DisplayEvent) -> None（展示/日志用——可选）

    Returns:
        (final_content, tool_messages, reasoning_text)——run_turn 消费契约
    """
    from deeparche.orch.service import TYPE_CONFIRM_REQUEST, StreamSession

    ss = StreamSession(loop, user_input, media_parts=media_parts,
                       subagent_mgr=subagent_mgr,
                       messages_log=messages_log)
    for ev in ss:
        if ev.type == TYPE_CONFIRM_REQUEST and on_confirm is not None:
            try:
                decision = on_confirm(ev)
            except Exception:
                decision = "deny"
            loop.resolve_confirm(
                decision if decision in ("approve", "deny", "remember")
                else "deny")
        if on_event is not None:
            on_event(ev)
    # 落盘终稿 = 末轮正文（2026-09-14——与 CLI consume 同语义；跨轮叙述
    # 已挂 tool_call 条目——StreamSession.last_round_content）
    return (ss.last_round_content or ss.final_content or "",
            ss.log.to_list(), ss.reasoning_text)


def _bind_consumer(on_confirm: Callable[[Any], str] | None,
                   on_event: Callable[[Any], None] | None) -> Callable:
    """把回调绑进 run_turn 的 consume 契约（位置参数六元组）。"""
    def consume(loop, user_input, media_parts, subagent_mgr, cost_tracker,
                messages_log):
        return default_consume(loop, user_input, media_parts, subagent_mgr,
                               cost_tracker, messages_log,
                               on_confirm=on_confirm, on_event=on_event)
    return consume


class TurnCoordinator:
    """同一 session 串行执行一轮；interrupt 取消并等待 close_turn 完成。

    只借 Kilo SessionRunCoordinator 的生命周期语义：per-session 串行、
    中断等待 cleanup、不同 session 并行。不替代 InputQueue/审批通道。
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._slots: dict[Any, dict] = {}

    def _slot(self, key: Any) -> dict:
        with self._guard:
            slot = self._slots.get(key)
            if slot is None:
                slot = {
                    "lock": threading.Lock(),
                    "cond": threading.Condition(threading.Lock()),
                    "active": False,
                    "cancel": None,
                }
                self._slots[key] = slot
            return slot

    @contextmanager
    def run(self, key: Any, *, cancel=None):
        """同一 key 互斥执行；不同 key 不共享锁。"""
        slot = self._slot(key)
        with slot["lock"]:
            with slot["cond"]:
                slot["active"] = True
                slot["cancel"] = cancel
                slot["cond"].notify_all()
            try:
                yield
            finally:
                with slot["cond"]:
                    slot["active"] = False
                    slot["cancel"] = None
                    slot["cond"].notify_all()

    def interrupt(self, key: Any, *, timeout: float | None = None) -> bool:
        """取消当前 turn 并等待 cleanup（close_turn 完成）后返回。"""
        slot = self._slot(key)
        with slot["cond"]:
            if not slot["active"]:
                return False
            cancel = slot["cancel"]
            if callable(cancel):
                try:
                    cancel()
                except Exception:  # noqa: BLE001 —— 中断失败仍等待可观察状态
                    pass
            while slot["active"]:
                if not slot["cond"].wait(timeout=timeout):
                    return False
            return True


DEFAULT_TURN_COORDINATOR = TurnCoordinator()


class SessionRuntime:
    """会话运行时：绑定组件/会话/存储/消息日志/参数/成本（单一对象）。

    线程/并发：同一实例不并发调用 run（顺序多轮）。多实例（各自 store
    或不同 session_id）互不影响——存储线程安全由 SessionStore 决定。
    """

    def __init__(self, components: Any, session_mgr: Any, *,
                 session_id: str | None = None,
                 messages_log: list[dict] | None = None,
                 args: Any = None,
                 snapshot: Callable[[dict, int], None] | None = None,
                 snapshot_begin: Callable[[dict, int], None] | None = None,
                 revert_finalize: Callable[[dict], bool] | None = None,
                 subagent_mgr: Any = None,
                 approval_rebind: Callable[[Any, Any, Any, Any, str], None] | None = None,
                 owner_id: str | None = None) -> None:
        self.components = components
        self.session = components.session
        #: 活根运行实例 root owner（会话写租约归属；跨 run/resume 同一枚）。
        self.root_owner = (str(owner_id or "").strip()
                           or f"root-{uuid.uuid4().hex}")
        # Phase A：存储读取协议只有窗口/显式 UNBOUNDED——旧存储缺接口
        # 必须 fail-visible；不 fallback 到 recover/load（零兼容）。
        for _name in ("load_window", "recover_window"):
            if not callable(getattr(session_mgr, _name, None)):
                raise TypeError(
                    f"SessionStore 必须实现 {_name}(session_id)；"
                    "旧存储不支持 recover/load 回退")
        self.session_mgr = session_mgr
        self.session_id = session_id or components.session.session_id
        # 消息日志：传入列表保持引用（调用方与运行时同步观察）；None = 新建
        self.messages_log: list[dict] = (
            messages_log if messages_log is not None else [])
        self.args = args or SimpleNamespace(**_DEFAULT_TURN_ARGS)
        # 产品语义注入点（平台默认 None——零约定）
        self.snapshot = snapshot
        self.snapshot_begin = snapshot_begin
        self.revert_finalize = revert_finalize
        self.subagent_mgr = subagent_mgr
        # M1.2d：resume 重建后由产品层注入的新 approval port 重绑；
        # 平台不 import product service（回调）。
        self.approval_rebind = approval_rebind
        #: RES-089：本运行时的 writable OS 租约（None = 低层/内存运行时）。
        self.writer_lease: Any = None

    @classmethod
    def open(cls, components: Any, session_mgr: Any,
             session_id: str | None = None, *,
             args: Any = None,
             include_cost: bool = True,
             snapshot: Callable[[dict, int], None] | None = None,
             snapshot_begin: Callable[[dict, int], None] | None = None,
             revert_finalize: Callable[[dict], bool] | None = None,
             subagent_mgr: Any = None,
             approval_rebind: Callable[[Any, Any, Any, Any, str], None] | None = None,
             on_loaded: Callable[[dict], None] | None = None,
             owner_id: str | None = None) -> "SessionRuntime":
        """打开运行时：无 session_id → 新会话；有 → 载入并恢复（单源配方）。

        Args:
            components: build_agent/assemble_session 产物
            session_mgr: SessionStore（显式——平台零约定）
            session_id: 续接会话 id（None = 新建）
            include_cost: 是否恢复历史成本（False = 仅 token 历史不恢复）
            snapshot/revert_finalize/subagent_mgr: 产品/展示注入点（可选）
            approval_rebind: resume 重建后的 approval port 重绑回调（M1.2d；
                (old_context, old_loop, context, loop, session_id)）
            on_loaded: 载入后、恢复配方执行前的可选钩子（2026-09-14——平台
                零约定扩展点）：调用方可按已加载数据调整**组件状态**（如
                产品语义恢复：LLM 设置/预设身份视图——须在 rebuild_core
                之前生效）；抛异常 = 中止打开

        Raises:
            ValueError: session_id 指定但会话不存在
        """
        rt = cls(components, session_mgr, session_id=session_id, args=args,
                 snapshot=snapshot, snapshot_begin=snapshot_begin,
                 revert_finalize=revert_finalize,
                 subagent_mgr=subagent_mgr,
                 approval_rebind=approval_rebind, owner_id=owner_id)
        if session_id:
            # Phase A：生产 resume 唯一入口 = recover_window（repair 流式
            # 扫描后 load_window）；缺接口 fail-visible，不 fallback。
            _recover = getattr(session_mgr, "recover_window", None)
            if not callable(_recover):
                raise TypeError(
                    "SessionStore 必须实现 recover_window(session_id)；"
                    "旧存储不支持 recover/load 回退")
            # RES-089：writable 必须先 acquire（失败 session busy），
            # acquire 之后才读取/修复 events/checkpoint——禁止复用 acquire
            # 前的缓存状态。
            lease = None
            acquired_here = False
            acquire = getattr(session_mgr, "acquire_writer", None)
            if callable(acquire):
                held = getattr(session_mgr, "writer_lease", None)
                already = (held(session_id) is not None
                           if callable(held) else False)
                lease = acquire(session_id, rt.root_owner)
                acquired_here = not already
            try:
                loaded = _recover(session_id)
                if loaded is None:
                    raise ValueError(f"会话不存在: {session_id}")
                # Phase B：事件是唯一真源；messages_log 由 transcript 派生
                # （产品 after_turn / 调用方刷新），恢复不再读 WAL/messages。
                rt.messages_log = []
                if on_loaded is not None:
                    on_loaded(loaded)
                rt.writer_lease = lease
                rt._restore(loaded, include_cost=include_cost, lease=lease)
            except BaseException:
                if lease is not None and acquired_here:
                    release = getattr(session_mgr, "release_writer", None)
                    if callable(release):
                        release(session_id, rt.root_owner)
                raise
        return rt

    def _restore(self, loaded: dict, *, include_cost: bool = True,
                 lease: Any = None) -> None:
        """恢复配方单源（A′4）：会话状态同步 + rebuild_core + 成本恢复。

        - session_id / system_message / checkpoint 同步
        - rebuild_core（循环行为配置复制——含 usage_sink，记账不丢）
        - 成本**原地**恢复（restore_from——保持 tracker 实例身份，
          loop sink 闭包引用不失效）
        """
        from deeparche.orch.resume import rebuild_core
        self.session.session_id = self.session_id
        self.session.checkpoint.update(loaded.get("checkpoint") or {})
        from deeparche.orch.transcript import (
            turn_dicts, visible_count)
        transcript = list(loaded.get("transcript") or [])
        old_context = self.components.context
        old_loop = self.components.loop
        _old_journal = (getattr(old_context, "event_journal", None)
                        if old_context is not None else None)
        context, loop = rebuild_core(
            loaded, transcript, visible_count(transcript),
            loop=old_loop, tools=self.components.tools,
            require_spec=True, lease=lease, owner_id=self.root_owner,
            session_store=self.session_mgr)
        # 0.45.8 单 owner：Session 只读投影从 Context/M 规格同步（唯一写路径
        # 的投影回调之外，恢复入口也只经此绑定）。
        if context.spec is not None:
            self.session._bind_system_spec(context.spec)
        # 0.46：产品工作区上下文快照刷新（鸭子类型回调；平台不 import 产品）
        _ws = getattr(self.components, "workspace_context", None)
        if _ws is not None and hasattr(_ws, "refresh"):
            try:
                _ws.refresh(context, self.session.checkpoint)
            except Exception as exc:  # noqa: BLE001
                import warnings
                warnings.warn(
                    f"[workspace] resume 快照刷新失败（跳过）: {exc}",
                    RuntimeWarning, stacklevel=2)
        self.components.context, self.components.loop = context, loop
        _new_journal = getattr(context, "event_journal", None)
        if (_old_journal is not None and _new_journal is not None
                and _old_journal is not _new_journal):
            try:
                _old_journal.close()
            except Exception as exc:  # noqa: BLE001
                import warnings
                warnings.warn(f"[resume] 旧 journal close 失败: {exc}",
                              RuntimeWarning, stacklevel=2)
        # M1.2d：resume 的新 context/loop 必须由产品层绑定新 approval port；
        # 平台只回调，不 import product。
        if self.approval_rebind is not None:
            self.approval_rebind(
                old_context, old_loop, context, loop, self.session_id)
        self.messages_log[:] = turn_dicts(transcript)
        from deeparche.llm.pricing import is_current_cost_schema
        _cost_data = loaded.get("cost_data")
        if include_cost and isinstance(_cost_data, dict) \
                and is_current_cost_schema(_cost_data.get("schema")):
            self.components.cost_tracker.restore_from(_cost_data)

    def run(self, task: str, *, on_confirm: Callable[[Any], str] | None = None,
            on_event: Callable[[Any], None] | None = None,
            emit: Callable[[str, str], None] | None = None,
            title_prompt: str | None = None,
            media_parts: list | None = None,
            user_ts: str | None = None,
            user_extra: dict | None = None,
            queue_wait_ms: int | None = None) -> TurnResult:
        """一轮完整回合（同一 session 串行；interrupt 等 cleanup）。

        T4（PLAN-000454）：`queue_wait_ms` 由产品 InputQueue 用单调时钟计算后
        传入（None = unknown）；本层只透传给 run_turn，不反向依赖队列。
        """
        key = (id(self.session_mgr), str(self.session_id or ""))
        cancel = getattr(self.components.loop, "cancel", None)
        with DEFAULT_TURN_COORDINATOR.run(key, cancel=cancel):
            return self._run_locked(
                task, on_confirm=on_confirm, on_event=on_event, emit=emit,
                title_prompt=title_prompt, media_parts=media_parts,
                user_ts=user_ts, user_extra=user_extra,
                queue_wait_ms=queue_wait_ms)

    def interrupt(self, *, timeout: float | None = None) -> bool:
        """取消当前 turn，等待 close_turn/cleanup 完成。"""
        key = (id(self.session_mgr), str(self.session_id or ""))
        return DEFAULT_TURN_COORDINATOR.interrupt(key, timeout=timeout)

    def _run_locked(self, task: str, *, on_confirm: Callable[[Any], str] | None = None,
            on_event: Callable[[Any], None] | None = None,
            emit: Callable[[str, str], None] | None = None,
            title_prompt: str | None = None,
            media_parts: list | None = None,
            user_ts: str | None = None,
            user_extra: dict | None = None,
            queue_wait_ms: int | None = None) -> TurnResult:
        """一轮完整回合（消费 + 落盘）——多轮重复调用同一实例即可。

        Args:
            task: 用户输入（已含文件上下文注入的完整输入）
            on_confirm: 审批回调（None = loop 安全默认拒绝）
            on_event: 展示/日志事件回调（可选）
            emit: 反馈回调 (text, level)
            title_prompt: 标题生成提示词（None = 内置默认；auto_title 控制）
            media_parts: 媒体附件（可选）
            user_ts: user 消息 ts（0.26.1——发送/入队时刻；None = run_turn 收到时刻）
    user_extra: user 消息附加键（展示层扩展位——如 images；平台零约定）
            queue_wait_ms: 入队等待毫秒（产品单调时钟计算；None = unknown）

        Returns:
            TurnResult（final_content/reasoning_text/tool_msgs/cancelled/dropped）
        """
        result = run_turn(
            loop=self.components.loop, user_input=task,
            messages_log=self.messages_log, session=self.session,
            session_mgr=self.session_mgr, current_session_id=self.session_id,
            components=self.components,
            cost_tracker=self.components.cost_tracker,
            args=self.args, consume=_bind_consumer(on_confirm, on_event),
            media_parts=media_parts, user_ts=user_ts,
        user_extra=user_extra, emit=emit, title_prompt=title_prompt,
            context=self.components.context, subagent_mgr=self.subagent_mgr,
            snapshot=self.snapshot, snapshot_begin=self.snapshot_begin,
            revert_finalize=self.revert_finalize,
            queue_wait_ms=queue_wait_ms, owner_id=self.root_owner)
        # 平台层展示缓存：事件直投的展示投影（T3——压缩前历史不折叠）。
        # 产品 after_turn 会再刷新为含 command/internal 的完整展示流。
        # 只投影当前 ContextManager.events（有界窗口或显式 UNBOUNDED）；
        # 不读 journal/loaded 全量（旧页走 history_page）。
        try:
            from deeparche.orch.transcript import DisplayProjector
            from deeparche.orch.transcript import turn_dicts
            _ctx = self.components.context
            self.messages_log[:] = turn_dicts(
                DisplayProjector.project(_ctx.events))
        except Exception:  # noqa: BLE001 —— 展示缓存失败不影响回合
            pass
        return result


def run_agent_once(task: str, *, components: Any, session_mgr: Any,
                   session_id: str | None = None, args: Any = None,
                   on_confirm: Callable[[Any], str] | None = None,
                   on_event: Callable[[Any], None] | None = None,
                   emit: Callable[[str, str], None] | None = None,
                   title_prompt: str | None = None,
                   media_parts: list | None = None,
                   subagent_mgr: Any = None,
                   snapshot: Callable[[dict, int], None] | None = None,
                   snapshot_begin: Callable[[dict, int], None] | None = None,
                   revert_finalize: Callable[[dict], bool] | None = None,
                   user_ts: str | None = None,
                   owner_id: str | None = None
                   ) -> TurnResult:
    """无头一行版：打开（新建/续接）+ 一轮（装配→运行→落盘→成本）。

    与 SessionRuntime.open + run 等价；需要多轮时直接用 SessionRuntime。
    """
    rt = SessionRuntime.open(
        components, session_mgr, session_id, args=args, snapshot=snapshot,
        snapshot_begin=snapshot_begin,
        revert_finalize=revert_finalize, subagent_mgr=subagent_mgr,
        owner_id=owner_id)
    return rt.run(task, on_confirm=on_confirm, on_event=on_event, emit=emit,
                  title_prompt=title_prompt, media_parts=media_parts,
                  user_ts=user_ts)
