"""
回合服务（2026-08-05——api 层创建；2026-08-26 迁入 orch 层并收敛 run_turn）。

背景（职责消除）：CLI REPL 回合前后自行实现软回退永久化 / 消息入库 /
自动轮次快照 / 自动标题 / 会话保存——TUI 没有等价能力（功能不对称）。
统一到本模块——CLI/TUI 共用回合编排。

理论来源（.tmp/参考项目）：kilo/mimo 的会话管理在核心（updateMessage/
updatePart/投影落库/title agent）——展示层只提交内容。本模块等价：
prepare_turn（回合前）+ finalize_turn（回合后）。

2026-08-26（编排能力回归编排——收敛）：
- prepare_turn/finalize_turn 自 api/turn.py 迁入（回合收尾是编排逻辑——
  展示层零会话管理）
- 新增 run_turn：完整回合编排单入口（prepare → 流式消费（展示层
  consume 回调——渲染/审批交互）→ finalize）——收敛 CLI 3 处重复
  （交互模式/task 模式/REPL 循环——此前各写一遍 prepare→stream→finalize
  序列）——TUI/Web 接入唯一入口

缓存安全：本模块只操作运行期消息/检查点/会话存储——不触碰装配期
system/tools_description（红线零影响）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Callable

import time
import warnings

from deeparche.core.tool_timing import project_tool_timings
from deeparche.core.types import CANCELLED_MARKER, Usage
from deeparche.orch.messages import utc_now_iso
from deeparche.orch.session_journal import ensure_session_journal


def _spec_dict(session: Any, context: Any) -> dict | None:
    """persist_turn 的 spec 快照（Session 投影优先；Context 单 owner 兜底）。"""
    spec = getattr(session, "system_spec", None)
    if spec is None and context is not None:
        spec = getattr(context, "spec", None)
    return spec.to_dict() if spec is not None else None


def _latest_turn_cost(context: Any) -> tuple[Any, Any]:
    """从 context 事件投影当前回合 usage/TurnCost（旧事件无 pricing = 空 cost）。"""
    if context is None:
        return None, None
    from deeparche.llm.pricing import TurnCost
    events = list(getattr(context, "events", ()) or ())
    for ev in reversed(events):
        raw = ev.to_dict() if hasattr(ev, "to_dict") else ev
        if not isinstance(raw, dict) or raw.get("kind") != "turn":
            continue
        payload = raw.get("payload") or {}
        usage_raw = payload.get("usage")
        if not isinstance(usage_raw, dict):
            continue
        usage = Usage.from_dict(usage_raw)
        cost = TurnCost.from_event(raw, owner="main")
        return usage, cost
    return None, None


def prepare_turn(*, messages_log: list[dict], checkpoint: dict, context: Any,
                 emit: Callable[[str, str], None] | None = None,
                 revert_finalize: Callable[[dict], bool] | None = None) -> int:
    """回合前准备：软回退永久化（对齐 Kilo——发送新消息使 revert 永久）。

    T4（2026-10-31）：永久化 = **清回退栈 + 丢弃失效轮次快照**（`revert_finalize`
    回调）；不再物理截断消息、不再按消息条数截断上下文——EventLog 是唯一
    可见性权威（RevertEvent 已生效）。

    平台零约定（S3 2026-09-12）：回退栈语义由装配方提供——
    `revert_finalize(checkpoint) -> bool`（产品传 product.orch.revert.finalize）。

    Args:
        messages_log: 会话消息日志（只读——本函数不再改写它）
        checkpoint: 会话检查点（revert_stack 清空）
        context: 上下文（本函数不改——事件是权威）
        emit: 反馈回调 (text, level)
        revert_finalize: 回退永久化回调（None = 无——平台不猜回退语义）

    Returns:
        0（保留旧返回类型；"丢弃消息数"概念已随消息索引坐标删除）
    """
    emit = emit or (lambda text, level="info": None)
    revert_stack = checkpoint.get("revert_stack", [])
    if not revert_stack:
        return 0
    if revert_finalize is None:
        return 0
    if revert_finalize(checkpoint):
        emit("  （回滚已永久生效：/sessions revert undo 不再可用）", "dim")
    return 0


def finalize_turn(*, messages_log: list[dict], user_input: str, content: str,
                  reasoning_text: str, tool_msgs: list[dict],
                  session: Any, session_mgr: Any, current_session_id: str,
                  components: Any, cost_tracker: Any, args: Any,
                  emit: Callable[[str, str], None] | None = None,
                  title_prompt: str | None = None,
                  context: Any,
                  snapshot: Callable[[dict, int], None] | None = None,
                  abort_reason: str | None = None,
                  duration_ms: int | None = None,
                  user_ts: str | None = None,
                  user_extra: dict | None = None,
                  insert_at: int | None = None,
                  user_stored: bool = False,
                  snapshot_seq: int | None = None) -> bool:
    """回合收尾：消息入库 + 自动轮次快照 + 自动标题 + 会话保存。

    顺序（对齐 CLI 现状语义）：
    1. user 消息入库
    2. 取消（content == CANCELLED_MARKER——2026-08-05 单源常量）→ user +
       工具轮 + 部分 assistant（stopped 标记——2026-08-17 取消数据保存——
       中断产物落盘可 resume 可见）+ 快照保存
    3. tool 消息 + assistant 消息入库（reasoning_content 随 tool_calls）
    4. 自动轮次快照（文件精确逐轮回退/恢复的基石——对齐 Kilo step 级）
    5. 自动标题（args.auto_title 门控；首轮后 LLM 生成——独立小调用不影响主会话）
    6. 会话保存（system 消息 + 成本数据 + 检查点）

    Args:
        messages_log: 会话消息日志（就地追加）
        user_input: 用户输入（原始）
        content: 回合最终正文（"[已取消]" = 取消轮次）
        reasoning_text: 思考全文（assistant 消息附带）
        tool_msgs: 工具消息（StreamSession.log.to_list()）
        session: 会话（system_message/checkpoint）
        session_mgr: 会话管理器
        current_session_id: 当前会话 id
        components: 组件（checkpoint/llm——快照与标题）
        cost_tracker: 成本跟踪器
        args: 参数（auto_title）
        emit: 反馈回调 (text, level)
        title_prompt: 标题生成提示词（2026-08-16 A1——[prompts] title_prompt
            配置覆盖；None = 内置默认）
        context: 上下文（2026-08-17 取消数据保存——取消轮从 context.turns
            取 loop 已入库的中间产物；None = 旧行为兼容）
        snapshot: 轮次快照回调 (checkpoint, seq) -> None
            （装配方注入——产品传 product.orch.revert.snapshot_recorder；
            None = 无快照）
        duration_ms: 回合耗时（S1c——落盘 assistant 消息）
        user_ts: user 消息 ts（0.26.1——发送/入队时刻；None = stamp_message
            现场补（直接调用 finalize 的旧路径））
        snapshot_seq: 本轮 user 事件 seq（轮次快照区间坐标；None = 末事件
            seq 兜底——直接调用 finalize 的旧路径）

    Returns:
        True = 取消轮次（调用方提示并 continue）
    """
    emit = emit or (lambda text, level="info": None)
    # 可见**对话 turn** 计数（索引 message_count 的单源；不再用 messages_log
    # 长度，也不含命令/通知记录——A1 2026-11-30）。
    _message_count = None
    # 窗口化 Context 的可见数只是当前窗口/尾页，必须显式标记 estimate。
    _count_is_estimate = False
    # T4：轮次快照坐标 = 本轮 user 事件 seq（不是消息条数；也不是回合末
    # 含 sys_turn_meta 等控制事件的 seq——区间 `(target_seq, head]` 以
    # 用户前可见边界为 target_seq，必须命中本轮 user 事件）。
    _last_seq = None
    if context is not None:
        from deeparche.orch.transcript import TranscriptCache, conversation_count
        cache = getattr(context, "_transcript_cache", None)
        if not isinstance(cache, TranscriptCache):
            cache = TranscriptCache()
            setattr(context, "_transcript_cache", cache)
        _message_count = conversation_count(cache.refresh(context))
        _count_is_estimate = bool(
            getattr(context, "context_window", None) is not None)
        _events = getattr(context, "events", ()) or ()
        if _events:
            _last_seq = int(getattr(_events[-1], "seq", 0) or 0)
    _snapshot_seq = (int(snapshot_seq) if snapshot_seq is not None
                     else _last_seq)

    # 1. user/tool/assistant 消息已由 loop 写入 EventLog（Phase B）；
    # messages_log 由 transcript 派生，本函数不再写第二内容源。
    # user_ts/user_extra 已由 run_turn 写入 sys_turn_meta。

    # 2. 取消轮次（2026-08-17 取消数据保存——用户主诉修复）：
    # 此前仅 user 入库（思考/工具产物全部丢失——模型发现问题未确认被
    # 终止 → 解决方案线索丢失）。现在：从 context 取 loop 取消分支已
    # 入库的中间产物（思考/部分文本/已执行工具调用+结果——配对完整）
    # 落盘 + stopped 标记（渲染与模型可见"中断产物"——不会被当完整回复；
    # 防护意图保留、手段升级）
    if content == CANCELLED_MARKER:
        # 中断产物已由 loop 写入 EventLog（assistant partial + tool）；UI 由
        # transcript 承载，本函数不再写 messages_log。
        # P4 复核（2026-10-22）：中断标记落 checkpoint；Phase B 起
        # `sys_turn_meta{stopped}` 是 UI 权威（run_turn 落事件）。
        if session is not None and isinstance(
                getattr(session, "checkpoint", None), dict):
            session.checkpoint["last_turn_stopped"] = True
            _exporter = getattr(context, "export_usage", None)
            if callable(_exporter):
                session.checkpoint["usage_ledger"] = _exporter()
        # 快照 + 保存（与正常轮同链路——中断产物可 resume 可见）
        # 2026-08-19 #5 步骤2：统一经 orch/persist.persist_turn（主/子
        # 落盘核心单源）
        from deeparche.orch.persist import persist_turn
        # P4 复核（2026-10-22）：中断/取消回合也必须写事件索引——与正常轮
        persist_turn(
            session_mgr=session_mgr, session_id=current_session_id,
            messages_log=messages_log,
            system_prompt=session.system_message,
            system_spec=_spec_dict(session, context),
            cost_data=cost_tracker.to_dict() if cost_tracker else {},
            checkpoint=session.checkpoint,
            snapshot=snapshot,
            message_count=_message_count,
            count_is_estimate=_count_is_estimate,
            event_seq=_snapshot_seq,
        )
        # 部分落盘对"取消"与"错误终止"同语义；返回值 = 是否**用户取消**
        # （错误终止由 TurnResult.abort_reason 承载——语义分离 2026-09-14）
        return abort_reason is None

    # 3. tool + assistant 消息已由 loop 写入 EventLog；messages_log 由
    # transcript 派生（Phase B），此处不写第二内容源。

    # 4+6. 轮次快照 + 会话保存（2026-08-19 #5 步骤2：统一经 orch/persist.
    # persist_turn——主/子落盘核心单源——快照语义/checkpoint 演化单点维护）
    from deeparche.orch.persist import persist_turn

    # 5.（已移除）会话自动命名旧门控——`--auto-title` flag 于批 C4 删除；
    # 标题生成现由**产品侧**单源负责（`product/orch/auto_title.py`，经
    # `product/api/runtime.py` 接线）；平台此处不再承担该职责。

    # 6. 自动保存会话（含 system 消息 + 成本数据 + 检查点）
    # 2026-08-24（persistent 分级落盘——三一致）：每轮将持久化注入
    # entry 列表写入 checkpoint——resume 经 rebuild_core 恢复（模型认知/
    # 展示/历史一致——非隐含丢失）
    if context is not None:
        session.checkpoint["persistent"] = context.list_persistent()
        # P4 2026-10-22：事件是唯一真源——索引只保留 usage_ledger；
        # 正常轮清除中断标记（上一轮 stopped 只属于上一轮）。
        session.checkpoint.pop("last_turn_stopped", None)
        _exporter = getattr(context, "export_usage", None)
        if callable(_exporter):
            session.checkpoint["usage_ledger"] = _exporter()
    persist_turn(
        session_mgr=session_mgr, session_id=current_session_id,
        messages_log=messages_log,
        system_prompt=session.system_message,
        system_spec=_spec_dict(session, context),
        cost_data=cost_tracker.to_dict() if cost_tracker else {},
        checkpoint=session.checkpoint,
        snapshot=snapshot,
        message_count=_message_count,
        count_is_estimate=_count_is_estimate,
        event_seq=_snapshot_seq,
    )
    return False



# ============================================================
# run_turn——完整回合编排单入口（2026-08-26 新增——收敛 CLI 3 遍重复）
# ============================================================

@dataclass
class TurnResult:
    """回合结果（结构化——非迭代器残留状态）。"""
    final_content: str          # 回合最终答复（末轮正文——2026-09-14 起；
    #                             工具轮叙述在 messages_log 的 tool_call 条目）

    reasoning_text: str         # 思考全文
    tool_msgs: list             # 工具消息（落库数据源）
    cancelled: bool             # True = **用户取消**轮次（展示层提示并 continue）
    dropped: int                # prepare 丢弃消息数（软回退永久化）
    # 错误终止原因（崩溃回收 2026-09-14——与用户取消**语义分离**）：
    # "llm_error" | "recycle_exhausted" | "recycle_disabled" |
    # "recycle_no_payload" | "hook_abort" | None（正常/用户取消）
    abort_reason: str | None = None
    # 展示元信息：runtime 填 user_ts/completed_at/duration_ms/generation_ms；
    # 空 dict = 非 run_turn 来源（测试/直接构造）——展示层不得用 wall 猜。
    display_meta: dict = field(default_factory=dict)
    # OUT-389：事件投影 DTO（旧事件无 step_pricing 时 cost.entries 为空）。
    usage: Any = None
    cost: Any = None


# ============================================================
# TurnTiming——sys_turn_meta.timing 的 typed 读写投影（T3/PLAN-000454）
# ============================================================

def _non_negative_int(value: Any) -> int | None:
    """合法毫秒/下标：非 bool 的非负 int；其余 = unknown（None）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


@dataclass(frozen=True)
class TurnStepTiming:
    """`timing.steps[]` 的单个 step 计时（CONTRACT §2 / DEC-000142 D3）。

    只承载 timing：`step_index` 与 step_usages 下标 /
    `step_ready.extra.step_index` 同值；step 身份/usage 继续复用
    step_usages/step_ready，本对象不复制（不建第二套 step 记录）。
    generation_ms/tool_ms 未知为 None——序列化省略，不伪造 0。
    """

    step_index: int
    generation_ms: int | None = None
    tool_ms: int | None = None

    def to_dict(self) -> dict:
        out: dict[str, int] = {"step_index": int(self.step_index)}
        if self.generation_ms is not None:
            out["generation_ms"] = int(self.generation_ms)
        if self.tool_ms is not None:
            out["tool_ms"] = int(self.tool_ms)
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "TurnStepTiming | None":
        """读取一条 step timing；形状非法 = None（不猜测）。"""
        if not isinstance(raw, Mapping):
            return None
        index = _non_negative_int(raw.get("step_index"))
        if index is None:
            return None
        return cls(step_index=index,
                   generation_ms=_non_negative_int(raw.get("generation_ms")),
                   tool_ms=_non_negative_int(raw.get("tool_ms")))


@dataclass(frozen=True)
class TurnTiming:
    """回合 timing（`sys_turn_meta.timing` 的 typed 只读投影；T3）。

    顶层 `sys_turn_meta.duration_ms`（run_turn wall）与 `generation_ms`
    （assistant usage.elapsed）继续 canonical；本对象只承载新增阶段，
    不含 total_ms/generation_ms 副本（CONTRACT §1 / DEC-000142 D2）。
    每字段缺失 = unknown（None；序列化省略），0 只表示真实测得 0。
    """

    queue_wait_ms: int | None = None
    tool_total_ms: int | None = None
    approval_wait_ms: int | None = None
    compaction_ms: int | None = None
    steps: tuple[TurnStepTiming, ...] = ()

    def to_dict(self) -> dict:
        out: dict[str, Any] = {}
        for key in ("queue_wait_ms", "tool_total_ms",
                    "approval_wait_ms", "compaction_ms"):
            value = getattr(self, key)
            if value is not None:
                out[key] = int(value)
        if self.steps:
            out["steps"] = [step.to_dict() for step in self.steps]
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> "TurnTiming | None":
        """读取 timing；缺失/旧会话/非法形状 = None（不推断成功或 0）。"""
        if not isinstance(raw, Mapping):
            return None
        steps_raw = raw.get("steps")
        steps: list[TurnStepTiming] = []
        if isinstance(steps_raw, (list, tuple)):
            for item in steps_raw:
                step = TurnStepTiming.from_dict(item)
                if step is not None:
                    steps.append(step)
        timing = cls(
            queue_wait_ms=_non_negative_int(raw.get("queue_wait_ms")),
            tool_total_ms=_non_negative_int(raw.get("tool_total_ms")),
            approval_wait_ms=_non_negative_int(raw.get("approval_wait_ms")),
            compaction_ms=_non_negative_int(raw.get("compaction_ms")),
            steps=tuple(steps),
        )
        return timing if timing.to_dict() else None


def turn_timing_from_meta(payload: Any) -> TurnTiming | None:
    """从 `sys_turn_meta` payload 读取 timing（T6 公共只读投影单源）。

    旧会话/未记录 timing = None（unknown，不推断、不迁移、不补 0）。
    """
    if not isinstance(payload, Mapping):
        return None
    return TurnTiming.from_dict(payload.get("timing"))


def _aggregate_turn_timing(*, loop_timing: Any, context: Any,
                           start_seq: int,
                           queue_wait_ms: Any) -> TurnTiming | None:
    """聚合本回合 timing 事实（T3——只读已有事实，不新增事件）。

    来源：
    - steps/generation_ms：T1 `AgentLoop.last_timing`（in-memory 实测）；
    - tool：本回合既有 `sys_tool_timing`（唯一 canonical；call_id →
      所属 step 的 tool_call）；tool_total 是 turn 级聚合，不替代工具事件；
    - compaction：本回合 `sys_internal` actual end 的 duration_ms
      （T5 映射的 T2 实测；按 operation_id 去重）；
    - queue_wait：产品经 run_turn 参数传入（T4 计算；缺失 = unknown）。
    缺失一律 unknown（None），不补 0；不读模型消息、不写事件。
    """
    events = (tuple(getattr(context, "events", ()) or ())
              if context is not None else ())
    turn_events = [ev for ev in events
                   if int(getattr(ev, "seq", 0) or 0) > int(start_seq)]
    tool_durations = {item.call_id: item.duration_ms
                      for item in project_tool_timings(turn_events)}

    assistant_calls: dict[int, list[str]] = {}
    assistant_seq: dict[int, int] = {}
    compaction_boundary = 0
    compaction_total: int | None = None
    seen_operations: set[str] = set()
    for ev in turn_events:
        kind = getattr(ev, "kind", "")
        payload = getattr(ev, "payload", None)
        if not isinstance(payload, Mapping):
            continue
        seq = int(getattr(ev, "seq", 0) or 0)
        if kind == "turn":
            turn = payload.get("turn")
            if not isinstance(turn, Mapping) or turn.get("role") != "assistant":
                continue
            step_usages = payload.get("step_usages")
            if (not isinstance(step_usages, (list, tuple))
                    or not step_usages):
                continue
            index = len(step_usages) - 1
            calls = assistant_calls.setdefault(index, [])
            # 取消 partial 可能复用上一 step 下标（step_usages 未新增）——
            # 合并其 tool_call 身份，保留首次出现的事件 seq（evict 边界判定）。
            assistant_seq.setdefault(index, seq)
            for part in turn.get("parts") or ():
                if (not isinstance(part, Mapping)
                        or part.get("type") != "tool_call"):
                    continue
                call_id = str(part.get("tool_call_id") or "")
                if call_id and call_id not in calls:
                    calls.append(call_id)
        elif kind == "sys_compaction":
            compaction_boundary = max(compaction_boundary, seq)
        elif kind == "sys_internal":
            if (str(payload.get("kind") or "") != "compaction"
                    or str(payload.get("phase") or "") != "end"):
                continue
            operation_id = str(payload.get("operation_id") or "")
            duration = _non_negative_int(payload.get("duration_ms"))
            if (not operation_id or duration is None
                    or operation_id in seen_operations):
                continue
            seen_operations.add(operation_id)
            compaction_total = (compaction_total or 0) + duration

    # 回合内 compaction 会 evict 热窗口：边界前的 sys_tool_timing 可能已不在
    # 热事件中（durable 仍在）——对应 step 的 tool_ms 保持 unknown，不低报。
    try:
        evicts = getattr(context, "event_journal", None) is not None
    except Exception:  # noqa: BLE001 —— 无 journal 探测 = 无 evict 假设
        evicts = False

    steps: list[TurnStepTiming] = []
    attributed: set[str] = set()
    tool_known = True
    for step in list(getattr(loop_timing, "steps", ()) or ()):
        index = _non_negative_int(getattr(step, "step_index", None))
        if index is None:
            continue
        generation = _non_negative_int(getattr(step, "generation_ms", None))
        calls = assistant_calls.get(index)
        tool_ms: int | None = None
        if calls is not None:
            attributed.update(cid for cid in calls if cid in tool_durations)
            if not calls:
                tool_ms = 0
            elif (evicts and compaction_boundary
                  and assistant_seq.get(index, 0) <= compaction_boundary):
                tool_ms = None
            else:
                tool_ms = sum(tool_durations.get(cid, 0) for cid in calls)
        if calls is None or tool_ms is None:
            tool_known = False
        if generation is None and tool_ms is None:
            continue
        steps.append(TurnStepTiming(step_index=index,
                                    generation_ms=generation,
                                    tool_ms=tool_ms))

    tool_total: int | None = None
    if steps and tool_known and not (set(tool_durations) - attributed):
        tool_total = sum(int(step.tool_ms or 0) for step in steps)

    approval = None
    if not bool(getattr(loop_timing, "approval_wait_incomplete", False)):
        approval = _non_negative_int(
            getattr(loop_timing, "approval_wait_ms", None))

    timing = TurnTiming(
        queue_wait_ms=_non_negative_int(queue_wait_ms),
        tool_total_ms=tool_total,
        approval_wait_ms=approval,
        compaction_ms=compaction_total,
        steps=tuple(steps),
    )
    return timing if timing.to_dict() else None


# consume 回调签名（展示层实现——渲染/审批交互/执行窗口）：
#   (loop, user_input, media_parts, subagent_mgr, cost_tracker,
#   （唯一喂入点）；None = 不记（默认——平台零约定，产品装配方注入）
ConsumeFn = Callable[..., tuple]  # 3 元（旧）或 4 元（追加 display_meta）




def _run_turn_impl(*, loop: Any, user_input: str,
             messages_log: list[dict], session: Any, session_mgr: Any,
             current_session_id: str, components: Any, cost_tracker: Any,
             args: Any, consume: ConsumeFn,
             media_parts: list | None = None,
             emit: Callable[[str, str], None] | None = None,
             title_prompt: str | None = None,
             context: Any = None,
             checkpoint: dict | None = None,
             subagent_mgr: Any = None,
             snapshot: Callable[[dict, int], None] | None = None,
             snapshot_begin: Callable[[dict, int], None] | None = None,
             revert_finalize: Callable[[list[dict], dict], list[dict]] | None = None,
             user_ts: str | None = None,
             user_extra: dict | None = None,
             queue_wait_ms: int | None = None,
             owner_id: str | None = None
             ) -> TurnResult:
    """完整回合编排（prepare → 流式消费 → finalize）——展示层唯一入口。

    收敛自 CLI 3 处重复序列（交互模式/task 模式/REPL 循环——各自手写
    prepare_turn → _run_stream → finalize_turn）。展示层只提供 consume
    回调（渲染/审批交互/执行窗口语义）——回合契约（prepare 顺序/
    finalize 参数/取消轮判定）本函数单点持有。

    平台零约定（S3 2026-09-12）：轮次快照（snapshot）与回退永久化
    （revert_finalize）由装配方注入——平台不猜产品语义。

    Args:
        loop: AgentLoop（run_stream 源）
        user_input: 用户输入（含文件上下文注入后的完整输入）
        messages_log: 会话消息日志（就地追加/截断——调用方共享引用）
        session: 会话（system_message/checkpoint）
        session_mgr: 会话管理器
        current_session_id: 当前会话 id
        components: 组件（checkpoint/llm——快照与标题）
        cost_tracker: 成本跟踪器
        args: 参数（auto_title）
        consume: 展示层消费回调（渲染/审批交互）——签名见 ConsumeFn
        media_parts: 媒体附件（可选）
        emit: 反馈回调 (text, level)
        title_prompt: 标题生成提示词（None = 内置默认）
        context: 上下文（prepare 截断同步/取消轮中间产物源；None 兜底）
        checkpoint: 会话检查点（默认 session.checkpoint）
        subagent_mgr: 子代理管理器（可选——consume 透传）
        snapshot: 轮次快照回调（装配方注入；None = 无快照）
        revert_finalize: 回退永久化回调（装配方注入；None = 不做）
        user_ts: user 消息 ts（0.26.1——**发送/入队时刻**：队列路径由
            payload 透传；None = 以本函数收到时刻为缺省——不得等到
            finalize 才生成）
        queue_wait_ms: 入队等待毫秒（T4 产品用单调时钟计算后传入；None =
            unknown——本函数不自行读取 InputQueue、不从 wall 推算）
        owner_id: 活根运行实例 root owner（首轮无 journal 的 ensure 写租约归属）

    Returns:
        TurnResult（final_content/reasoning_text/tool_msgs/cancelled/dropped）
    """
    checkpoint = checkpoint or session.checkpoint
    emit = emit or (lambda text, level="info": None)
    _turn_t0 = time.monotonic()      # S1c：回合耗时基准（wall——含工具/审批等待）
    if not user_ts:
        # 0.26.1（S1b 语义修正）：缺省 = 本函数收到时刻（队列路径已在入队
        # 时刻由 payload 提供——run_turn 不得等到 finalize 才生成）
        user_ts = utc_now_iso()
    # 回合前：软回退永久化（对齐 Kilo——发新消息使 revert 永久）
    dropped = prepare_turn(messages_log=messages_log, checkpoint=checkpoint,
                           context=context, emit=emit,
                           revert_finalize=revert_finalize)
    # 阶段 A（2026-10-22）：事件日志先于本轮 user 事件挂载/落盘；
    # 必须在 append user 之前 attach（sync 既有事件，避免与 WAL/快照重复）。
    try:
        ensure_session_journal(
            context, session_mgr, current_session_id, owner_id=owner_id)
    except Exception as exc:
        warnings.warn(f"[事件日志] 挂载失败（本回合继续，恢复能力降级）: {exc}",
                      RuntimeWarning, stacklevel=2)
    # Phase B（2026-10-23）：事件是唯一写入源——messages_log 不再由本函数
    # append；回合末由产品 `after_turn` 从 transcript 派生刷新。
    # user/tool/assistant 事件由 loop 在消费过程中写入 EventLog。
    # 回合起点坐标 = 全局事件 seq（不是列表下标）：durable 压缩后热窗口
    # 会收缩，列表下标不再稳定；seq 单调且与 EventLog 同坐标。
    _turn_start_seq = (int(context.events[-1].seq)
                       if context is not None and context.events else 0)
    # PLAN-000500 G1：回合开始快照（文件变更前）——失败只降级本轮为 gap，
    # 不阻断对话；主会话经 SessionRuntime / run_agent_once 注入。
    if snapshot_begin is not None:
        try:
            snapshot_begin(checkpoint, _turn_start_seq)
        except Exception as exc:                    # noqa: BLE001
            warnings.warn(
                f"[轮次快照] 开始快照失败（本轮记为 gap）: {exc}",
                RuntimeWarning, stacklevel=2)
    # T1（2026-12-10）：成本条目绑定真实 assistant 事件——记录本轮开始前的
    # structured_turns 长度，回合末只绑定**本轮新建**的 TurnCost。
    _cost_turns_before = len(getattr(cost_tracker, "structured_turns", ()) or ())
    # 流式消费（展示层回调——渲染/审批交互/执行窗口）。
    # messages_log 传 None：StreamSession 只收集 tool 消息，不写第二内容源。
    try:
        consume_result = consume(
            loop, user_input, media_parts, subagent_mgr, cost_tracker,
            None)
    finally:
        # 关键事件已逐条 ack；回合退出时把 notice/prune 等组提交刷新。
        try:
            if context is not None and hasattr(context, "flush_event_journal"):
                context.flush_event_journal()
        except Exception as exc:
            warnings.warn(f"[事件日志] flush 失败: {exc}", RuntimeWarning,
                          stacklevel=2)
    content, tool_msgs, reasoning_text = consume_result[:3]
    display_meta = consume_result[3] if len(consume_result) > 3 else {}
    # B4/C6：user UI 元数据（ts/extra）走 sys_turn_meta，不塞 Turn 字段。
    _user_eid = None
    _turn_seq: int | None = None
    if context is not None:
        for _ev in context.events:
            if int(_ev.seq) <= _turn_start_seq:
                continue
            _turn = (_ev.payload.get("turn") or {}) if _ev.kind == "turn" else {}
            if _turn.get("role") == "user":
                _user_eid = _ev.event_id
                _turn_seq = int(_ev.seq)
                break
        if _user_eid:
            try:
                _meta = {"target_event_id": _user_eid, "ui_ts": user_ts}
                if user_extra:
                    _meta["user_extra"] = dict(user_extra)
                context.append_control("sys_turn_meta", _meta, critical=True)
            except Exception as exc:                         # noqa: BLE001
                warnings.warn(f"[turn-meta] user 元数据落盘失败: {exc}",
                              RuntimeWarning, stacklevel=2)
    # T1（2026-12-10）：assistant 终止事件 durable 后把真实 event_id 绑定到
    # 本轮新建的 TurnCost（entries.event_id/turn_id；step_index 保留）。
    # 只在本轮确有新记录且事件存在时绑定；abort 无 assistant 事件 = 保持
    # None（诚实，不猜测到上一轮事件）。
    _assistant_eid = None
    _assistant_generation_ms = None
    if context is not None:
        for _ev in reversed(context.events):
            if int(_ev.seq) <= _turn_start_seq:
                break
            _turn = (_ev.payload.get("turn") or {}) if _ev.kind == "turn" else {}
            if _turn.get("role") == "assistant":
                _assistant_eid = _ev.event_id
                # TG1（PLAN-000423）：generation_ms 与事件 usage.elapsed 同源
                # （durable turn 级生成耗时；0 = 未记录，不猜测）。
                _usage_raw = _ev.payload.get("usage")
                if isinstance(_usage_raw, Mapping):
                    _elapsed = _usage_raw.get("elapsed")
                    if isinstance(_elapsed, (int, float)):
                        _assistant_generation_ms = int(
                            round(float(_elapsed) * 1000))
                break
    _completed_at = utc_now_iso() if _assistant_eid else None
    if _assistant_eid and cost_tracker is not None:
        _binder = getattr(cost_tracker, "bind_last_turn", None)
        if callable(_binder):
            _binder(_assistant_eid, created_after=_cost_turns_before)
    # 回合后：消息入库 + 快照 + 标题 + 保存
    # 错误终止原因（崩溃回收——内核在 abort done 前写入 loop；回合开始已
    # 复位）：与用户取消分离，供展示层给出恢复指引
    abort_reason = getattr(loop, "last_abort_reason", None)
    _duration_ms = int((time.monotonic() - _turn_t0) * 1000)
    cancelled = finalize_turn(
        messages_log=messages_log, user_input=user_input, content=content,
        reasoning_text=reasoning_text, tool_msgs=tool_msgs,
        session=session, session_mgr=session_mgr,
        current_session_id=current_session_id,
        components=components, cost_tracker=cost_tracker, args=args,
        emit=emit, title_prompt=title_prompt, context=context,
        snapshot=snapshot, abort_reason=abort_reason,
        duration_ms=_duration_ms,
        user_ts=user_ts,
        user_extra=user_extra,
        insert_at=None,
        user_stored=True,
        snapshot_seq=_turn_seq)
    # B4/C6：assistant UI 元数据（stopped/duration）走 sys_turn_meta。
    # TG1（PLAN-000423）：generation_ms = assistant usage.elapsed（生成耗时，
    # 仅模型生成阶段）；duration_ms 保持 wall 语义（回合总耗时）——不混用。
    # T3（PLAN-000454）：timing 只新增阶段（queue/tool/approval/compaction/
    # steps[]）；顶层 duration_ms/generation_ms 继续 canonical，不写副本。
    if context is not None:
        if _assistant_eid:
            try:
                _meta = {
                    "target_event_id": _assistant_eid,
                    "stopped": bool(cancelled),
                    "duration_ms": _duration_ms,
                    "completed_at": _completed_at,
                }
                if _assistant_generation_ms is not None:
                    _meta["generation_ms"] = _assistant_generation_ms
                _turn_timing = _aggregate_turn_timing(
                    loop_timing=getattr(loop, "last_timing", None),
                    context=context,
                    start_seq=_turn_start_seq,
                    queue_wait_ms=queue_wait_ms)
                if _turn_timing is not None:
                    _meta["timing"] = _turn_timing.to_dict()
                context.append_control("sys_turn_meta", _meta, critical=True)
            except Exception as exc:                         # noqa: BLE001
                warnings.warn(f"[turn-meta] assistant 元数据落盘失败: {exc}",
                              RuntimeWarning, stacklevel=2)
    # 7. 产品**回合后置语义**（装配方注入——平台零约定，只调用）
    #    为什么在此处（而不是各展示面自己调）：会话自动命名曾只在**服务面**显式
    #    调用，CLI 三条回合路径全漏 ⇒ 功能在 CLI 完全失效（2026-10-13 用户报障）。
    #    挂在**所有面共用的回合函数**上 ⇒ 接线一次即全覆盖，结构上无法漏。
    _after_turn = getattr(components, "after_turn", None)
    if _after_turn is not None:
        try:
            _after_turn(session=session, messages_log=messages_log,
                        session_id=current_session_id, session_mgr=session_mgr,
                        context=context)
        except Exception as exc:  # noqa: BLE001 —— 后置语义绝不影响回合结果
            warnings.warn(
                f"[after_turn] 回合后置语义失败（已跳过）: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=2)
    _display_meta = (dict(display_meta)
                     if isinstance(display_meta, Mapping) else {})
    _display_meta["user_ts"] = user_ts
    _display_meta["duration_ms"] = _duration_ms
    if _completed_at:
        _display_meta["completed_at"] = _completed_at
    if _assistant_generation_ms is not None:
        _display_meta["generation_ms"] = _assistant_generation_ms
    usage, cost = _latest_turn_cost(context)
    return TurnResult(final_content=content, reasoning_text=reasoning_text,
                      tool_msgs=tool_msgs, cancelled=cancelled,
                      dropped=dropped, abort_reason=abort_reason,
                      display_meta=_display_meta, usage=usage, cost=cost)


def run_turn(*args: Any, **kwargs: Any) -> TurnResult:
    """完整回合入口：heartbeat start/stop/join 的 finally 包装。"""
    from deeparche.orch.supervisor import Heartbeat
    loop = kwargs.get("loop")
    context = kwargs.get("context")
    sid = str(kwargs.get("current_session_id") or "")

    def _cancel() -> None:
        if loop is not None:
            try:
                loop.cancel()
            except Exception:  # noqa: BLE001
                pass
        port = getattr(context, "approval_port", None)
        if port is not None:
            try:
                port.close()
            except Exception:  # noqa: BLE001
                pass

    hb = Heartbeat.from_env(sid, on_cancel=_cancel)
    if hb is not None:
        hb.start()
    try:
        return _run_turn_impl(*args, **kwargs)
    finally:
        if hb is not None:
            hb.stop()
