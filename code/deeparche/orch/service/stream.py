"""
统一流式消费器（2026-08-05——api 层：core.run_stream 原始事件 → 展示就绪事件；
2026-08-26 拆分：纯事件转换器——回合业务迁 orch/stream.py）。

背景（职责消除）：CLI 的 _run_stream（main.py 910-1110）自行实现
EnvDetailsFilter 过滤、思考→正文转换、工具计时、消息收集、子代理成本
合并——TUI 的 _run_turn 又各自实现一遍（且缺过滤/计时）。统一到本模块
——CLI/TUI 共用同一消费循环。

职责边界（2026-08-26 拆分）：
- 本模块：规范化（过滤/收集/事件产出）——纯转换器
  （raw StreamEvent → DisplayEvent）——回合业务（context 同步/子代理
  收口）调用 orch/stream.py（api → orch 依赖方向正确）
- 展示层保留：spinner（CLI 特有）、渲染回调、审批交互（confirm_request
  决策回传——展示交互）、输入组装

工具耗时：由 AgentLoop 统一 execution 测量（`StreamEvent.duration_ms`），
本模块只透传——不再用 tool_call→tool_result 端到端 timer 冒充执行耗时。

缓存安全：本模块只消费运行期事件流——不触碰装配期 system/tools_description
（红线零影响）；context 过滤后回写经 orch/stream.sync_context_turn
（内存/落库一致——缓存红线的一致性来源）。
"""

from __future__ import annotations

from collections import deque
import threading
from typing import Any, Iterator

from deeparche.orch.service.events import (
    TYPE_COMPACTION,
    TYPE_CONFIRM_REQUEST,
    TYPE_DONE,
    TYPE_ERROR,
    TYPE_REASONING,
    TYPE_STEP_READY,
    TYPE_TEXT,
    TYPE_TOOL_CALL,
    TYPE_TOOL_RESULT,
    TYPE_TOOL_RESULT_REWRITE,
    TYPE_WARN,
    DisplayEvent,
)
from deeparche.orch.log import SessionLog
from deeparche.core.filters import EnvDetailsFilter
from deeparche.core.types import CANCELLED_MARKER

# 思考结束标记事件类型（单一权威定义于 events.py——2026-08-15 四层审计
# P2 迁入；此处 re-export 保持既有导入路径兼容）
from .events import TYPE_REASONING_END


# Phase 3 2026-10-21：展示转换注册表（消灭 _convert 的 if/elif 长链）。
DISPLAY_CONVERTER_REGISTRY: dict[str, Any] = {}


def register_display_converter(etype: str):
    def deco(fn):
        DISPLAY_CONVERTER_REGISTRY[etype] = fn
        return fn
    return deco


class TurnEventMailbox:
    """可取消事件邮箱：生产者 put、消费者 get 阻塞等待，取消立刻唤醒。

    - ``put(item)``：线程安全追加并唤醒消费者；已取消后丢弃（不积压）。
    - ``get()``：无事件时阻塞等待；取消后立即返回 ``None``（并非阻塞轮询）。
    - ``cancel()``：幂等置取消并唤醒；后续 ``get()`` 恒返回 ``None``。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._items: deque[Any] = deque()
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        with self._cond:
            return self._cancelled

    def put(self, item: Any) -> None:
        with self._cond:
            if self._cancelled:
                return
            self._items.append(item)
            self._cond.notify_all()

    def cancel(self) -> None:
        with self._cond:
            self._cancelled = True
            self._items.clear()
            self._cond.notify_all()

    def get(self) -> Any:
        with self._cond:
            while not self._items and not self._cancelled:
                self._cond.wait()
            if self._cancelled:
                return None
            return self._items.popleft()




class StreamSession:
    """一次流式消费会话（迭代产出 DisplayEvent + 收集消息日志）。

    用法（CLI/TUI 相同消费模式）：
        ss = StreamSession(loop, user_input, media_parts=...,
                           subagent_mgr=...)
        for ev in ss:
            renderer.on_event(ev)     # 展示层渲染（含审批决策回传）
        content = ss.final_content    # 最终正文
        log = ss.log                  # SessionLog（tool 消息已收集）

    事件产出顺序（规范化——与 CLI _run_stream 行为等价）：
        reasoning* → (reasoning_end, text*) | (reasoning_end, tool_call)
                  → tool_result* → done
    - 思考→正文/工具转换处产出 reasoning_end（对齐 CLI _flush_reasoning）
    - text 事件带 first_chunk 标记（首块 lstrip——对齐 CLI 语义）
    - 工具耗时 duration_ms 由 AgentLoop 统一提供（展示层零重复）
    """

    def __init__(self, loop: Any, user_input: str, *,
                 media_parts: list | None = None,
                 subagent_mgr: Any = None,
                 messages_log: list[dict] | None = None) -> None:
        """初始化。

        Args:
            loop: AgentLoop（run_stream 源）
            user_input: 用户输入（含文件上下文注入后的完整输入）
            media_parts: 媒体附件（可选）
            subagent_mgr: 子代理管理器（可选——结束收口 wait/cancel + 提醒——
            成本独立记账——不跨层汇总——2026-08-19）
            messages_log（2026-10-19 **顺序契约**）：会话存储流的**目标列表**。
            传入 ⇒ `self.log` 以它为**引用**（`SessionLog(entries=…)` 本就地
            扩展）⇒ 工具消息**产生即写**进存储流。**为什么必须**：压缩标记由
            展示层在**轮次进行中**即时写，而回合消息此前在**回合末**才写 ⇒
            存储流顺序 ≠ 时间顺序 ⇒ 标记落在消息流最前 ⇒ 压缩点表达不出来
            （`/sessions resume` 视图回弹，实测 32.2K → 100.0K）。None = 独立列表
            （向后形态——无存储流语义的调用方/测试）。

        记账（A′2 2026-09-12）：用量→成本由**内核 usage_sink** 自动完成
        （build_agent 注入 cost_tracker.add）——本层与消费方不再手工记账
        （此前"漏调 = 成本恒 0"的坑已根治）。
        """
        self._loop = loop
        self._user_input = user_input
        self._media_parts = media_parts
        self._subagent_mgr = subagent_mgr
        self._env_filter = EnvDetailsFilter()
        self._thinking = False               # 思考进行中（reasoning_end 判定）
        self._thinking_parts: list[str] = []  # 思考全文收集（assistant 消息）
        self._first_text_chunk = True
        # 产出结果（展示层消费后读取）
        # 消息日志（tool 消息——/revert 数据源）。传 messages_log ⇒ **写穿**
        # 到会话存储流（顺序契约——见 Args）
        self.log = SessionLog(messages_log)
        # 正文累积：final_content = 跨轮累积（展示/历史回显语义，保持既有契约）；
        # last_round_content = **末轮**过滤后正文（落盘终稿——2026-09-14：
        # 工具轮叙述已挂到 tool_call 条目，终稿只应含最后一条 LLM 消息文本，
        # 与实发 assistant 消息形状一致；见 append_tool_call content）
        self.final_content = ""              # 跨轮累积正文（展示语义）
        self.last_round_content = ""         # 末轮正文（落盘/返回语义）
        self._narrative_buf = ""             # 自上次 tool_call 以来的轮次文本
        self.reasoning_text = ""             # 思考全文（assistant 消息附带）
        self._raw_done_content: str | None = None  # done 原始 content（context 同步源）

    def __iter__(self) -> Iterator[DisplayEvent]:
        """消费 run_stream 并产出规范化事件（生成器——展示层渲染）。"""
        closing = False
        raw_iter = self._loop.run_stream(self._user_input, self._media_parts)
        try:
            for raw in raw_iter:
                for ev in self._convert(raw):
                    yield ev
        except GeneratorExit:
            # 消费者提前弃流（break/异常/GC——2026-09-14）：生成器关闭期
            # **禁止再 yield**（RuntimeError: generator ignored GeneratorExit）
            # ——标记后走 finally 的"仅簿记"分支
            closing = True
            raise
        except Exception as exc:
            # 内核异常——不掩盖（设计风格）：错误事件 + 反馈引导
            import traceback
            yield DisplayEvent(type=TYPE_ERROR,
                               delta=f"LLM error: {exc}\n{traceback.format_exc()}")
        finally:
            # S5（OUT-000244）：弃流必须显式关闭内层 run_stream——触发
            # AgentLoop turn finalizer 补写缺失 tool 结果；不得依赖 GC。
            if closing and hasattr(raw_iter, "close"):
                try:
                    raw_iter.close()
                except Exception:  # noqa: BLE001 —— 不掩盖弃流
                    pass
            # 思考全文定格（簿记——两条路径都做）
            self.reasoning_text = "".join(self._thinking_parts)
            # 回合业务（2026-08-26 迁 orch/stream.py——api → orch 方向）：
            # 内存 context 最后 assistant turn 同步（过滤后——落库/上下文一致）
            from deeparche.orch.stream import finish_subagents, sync_context_turn
            sync_context_turn(self._loop, self._raw_done_content)
            if closing:
                # 弃流收口（2026-09-14）：异常传播语义 = 不等待——子代理由
                # 退出清理（_cleanup_subagents）接管；此处只做簿记
                return
            # 过滤残留（CLI _run_stream 结束 flush 语义）
            flushed = self._env_filter.flush()
            if flushed:
                self.final_content += flushed
                # 末轮正文同步（残留属最后一轮文本——落盘终稿不漏字；
                # 取消轮除外：CANCELLED_MARKER 语义保持）
                if self.last_round_content != CANCELLED_MARKER:
                    self.last_round_content += flushed
                yield DisplayEvent(type=TYPE_TEXT, delta=flushed,
                                   first_chunk=False)
            # 回合结束统一收口（2026-08-18——子代理不空悬）：
            # 正常完成 → 等待活跃后台子代理回传；取消/LLM 错误 → 终止
            # 2026-08-19 阶段0：收口前活跃子智能体提醒事件（用户可见——
            # 默认等待——不空悬）
            for reminder in finish_subagents(self._subagent_mgr, self._loop,
                                             self.final_content):
                yield DisplayEvent(type=TYPE_TEXT, delta=reminder,
                                   first_chunk=False)

    # ---- 内部：原始事件 → 展示事件（0..N 个） ----

    def _convert(self, raw: Any) -> list[DisplayEvent]:
        """转换单个原始 StreamEvent（Phase 3：注册表路由，空列表 = 丢弃）。"""
        etype = getattr(raw, "type", "")
        fn = DISPLAY_CONVERTER_REGISTRY.get(etype)
        return fn(self, raw) if fn is not None else []
















    def _reasoning_end(self) -> DisplayEvent:
        """思考结束标记（重置状态——正文/工具转换语义）。"""
        self._thinking = False
        self._first_text_chunk = True
        return DisplayEvent(type=TYPE_REASONING_END)

# ---- 内置展示转换器（Phase 3 注册表；新增 etype 只注册不改中心分支）----


def _conv_error(session, raw: Any) -> list[DisplayEvent]:
    out: list[DisplayEvent] = []
    if session._thinking:
        out.append(session._reasoning_end())
    out.append(DisplayEvent(type=TYPE_ERROR, delta=getattr(raw, "delta", "") or ""))
    return out

def _conv_warn(session, raw: Any) -> list[DisplayEvent]:
    return [DisplayEvent(type=TYPE_WARN, delta=getattr(raw, "delta", "") or "",
                         extra=dict(getattr(raw, "extra", None) or {}))]

def _conv_usage(session, raw: Any) -> list[DisplayEvent]:
    return []


def _conv_step_ready(session, raw: Any) -> list[DisplayEvent]:
    """step_ready → DisplayEvent（G1-G3：显式引用字段；禁止返回 []）。

    raw 由 core/loop 在 assistant 事件 durable 后产出——extra 只含
    step_id/step_index/assistant_event_id/turn_id；usage 是该次 API 调用
    的单次口径（不是轮累计）。本转换器不做成本计算、不携带 pricing。
    """
    extra = dict(getattr(raw, "extra", None) or {})
    step_index = extra.get("step_index")
    return [DisplayEvent(
        type=TYPE_STEP_READY,
        usage=getattr(raw, "usage", None),
        step_id=str(extra.get("step_id") or ""),
        step_index=(int(step_index)
                    if isinstance(step_index, int)
                    and not isinstance(step_index, bool) else None),
        assistant_event_id=str(extra.get("assistant_event_id") or ""),
        turn_id=(str(extra["turn_id"]) if extra.get("turn_id") else None))]

def _live_turn_cost(session) -> Any:
    """从 context 最后一条带 usage 的 turn 事件投影 TurnCost（无则 None）。"""
    context = getattr(getattr(session, "_loop", None), "context", None)
    try:
        from deeparche.llm.pricing import TurnCost
        events = list(getattr(context, "events", ()) or ())
    except Exception:  # noqa: BLE001
        return None
    for ev in reversed(events):
        raw = ev.to_dict() if hasattr(ev, "to_dict") else ev
        if not isinstance(raw, dict) or raw.get("kind") != "turn":
            continue
        payload = raw.get("payload") or {}
        if not isinstance(payload.get("usage"), dict):
            continue
        return TurnCost.from_event(raw, owner="main")
    return None


def _conv_done(session, raw: Any) -> list[DisplayEvent]:
    out: list[DisplayEvent] = []
    if session._thinking:
        out.append(session._reasoning_end())
    raw_content = getattr(raw, "content", "") or ""
    if raw_content == CANCELLED_MARKER:
        session.final_content = CANCELLED_MARKER
        session.last_round_content = CANCELLED_MARKER
    else:
        if not session.final_content and raw_content:
            session.final_content = raw_content
        session.last_round_content = session._narrative_buf or raw_content or ""
    session._raw_done_content = None if raw_content == CANCELLED_MARKER else raw_content
    done_ev = DisplayEvent(type=TYPE_DONE, content=session.last_round_content,
                           usage=getattr(raw, "usage", None),
                           cost=_live_turn_cost(session))
    if getattr(raw, "finish_reason", None):
        done_ev.extra["finish_reason"] = getattr(raw, "finish_reason", None)
    raw_extra = getattr(raw, "extra", None) or {}
    if raw_extra.get("last_call_usage") is not None:
        done_ev.extra["last_call_usage"] = raw_extra["last_call_usage"]
    if raw_extra.get("turn_elapsed") is not None:
        done_ev.extra["turn_elapsed"] = raw_extra["turn_elapsed"]
    # R4（2026-12-08）：错误终止原因透传（取消/错误语义分离——CLI 据此
    # 不误报成功；用户取消为 content=CANCELLED_MARKER 且无 abort_reason）。
    if raw_extra.get("abort_reason"):
        done_ev.extra["abort_reason"] = raw_extra["abort_reason"]
    out.append(done_ev)
    return out

def _conv_confirm_request(session, raw: Any) -> list[DisplayEvent]:
    out: list[DisplayEvent] = []
    if session._thinking:
        out.append(session._reasoning_end())
    # R5（2026-12-09）：事件身份透传（request_id/args_hash）——与 loop 终态
    # 同一 ticket。只增字段；展示层据此走审批总线，禁止用展示串反查待批。
    out.append(DisplayEvent(
        type=TYPE_CONFIRM_REQUEST,
        tool_name=getattr(raw, "tool_name", "") or "",
        tool_arguments=getattr(raw, "tool_arguments", None) or {},
        tool_call_id=getattr(raw, "tool_call_id", "") or "",
        reason=getattr(raw, "reason", "") or "",
        request_id=getattr(raw, "request_id", "") or "",
        args_hash=getattr(raw, "args_hash", "") or ""))
    return out

def _conv_tool_result_rewrite(session, raw: Any) -> list[DisplayEvent]:
    session.log.rewrite_tool_result(
        getattr(raw, "tool_call_id", "") or "",
        getattr(raw, "delta", "") or "",
        error_code="result_reclaimed")
    return []

def _conv_tool_result(session, raw: Any) -> list[DisplayEvent]:
    call_id = getattr(raw, "tool_call_id", "") or ""
    result = getattr(raw, "tool_result", "") or ""
    error_code = getattr(raw, "error_code", "") or ""
    session.log.append_tool_result(
        call_id, getattr(raw, "tool_name", "") or "", result,
        error_code=error_code)
    return [DisplayEvent(
        type=TYPE_TOOL_RESULT,
        tool_name=getattr(raw, "tool_name", "") or "",
        tool_call_id=call_id,
        tool_result=result,
        tool_status=getattr(raw, "tool_status", "ok") or "ok",
        error_code=error_code,
        duration_ms=getattr(raw, "duration_ms", None))]

def _conv_tool_call(session, raw: Any) -> list[DisplayEvent]:
    out: list[DisplayEvent] = []
    if session._thinking:
        out.append(session._reasoning_end())
    call_id = getattr(raw, "tool_call_id", "") or ""
    reasoning = "".join(session._thinking_parts) if session._thinking_parts else ""
    session._thinking_parts.clear()
    session.log.append_tool_call(
        call_id, getattr(raw, "tool_name", "") or "",
        getattr(raw, "tool_arguments", None) or {}, reasoning=reasoning,
        content=session._narrative_buf)
    session._narrative_buf = ""
    out.append(DisplayEvent(
        type=TYPE_TOOL_CALL,
        tool_name=getattr(raw, "tool_name", "") or "",
        tool_arguments=getattr(raw, "tool_arguments", None) or {},
        tool_call_id=call_id))
    return out

def _conv_text(session, raw: Any) -> list[DisplayEvent]:
    delta = getattr(raw, "delta", "") or ""
    out: list[DisplayEvent] = []
    filtered = session._env_filter.feed(delta)
    if not filtered:
        return out
    if session._thinking:
        out.append(session._reasoning_end())
    ev = DisplayEvent(type=TYPE_TEXT, delta=filtered,
                      first_chunk=session._first_text_chunk)
    session._first_text_chunk = False
    session.final_content += filtered
    session._narrative_buf += filtered
    out.append(ev)
    return out

def _conv_compaction(session, raw: Any) -> list[DisplayEvent]:
    delta = getattr(raw, "delta", "") or ""
    return [DisplayEvent(type=TYPE_COMPACTION, delta=delta,
                         extra=dict(getattr(raw, "extra", None) or {}))]

def _conv_reasoning(session, raw: Any) -> list[DisplayEvent]:
    delta = getattr(raw, "delta", "") or ""
    session._thinking = True
    session._thinking_parts.append(delta)
    return [DisplayEvent(type=TYPE_REASONING, delta=delta)]


DISPLAY_CONVERTER_REGISTRY.update({
    TYPE_REASONING: _conv_reasoning,
    TYPE_COMPACTION: _conv_compaction,
    TYPE_TEXT: _conv_text,
    TYPE_TOOL_CALL: _conv_tool_call,
    TYPE_TOOL_RESULT: _conv_tool_result,
    TYPE_TOOL_RESULT_REWRITE: _conv_tool_result_rewrite,
    TYPE_CONFIRM_REQUEST: _conv_confirm_request,
    TYPE_DONE: _conv_done,
    "usage": _conv_usage,
    TYPE_STEP_READY: _conv_step_ready,
    TYPE_WARN: _conv_warn,
    TYPE_ERROR: _conv_error,
})
