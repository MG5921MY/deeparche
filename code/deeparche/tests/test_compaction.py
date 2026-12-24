"""上下文压缩行为测试（2026-08-16 新建；0.7.2 单轨化改造）。

覆盖：
1. 基础压缩：摘要 turn + 小用户消息保留（pinned）+ 最近尾部保留
2. 大轮/媒体轮不卡死 tail（2026-08-16 修复回归）+ 媒体回退权重有界
   （0.7.2——固定 1024/块，不随 base64 长度膨胀）
3. 软压缩：只置标志不执行（低于硬阈值）
4. **单轨触发**（0.7.2 用户定稿）：真实 usage 唯一决策源——估算不触发
   （媒体幻觉场景）、无实计不决策、resume 种子回填、实计防抖
5. clone：状态零共享（子代理独立策略）
"""

import json
import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.compaction import (  # noqa: E402
    COMPACTION_KIND,
    DEFAULT_ECONOMY_MIN_TOKENS,
    DEFAULT_FORCE_RATIO,
    DEFAULT_HARD_RATIO,
    DEFAULT_MAX_CONSECUTIVE_COMPACTIONS,
    DEFAULT_PINNED_USER_POLICY,
    DEFAULT_PINNED_USER_RECENT,
    DEFAULT_PINNED_USER_TOKENS,
    DEFAULT_PINNED_WINDOW_FRAC,
    DEFAULT_SOFT_RATIO,
    DEFAULT_TAIL_TOKENS,
    DEFAULT_TAIL_TURNS,
    DEFAULT_TAIL_WINDOW_FRAC,
    CompactionPolicy,
    LLMSummarizer,
    SCHEMA_STATUS_EXACT,
    SCHEMA_STATUS_SOFT_FALLBACK,
    SUMMARY_SYSTEM_PROMPT,
    Summarizer,
    SummaryResult,
    inflight_start,
    validate_summary_output,
)
from deeparche.core.token_estimate import estimate_turn_tokens  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn, Usage  # noqa: E402


def _turn(role: str, text: str) -> Turn:
    return Turn(role=role, parts=[Part(type="text", text=text)])


def _long_turns(n: int = 30) -> list[Turn]:
    turns = []
    for i in range(n):
        turns.append(_turn("user", f"用户问题 {i}（这是一段较长的问题描述）" * 3))
        turns.append(_turn("assistant", f"助手回答 {i}" + "内容" * 80))
    return turns


def _summary8(*, goal: str = "验证 C3 输出契约",
              next_step: str = "继续验证") -> str:
    """C3 checkpoint 契约：8 段 heading + 标签条目（成功路径固定夹具）。"""
    return (
        f"## Goal\n- [GOAL] {goal}\n"
        "## Constraints & Preferences\n- [约束] 质量优先；不设 4K 固定上限\n"
        "## Completed Work\n- [已执行] 摘要请求已隔离\n"
        f"## Current State\n- [下一步] {next_step}\n"
        "## Blockers\n- (none)\n"
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n"
        "## Pending User Asks\n- (none)\n"
        "## Critical Context & Files\n"
        "- [文件] code/deeparche/core/compaction.py\n"
    )


class _FixedSummarizer(Summarizer):
    """测试默认摘要器：成功路径不再依赖 mechanical 回退。"""

    def summarize(self, messages, instructions="", **kwargs):
        return SummaryResult("测试摘要", SCHEMA_STATUS_SOFT_FALLBACK)


class _RecordingSummarizer(_FixedSummarizer):
    def __init__(self) -> None:
        self.messages: list[dict] = []

    def summarize(self, messages, instructions="", **kwargs):
        self.messages = list(messages)
        return SummaryResult("测试摘要", SCHEMA_STATUS_SOFT_FALLBACK)


def _policy(*args, **kwargs):
    kwargs.setdefault("summarizer", _FixedSummarizer())
    return CompactionPolicy(*args, **kwargs)


def test_compact_basic():
    """基础压缩：摘要 turn 插入 + 小用户消息 pinned + 尾部保留。"""
    turns = []
    for i in range(30):
        turns.append(_turn("user", f"用户问题 {i}（这是一段较长的问题描述）" * 3))
        turns.append(_turn("assistant", f"助手回答 {i}" + "内容" * 80))
    policy = _policy(max_tokens=4096, tail_tokens=800,
                     pinned_user_policy="all")
    policy.api_input = 4000  # 0.7.2 单轨：真实 input 越 hard（3276）
    result = policy.maybe_compact(turns)
    assert result is not None, "长历史应触发压缩"
    texts = [t.text or "" for t in result]
    assert any(t.kind == COMPACTION_KIND for t in result), "应插入摘要 turn"
    summary_turn = next(t for t in result if t.kind == COMPACTION_KIND)
    assert summary_turn.text == "测试摘要", "摘要正文必须是纯文本"
    # 尾部保留（最后一条用户消息仍在）
    assert any("用户问题 29" in t for t in texts), "最近尾部应逐字保留"
    # 早期小用户消息 pinned（逐字保留——用户事实不丢）
    assert any("用户问题 0" in t for t in texts), "早期小用户消息应 pinned"
    print("✅ 基础压缩（摘要 turn + pinned + 尾部保留）")


def test_tail_skip_oversized_turn_and_media_fold():
    """大轮/媒体轮不卡死 tail（2026-08-16 修复回归；0.7.2 语义更新）。

    背景：超大单条轮次曾卡死 tail 累计（region < 2 → 压缩永久失效）；
    修复：超预算单条跳过（留给 region 折叠）。
    0.7.2 单轨化：媒体回退权重固定 1024/块（不再随 base64 长度膨胀）——
    本测试同时锁定"权重有界"与"超大文本轮仍走 tail 跳过 + 折叠"；
    触发由真实 api_input 驱动（非估算）。
    """
    media_turn = Turn(role="tool", parts=[
        Part(type="tool_result", tool_call_id="c1", tool_name="fake_read",
             tool_result="=== x.png ===\n媒体已读取"),
        Part(type="media", media_base64="A" * (5 * 1024 * 1024),
             mime_type="image/png", media_path="x.png")])
    assert estimate_turn_tokens(media_turn) < 5000, \
        "媒体回退权重必须有界（固定 1024/块——不随 base64 长度膨胀）"

    turns = [_turn("user", "你好"), _turn("assistant", "你好！我是编程助手。")]
    turns.append(_turn("user", "H" * 300000))          # 超大文本轮（tail 跳过路径）
    turns.append(media_turn)
    turns.append(_turn("assistant", "图片描述" * 50))
    for i in range(12):
        turns.append(_turn("user", f"问题 {i}"))
        turns.append(_turn("assistant", "回答" * 60))

    policy = _policy(max_tokens=1048576, tail_tokens=500,
                              pinned_user_tokens=1500)
    policy.api_input = 900000  # 0.7.2 单轨：真实 input 越 hard（838860）
    result = policy.maybe_compact(turns)
    assert result is not None, "压缩应触发（超大轮不卡死 tail）"
    # 媒体 base64 不保留（折叠转 [Attached] 摘要——内存不膨胀）
    media_left = any(any(p.media_base64 for p in t.parts) for t in result)
    assert not media_left, "图片 base64 不应保留在压缩结果"
    # 超大文本轮被折叠（不逐字保留）
    huge_left = any("H" * 1000 in (t.text or "") for t in result)
    assert not huge_left, "超大文本轮应被折叠"
    # 尾部小消息仍逐字可见（tail 累计继续向前）
    texts = [t.text or "" for t in result]
    assert any("问题 11" in t for t in texts), "尾部小消息应保留"

    # 2026-10-19（用户裁定）：`pinned_user_tokens` / `pinned_window_frac` 的
    # **0 = 不限**（语义反转——原"0 = 不 pin"已取消）⇒ 默认下用户消息一律逐字保留
    _p2 = _policy(max_tokens=1048576, tail_tokens=500)
    assert _p2.pinned_user_tokens == 0 and _p2.pinned_window_frac == 0.0
    assert _p2._pinnable_user_tokens() <= 0, \
        "默认两项均为 0 ⇒ pinned 不限（<=0 表示不限）"
    print("✅ 媒体权重有界 + 超大轮不卡死 tail（触发 + 折叠 + 尾部保留）")


def test_soft_ratio_no_compact():
    """软压缩：介于软/硬阈值之间——只置标志不执行。"""
    turns = []
    for i in range(10):
        turns.append(_turn("user", f"问题 {i}" + "长内容" * 40))
        turns.append(_turn("assistant", "回答" * 100))
    policy = _policy(max_tokens=6000, tail_tokens=1000)
    policy.api_input = 3500  # 0.7.2 单轨：软区间 = [3000, 4800)
    result = policy.maybe_compact(turns)
    assert result is None, "软区间不执行压缩"
    assert policy._soft_noticed, "软压缩标志应置位"
    print("✅ 软压缩（实计软区间只置标志不执行）")


def test_single_track_trigger():
    """0.7.2 单轨化（用户定稿）：真实 usage 唯一决策源。

    - 估算幻觉不触发（媒体/长文内容大而真实 input 小——Blender 场景回归）；
    - 无实计不决策（首轮/等待首次响应——不猜测）；
    - resume 种子（持久化 UsageLedger → 就地判定）；
    - 防抖（连续两次压缩后仍越 hard → 暂停；实计回落重置）。
    """
    from deeparche.core.types import Usage

    def media_turn(size_mb: int = 2) -> Turn:
        return Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="fake_read",
                 tool_result="媒体已读取"),
            Part(type="media", media_base64="A" * (size_mb * 1024 * 1024),
                 mime_type="image/png", media_path="x.png")])

    history: list[Turn] = []
    for i in range(20):
        history.append(_turn("user", f"问题 {i} " + "内容" * 30))
        history.append(_turn("assistant", "回答" * 100))
    heavy = list(history) + [media_turn()]  # 估算幻觉素材（2MB 图）

    # ① 真实小 → 不压缩（估算大是幻觉——0.7.2 核心回归）
    policy = _policy(max_tokens=8000, tail_tokens=1000)
    policy.api_input = 100
    assert policy.maybe_compact(heavy) is None, "估算幻觉不得触发"

    # ② 无实计 → 不决策（不猜测）
    policy2 = _policy(max_tokens=8000, tail_tokens=1000)
    assert policy2.maybe_compact(heavy) is None, "无实计不决策"

    # ③ 真实 ≥ hard → 触发（阈值实计化）
    policy2.api_input = 7000  # hard = 6400
    assert policy2.maybe_compact(heavy) is not None, "真实越 hard 应触发"

    # ④ resume 种子：持久化实计（UsageLedger）就地判定
    seeded = list(history)
    policy3 = _policy(
        max_tokens=8000, tail_tokens=1000,
        usage_provider=lambda: Usage(input_tokens=7000, output_tokens=10))
    assert policy3.maybe_compact(seeded) is not None, "种子回填应触发"
    assert policy3.api_input == 7000

    # ⑤ 防抖（机制）：**显式配 2** 时连续两次压缩后仍越 hard → 暂停；实计回落重置
    policy4 = _policy(max_tokens=8000, tail_tokens=1000,
                               max_consecutive_compactions=2)
    policy4.api_input = 7600  # ≥ hard（6400）且 ≥ force（7200）
    assert policy4.maybe_compact(heavy) is not None   # 第 1 次
    assert policy4.maybe_compact(heavy) is not None   # 第 2 次
    assert policy4.maybe_compact(heavy) is None and policy4._stuck, \
        "配 2 时：连续两次压缩后应暂停（防抖）"
    policy4.api_input = 100  # 真实回落
    assert policy4.maybe_compact(heavy) is None and not policy4._stuck, \
        "实计回落应重置防抖"

    # ⑤′ **默认 0 = 不防抖**（2026-10-19 用户裁定）：越 hard 就继续尝试压缩。
    # 旧默认 2 会**闩锁成永久停压**（压缩正是让实计回落的手段 ⇒ 停压后回不去）
    policy5 = _policy(max_tokens=8000, tail_tokens=1000)
    assert policy5.max_consecutive_compactions == 0
    policy5.api_input = 7600
    policy5.maybe_compact(heavy)
    policy5.maybe_compact(heavy)
    policy5.maybe_compact(heavy)
    assert policy5._stuck is False, "默认 0 ⇒ 不得防抖闩锁（旧默认 2 会永久停压）"
    print("✅ 单轨触发（估算不触发 / 无实计不决策 / 种子 / 防抖与默认不防抖）")


def test_estimated_usage_ignored():
    """0.8.0 单轨守卫：估算 usage 不参与决策（tail 权重 / 种子回填）。"""
    from deeparche.core.compaction import _fold_weight
    from deeparche.core.types import Usage

    # ① tail 权重：**任何** usage 都不当逐轮权重（口径 = 自身内容量）
    t = _turn("assistant", "短回复")
    assert _fold_weight(t) == estimate_turn_tokens(t), \
        "usage 不得作逐轮权重（估算与否皆然）"

    # ② 种子：估算 usage → 不回填、不决策（不猜测）
    seeded: list[Turn] = []
    for i in range(20):
        seeded.append(_turn("user", f"问题 {i} " + "内容" * 30))
        seeded.append(_turn("assistant", "回答" * 100))
    policy = _policy(
        max_tokens=8000, tail_tokens=1000,
        usage_provider=lambda: Usage(input_tokens=7000, estimated=True))
    assert policy.maybe_compact(seeded) is None and policy.api_input is None, \
        "估算种子不得触发决策"

    # ③ 同数据源、仅标记不同：真实 usage → 正常种子
    policy.usage_provider = lambda: Usage(input_tokens=7000)
    assert policy.maybe_compact(seeded) is not None and policy.api_input == 7000
    print("✅ 估算 usage 守卫（tail 权重回退 / 种子拒绝 / 真实种子正常）")


def test_compaction_clone_isolated():
    """clone：状态零共享、配置同源（0.7.2 子代理独立策略）。"""
    parent = _policy(max_tokens=1000, tail_tokens=100)
    parent.api_input = 999
    child = parent.clone()
    assert child.api_input is None, "克隆体不得继承运行状态"
    assert (child.max_tokens, child.tail_tokens) == (1000, 100)
    assert child.summarizer is parent.summarizer, "摘要器共享引用（无状态）"
    child.api_input = 500
    assert parent.api_input == 999 and child.api_input == 500, "状态互不污染"
    print("✅ clone（运行状态独立 / 配置与摘要器同源）")


def test_fold_weight_is_per_turn_content():
    """口径（2026-10-18 修复）：逐轮权重 = 该轮**自身内容量**。

    `UsageLedger` 是**调用级累计**（该回合所有 LLM 调用之和，只挂在回合末的
    assistant 轮上）——**无逐轮归属**，不得当逐轮权重。

    为什么（实测）：某会话末轮权重曾为 **2043260**（≈ 该会话累计 2.0M），
    而该轮自身内容仅 ~40 token ⇒ 与其余轮的估算值**量纲不一致**
    ⇒ tail 走向 / 折叠经济性 / pinned 判定三处排序全部失真。
    这与 `core/token_estimate` 已文档化的口径一致："API usage 是调用级聚合、
    无逐轮真实归属（工具轮无 usage），逐轮权重**只能近似**"。

    红证：把 `_fold_weight` 改回"usage 优先"，本用例必红。
    """
    from deeparche.core.compaction import _fold_weight
    from deeparche.core.types import Usage

    # 挂了大额累计 usage（+ 单次 usage）的**短轮**：权重仍 = 自身内容量
    t1 = _turn("assistant", "短回复")
    assert _fold_weight(t1) == estimate_turn_tokens(t1), \
        "调用级 usage 不得当逐轮权重（与其余轮量纲不一致）"
    # 同量纲、可比：内容越多权重越大
    t2 = _turn("assistant", "回答" * 100)
    assert _fold_weight(t2) > _fold_weight(t1), "权重须随自身内容单调"
    print("✅ 逐轮权重口径（= 自身内容量；调用级 usage 不参与排序）")


def test_compaction_loop_events():
    """loop 压缩事件成对（2026-08-17 C1——等待可视化）。

    背景：maybe_compact 同步阻塞（LLM 摘要生成在内部——过程静默——
    长会话必遇）。修复：压缩开始/结束 yield compaction 事件（成对——
    无论是否触发压缩）——展示层 spinner("压缩上下文…")。本测试锁定：
    ①成对（start 在 end 前）②触发压缩时含文本通知 ③未触发（返回
    None）也成对（end 收尾——spinner 不悬挂）。
    """
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class FakeCompaction:
        def __init__(self, result):
            self._result = result
            self.last_compaction = {}

        def maybe_compact(self, turns):
            # 返回原 turns（非 None = 触发压缩；类型正确——Turn 列表）。
            # 真实策略成功时必写 last_compaction（summary/tail 锚点）；
            # 窗口边界要求活动 turn 被 tail 覆盖。
            if self._result is None:
                return None
            self.last_compaction = {
                "summary": "fake-summary", "source": "model", "index": 1,
                "tail_start_id": turns[0].event_id,
                "pinned_ids": [], "prefix_ids": [],
            }
            return turns

    class FakeLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="答")
            yield StreamEvent(type="done", content="答")

    from deeparche.core.types import Turn, Part

    # 触发压缩（返回原 turns——非 None）
    src_turns = [Turn(role="user", parts=[Part(type="text", text="任务")])]
    loop = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                     tools=ToolRegistry(),
                     compaction=FakeCompaction(src_turns))
    events = [(e.type, e.delta) for e in loop.run_stream("任务")]
    si = events.index(("compaction", "start"))
    ei = events.index(("compaction", "end"))
    assert si < ei, "start 必须在 end 前（成对）"
    # 2026-10-17（存储 role 体系）：压缩的**用户可见提示**改走**内部记录**通道
    # （`internal_events.queue("compaction", …)`——用户可见、**模型不可见**）
    # ⇒ loop **不再**发 `text` 事件（此前它并入 assistant 正文 ⇒ 模型可见 +
    # 改文案会动缓存 + 重放与卡片重复）。展示层据 `compaction end` 事件入队。
    assert not any(t == "text" and "Compaction" in str(d)
                   for t, d in events), "压缩提示不应再走 text 事件（模型可见）"
    # 未触发压缩（返回 None）——仍成对（end 收尾——spinner 不悬挂）
    loop2 = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                      tools=ToolRegistry(), compaction=FakeCompaction(None))
    events2 = [(e.type, e.delta) for e in loop2.run_stream("任务")]
    assert ("compaction", "start") in events2 and \
        ("compaction", "end") in events2, "未压缩也成对（end 收尾）"
    assert events2.index(("compaction", "start")) < \
        events2.index(("compaction", "end"))
    print("✅ loop 压缩事件成对（触发/未触发——spinner 不悬挂）")


def test_compaction_stream_passthrough():
    """StreamSession 透传压缩事件（2026-08-17 C1——api 层不吞）。"""
    from deeparche.core.loop import AgentLoop
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent
    from deeparche.orch.service.stream import StreamSession

    class FakeCompaction:
        def maybe_compact(self, turns):
            return turns  # 触发

    class FakeLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="答")
            yield StreamEvent(type="done", content="答")

    loop = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                     tools=ToolRegistry(), compaction=FakeCompaction())
    ss = StreamSession(loop, "任务")
    types = [(e.type, e.delta) for e in ss]
    assert ("compaction", "start") in types and ("compaction", "end") in types, \
        f"压缩事件必须透传（不被 elif 链丢弃）: {types}"
    print("✅ StreamSession 透传压缩事件（展示层可消费）")


def test_summarizer_protocol_and_fail_closed():
    """Summarizer 协议锚：自定义摘要器生效；None 是失败（不机械折叠）。"""
    class _Custom(Summarizer):
        def summarize(self, messages, instructions=""):
            return SummaryResult("自定义摘要文本", SCHEMA_STATUS_SOFT_FALLBACK)

    class _NoneSummarizer(Summarizer):
        def summarize(self, messages, instructions=""):
            return None

    turns = []
    for i in range(30):
        turns.append(_turn("user", f"用户问题 {i}（这是一段较长的问题描述）" * 3))
        turns.append(_turn("assistant", f"助手回答 {i}" + "内容" * 80))
    snapshot = [(t.event_id, t.text) for t in turns]

    p1 = _policy(max_tokens=4096, tail_tokens=800, summarizer=_Custom())
    p1.api_input = 4000
    r1 = p1.maybe_compact(turns)
    assert r1 is not None
    text1 = "\n".join(t.text or "" for t in r1)
    assert "自定义摘要文本" in text1
    assert any(t.kind == COMPACTION_KIND and t.text == "自定义摘要文本"
               for t in r1)

    p2 = _policy(max_tokens=4096, tail_tokens=800,
                          summarizer=_NoneSummarizer())
    p2.api_input = 4000
    r2 = p2.maybe_compact(turns)
    assert r2 is None, "摘要失败必须 fail-closed"
    assert p2.stuck_reason == "summary_failed", p2.stuck_reason
    assert p2.last_summary is None and p2.last_compaction == {}
    assert [(t.event_id, t.text) for t in turns] == snapshot, "失败不得改 turns"
    print("✅ Summarizer 协议（自定义注入生效 / None → summary_failed）")


def test_compact_now_explicit_and_reasoned():
    """`/compact` = **用户显式要求**：只执行不决策；压不动时**如实归因**（2026-10-16）。

    语义分层：`maybe_compact`（自动）按真实 usage 阈值决策（系统替用户判断"要不要
    压"）；`compact_now`（显式）**不受任何阈值/经济性判断**，只受结构性约束。
    此前只返回 `None`，命令层一律报"无需压缩（消息太少）"——既替用户下了"无需"的
    判断，又**归因不准**（真实原因常是尾部覆盖全部 / 上下文窗口未配置）。
    """
    # ① 轮次不足 ⇒ 归因 no_turns
    p = _policy(max_tokens=4096, tail_tokens=800)
    out, why = p.compact_now([_turn("user", "只有一条")])
    assert out is None and why == "no_turns", (out, why)

    # ② **无实计也要能压**——显式命令不看阈值/usage（自动路径才"无实计不决策"）
    turns = []
    for i in range(30):
        turns.append(_turn("user", f"问题 {i}" * 20))
        turns.append(_turn("assistant", "回答" * 200))
    p2 = _policy(max_tokens=4096, tail_tokens=800)
    assert p2.api_input is None, "前置：无实计"
    out2, why2 = p2.compact_now(turns)
    assert out2 is not None, f"显式命令不得因无实计/阈值而拒绝: {why2}"
    assert any(t.kind == COMPACTION_KIND for t in out2)

    # ③ 手动/自动统一：tail_tokens 预算同样约束手动触发；预算盖住全部
    #    历史 ⇒ 没有可折叠区，如实返回 nothing_older（不再隐式忽略配置）。
    p3 = _policy(max_tokens=0, tail_tokens=10 ** 9, tail_turns=2)
    out3, why3 = p3.compact_now(turns)
    assert out3 is None and why3 == "nothing_older", (out3, why3)

    # ④ 会话本身太短（无更早内容）⇒ 归因 nothing_older（如实陈述）
    p4 = _policy(max_tokens=0, tail_tokens=10 ** 9)
    short = [_turn("user", "a"), _turn("assistant", "b"), _turn("user", "c")]
    out4, why4 = p4.compact_now(short)
    assert out4 is None and why4 == "nothing_older", (out4, why4)
    print("✅ /compact 显式语义（不看阈值/实计）+ 如实归因（no_turns / nothing_older）")


def test_compact_failure_leaves_context_intact():
    """N6（2026-10-16 用户硬要求）：压缩失败**绝不损坏上下文**。

    kilo 曾发生"压缩失败损坏上下文"事故 ⇒ 本项列为**硬不变量**：摘要器抛
    异常时 `context.turns` 与 `messages_log` 必须**逐字节不变**，且失败**可见**
    （不静默、不中断后续对话）。
    """
    from types import SimpleNamespace

    from deeparche.product.orch.actions.session import cmd_compact

    class _BoomPolicy:
        max_tokens = 100000

        def compact_now(self, turns):
            raise RuntimeError("摘要器炸了")

    turns = [_turn("user", "旧问题"), _turn("assistant", "旧回复")]
    log = [{"role": "user", "content": "旧问题"},
           {"role": "assistant", "content": "旧回复"}]
    snap_turns = [t.text for t in turns]
    snap_log = [dict(m) for m in log]
    emitted = []
    ctx = SimpleNamespace(
        context=SimpleNamespace(turns=turns),
        components=SimpleNamespace(compaction=_BoomPolicy()),
        messages_log=log,
        session_mgr=SimpleNamespace(save=lambda *a, **k: None),
        current_session_id="s",
        session=SimpleNamespace(system_message="sys", checkpoint={}),
        cost_tracker=None,
        emit=lambda text, level=None: emitted.append(text),
    )
    cmd_compact(ctx, "")

    assert ctx.context.turns is turns, "不得替换 turns 列表对象"
    assert [t.text for t in ctx.context.turns] == snap_turns, "上下文 turns 必须不变"
    assert ctx.messages_log == snap_log, "messages_log 必须不变"
    assert any("压缩失败" in t for t in emitted), f"失败必须可见: {emitted}"
    print("✅ 压缩失败不损坏上下文（N6——turns/messages_log 逐字节不变 + 失败可见）")


def test_compact_summary_failure_is_atomic():
    """/compact 摘要失败：不 apply/append/save，上下文与 session 不变。"""
    from types import SimpleNamespace

    from deeparche.product.orch.actions.session import cmd_compact

    class _FailPolicy:
        max_tokens = 100000

        def compact_now(self, turns):
            return None, "summary_failed"

    turns = [_turn("user", "旧问题"), _turn("assistant", "旧回复")]
    log = [{"role": "user", "content": "旧问题"},
           {"role": "assistant", "content": "旧回复"}]
    snap_turns = [(t.event_id, t.text) for t in turns]
    snap_log = [dict(m) for m in log]
    saves = []
    emitted = []
    ctx = SimpleNamespace(
        context=SimpleNamespace(turns=turns),
        components=SimpleNamespace(compaction=_FailPolicy()),
        messages_log=log,
        session_mgr=SimpleNamespace(save=lambda *a, **k: saves.append(1)),
        current_session_id="s",
        session=SimpleNamespace(system_message="sys", checkpoint={}),
        cost_tracker=None,
        emit=lambda text, level=None: emitted.append(text),
    )
    cmd_compact(ctx, "")
    assert ctx.context.turns is turns and \
        [(t.event_id, t.text) for t in turns] == snap_turns
    assert ctx.messages_log == snap_log
    assert saves == [], "失败不得 save_session"
    assert any("摘要生成失败" in t for t in emitted), emitted
    print("✅ /compact summary_failed：不 apply/append/save，上下文不变")


def test_compact_failure_clears_stale_summary_state():
    """/compact 尝试/失败清理 last_summary/last_compaction（PLAN-000479 D4）。

    上一次成功摘要不得在本次结构拒绝/摘要失败后残留；失败不显示“压缩完成”。
    """
    from types import SimpleNamespace

    from deeparche.product.orch.actions.session import cmd_compact

    class _FailPolicy:
        max_tokens = 100000

        def compact_now(self, turns):
            return None, "summary_failed"

    policy = _FailPolicy()
    policy.last_summary = "上一次成功的摘要（不得残留）"
    policy.last_compaction = {"summary": "上一次成功的摘要（不得残留）"}
    turns = [_turn("user", "旧问题"), _turn("assistant", "旧回复")]
    emitted = []
    ctx = SimpleNamespace(
        context=SimpleNamespace(turns=turns),
        components=SimpleNamespace(compaction=policy),
        messages_log=[{"role": "user", "content": "旧问题"},
                      {"role": "assistant", "content": "旧回复"}],
        session_mgr=SimpleNamespace(save=lambda *a, **k: None),
        current_session_id="s",
        session=SimpleNamespace(system_message="sys", checkpoint={}),
        cost_tracker=None,
        emit=lambda text, level=None: emitted.append(text),
    )
    cmd_compact(ctx, "")
    assert policy.last_summary is None, policy.last_summary
    assert policy.last_compaction == {}, policy.last_compaction
    assert not any("压缩完成" in t for t in emitted), emitted
    print("✅ /compact 失败清理旧摘要状态；不显示“压缩完成”")


def test_compact_apply_failure_clears_summary_and_context_intact():
    """/compact apply 失败：last_summary 为空，上下文/事件/落盘不变。"""
    from types import SimpleNamespace

    from deeparche.product.orch.actions.session import cmd_compact

    summary_text = "本次摘要正文（apply 失败不得保留）"

    class _ApplyFailPolicy:
        max_tokens = 100000

        def compact_now(self, turns):
            self.last_summary = summary_text
            self.last_compaction = {"index": 1, "source": "model",
                                    "summary": summary_text,
                                    "schema_status": "exact",
                                    "tail_count": 1, "pinned_msgs": []}
            return [Turn(role="user", kind=COMPACTION_KIND,
                         parts=[Part(type="text", text=summary_text)]),
                    turns[-1]], ""

    turns = [_turn("user", "旧问题"), _turn("assistant", "旧回复")]
    log = [{"role": "user", "content": "旧问题"},
           {"role": "assistant", "content": "旧回复"}]
    snap_turns = [(t.event_id, t.text) for t in turns]
    snap_log = [dict(m) for m in log]
    saves = []
    emitted = []

    def _fail_apply(info):
        raise RuntimeError("apply 失败")

    policy = _ApplyFailPolicy()
    ctx = SimpleNamespace(
        context=SimpleNamespace(turns=turns, apply_compaction=_fail_apply),
        components=SimpleNamespace(compaction=policy),
        messages_log=log,
        session_mgr=SimpleNamespace(
            save=lambda *a, **k: saves.append(1),
            save_index=lambda *a, **k: saves.append(1)),
        current_session_id="s",
        session=SimpleNamespace(system_message="sys", checkpoint={}),
        cost_tracker=None,
        emit=lambda text, level=None: emitted.append(text),
    )
    result = cmd_compact(ctx, "")
    assert result is not None and not result.ok, result
    assert policy.last_summary is None, policy.last_summary
    assert policy.last_compaction == {}, policy.last_compaction
    assert [(t.event_id, t.text) for t in turns] == snap_turns
    assert ctx.messages_log == snap_log, "apply 失败不得写摘要标记"
    assert saves == [], "apply 失败不得 save_session"
    assert any("压缩失败" in t for t in emitted), emitted
    assert not any("压缩完成" in t for t in emitted), emitted
    print("✅ /compact apply 失败：last_summary 为空；上下文/日志不变；不报成功")



def test_compaction_card_from_typed_field():
    """CMP-2A：卡片**只认 typed `compaction` 字段**（无 XML、无文本解析）。

    - 摘要正文来自 `field["summary"]`（纯文本）；
    - source 真值 model / 缺失即 unknown（不猜、不硬编码 auto）；
    - 旧 mechanical / 未知来源统一按 unknown 显示（不做特殊兼容分支）。
    """
    import contextlib
    import io

    from deeparche.core.compaction import compaction_mark
    from deeparche.product.cli.renderer import render_compaction_card

    # ① typed 字段（model）
    mark = compaction_mark({"index": 1, "source": "model",
                            "summary": "要点A\n要点B"})
    assert mark is not None
    assert (mark.index, mark.source) == (1, "model"), mark
    assert mark.body == "要点A\n要点B", repr(mark.body)

    # ② 缺 source ⇒ unknown（历史事件语义）
    mark2 = compaction_mark({"index": 2, "summary": "历史摘要"})
    assert mark2 is not None and mark2.index == 2, mark2
    assert mark2.source == "unknown", mark2
    assert mark2.body == "历史摘要", repr(mark2.body)

    # ③ 无字段 ⇒ None（普通消息走普通渲染）
    assert compaction_mark(None) is None
    assert compaction_mark({}) is None

    # ④ 卡片渲染：可辨识 + 正文可见（无任何 XML 标签）
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        render_compaction_card(mark)
    out = buf.getvalue()
    assert "上下文压缩 #1" in out, out
    assert "模型摘要" in out, out
    assert "要点A" in out, "摘要正文必须可见（不隐藏）"
    assert "<compaction-summary" not in out, out

    # ⑤ 旧 mechanical 不做特殊渲染：来源归一为 unknown
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        render_compaction_card(compaction_mark(
            {"index": 4, "source": "mechanical", "summary": "占位"}))
    rendered = buf2.getvalue()
    assert "来源未知" in rendered and "机械折叠" not in rendered, rendered

    # ⑥ C2：soft schema_status 可见（卡片标注结构降级）
    soft_mark = compaction_mark({"index": 3, "source": "model",
                                 "schema_status": "soft_fallback",
                                 "summary": "降级摘要"})
    assert soft_mark is not None and \
        soft_mark.schema_status == "soft_fallback", soft_mark
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        render_compaction_card(soft_mark)
    rendered_soft = buf3.getvalue()
    assert "soft_fallback" in rendered_soft and "未补段" in rendered_soft, \
        rendered_soft
    print("✅ typed 压缩卡片（纯摘要 · source 真值 · 无 XML/mechanical 分支）")


def test_d2_view_consistency_pinned_persisted():
    """D2（Phase 1 重写）：typed CompactionEvent 投影 ≡ 内核内存视图。"""
    from deeparche.core.compaction import CompactionPolicy, Summarizer
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    class _Fixed(Summarizer):
        def summarize(self, messages, instructions="", *, session=None):
            return SummaryResult("D2摘要", SCHEMA_STATUS_SOFT_FALLBACK)

    ctx = ContextManager("SYS")
    for i in range(12):
        ctx.add_user(f"用户事实 {i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="回答" * 300)]))
    policy = _policy(max_tokens=4096, tail_tokens=100,
                              summarizer=_Fixed())
    result, why = policy.compact_now(ctx.turns)
    assert result is not None, why
    memory = [t.text or "" for t in result]
    assert memory[0] == "D2摘要", f"摘要应在最前且为纯文本: {memory[:3]}"
    assert any("用户事实 0" in t for t in memory), f"pinned 应保留: {memory}"

    ctx.apply_compaction(policy.last_compaction)
    view = [t.text or "" for t in ctx.turns]
    assert view == memory, (
        f"D2：事件投影与内核视图必须逐条一致\n"
        f"  内核({len(memory)}) = {memory}\n  投影({len(view)}) = {view}")
    print("✅ D2 typed 投影一致（内存 ≡ EventLog 投影 · pinned 保留）")


def test_typed_marker_not_in_model_bytes():
    """CMP-2A：typed 标记不进 build_messages（模型字节只有纯摘要）。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    ctx.add_user("old")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="old-a")]))
    ctx.add_user("recent")
    recent_id = ctx.turns[-1].event_id
    ctx.apply_compaction({"summary": "纯摘要", "source": "model",
                          "tail_start_id": recent_id, "pinned_ids": [],
                          "prefix_ids": [], "index": 2})
    messages = ctx.build_messages(mark_sent=False)
    summary_msg = next(m for m in messages
                       if m.get("role") == "user" and m.get("content") == "纯摘要")
    assert "kind" not in summary_msg, summary_msg
    assert "compaction" not in summary_msg, summary_msg
    assert "<compaction-summary" not in summary_msg["content"]
    print("✅ typed 标记不进模型字节（build_messages 只有纯摘要）")


def test_tail_start_kernel_single_source_and_empty_storage():
    """视图锚点由内核单源给出：tail_start_id 必须是事件流中的稳定 ID。"""
    from deeparche.core.compaction import CompactionPolicy, Summarizer
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    class _Fixed(Summarizer):
        def summarize(self, messages, instructions="", *, session=None):
            return SummaryResult("坐标摘要", SCHEMA_STATUS_SOFT_FALLBACK)

    ctx = ContextManager("SYS")
    for i in range(12):
        ctx.add_user(f"任务约束 {i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="回答" * 300)]))
    policy = _policy(max_tokens=4096, tail_tokens=100,
                              summarizer=_Fixed())
    result, why = policy.compact_now(ctx.turns)
    assert result is not None, why
    lc = policy.last_compaction
    tail_id = lc.get("tail_start_id")
    assert tail_id, f"内核必须给出 tail_start_id: {lc}"
    assert any(t.event_id == tail_id for t in ctx.turns), tail_id
    ctx.apply_compaction(lc)
    texts = [t.text or "" for t in ctx.turns]
    assert "坐标摘要" in (texts[0] or ""), texts
    assert any("任务约束 11" in t for t in texts), texts
    print("✅ 视图锚点 = tail_start_id（内核单源 · 事件 ID 稳定）")


def test_g_single_caliber_guard():
    """G-口径单源：上下文规模**只有一个口径**（真实 usage → `CostTracker`）。

    用户 2026-10-16 指正：根因是**展示层不统一 / 渲染分叉**——我曾用
    `estimate_turn_tokens` 在 `/compact` 自拼 `token ≈ 51 → 96`，而成本行
    的 `ctx 12.9K/1.0M` 来自 `CostTracker.format_summary`（真实 usage）
    ⇒ 同一件事两套口径、两套渲染实现。本守卫机械锁死：展示层（`product/`）
    **不得**出现任何 token 估算调用。
    """
    from pathlib import Path

    import deeparche

    root = Path(deeparche.__file__).parent / "product"
    bad: list[str] = []
    for f in root.rglob("*.py"):
        for i, line in enumerate(
                f.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]          # 去注释（注释提及不算）
            for name in ("estimate_turn_tokens(", "estimate_tokens(",
                         "estimate_media_tokens("):
                if name in code:
                    bad.append(f"{f.relative_to(root)}:{i} → {name}")
    assert not bad, f"展示层不得自算 token（口径必须单源）: {bad}"
    print("✅ G-口径单源（product/ 下零 token 估算调用）")


def test_compaction_turn_predicate_is_typed():
    """CMP-2A：压缩轮判定只看 typed `Turn.kind`——不解析 XML/文本前缀。

    `_partition_fold` 必须 pin 带 typed 标记的摘要轮；普通用户消息即使
    内容像标签也不得被误判为摘要。
    """
    from pathlib import Path

    import deeparche.core.loop as lmod

    summary_turn = Turn(role="user", kind=COMPACTION_KIND,
                        parts=[Part(type="text", text="摘要正文")])
    plain_turn = _turn("user", "<compaction-summary>not a marker</compaction-summary>"
                       + "普通内容" * 200)
    turns = [summary_turn, plain_turn, _turn("assistant", "回答" * 200)]
    policy = _policy(max_tokens=4096, tail_tokens=1, pinned_user_tokens=1)
    # 小用户消息预算 1 ⇒ 长普通消息进 foldable；只有 typed 摘要判定能把
    # summary_turn 留在 pinned（文本标签不参与识别）。
    pinned, foldable = policy._partition_fold(turns, 1)
    assert summary_turn in pinned, [t.text[:24] for t in pinned]
    assert plain_turn in foldable, [t.text[:24] for t in foldable]

    src = Path(lmod.__file__).read_text(encoding="utf-8")
    assert '"<compaction-summary' not in src, \
        "core/loop.py 不得硬编码 XML 标记字面量"
    print("✅ typed 压缩轮判定（摘要被 pin · 文本标签不参与识别）")


def test_p0_4_soft_ratio_has_visible_effect():
    """P0-4：`soft_ratio` 必须有**可见消费者**（此前只有内部标志、无效果）。

    `_soft_noticed` 此前只写不读（唯一读者是测试）⇒ 配置面（`/config`/banner/
    校验/示例 toml）齐全却**行为零效果**。修法：公开只读属性 `soft_exceeded`
    + `core/loop.py` 首次跨阈值产出 `warn` 事件（事件流不进消息字节）。
    """
    from pathlib import Path

    import deeparche.core.loop as lmod

    policy = _policy(max_tokens=1000, soft_ratio=0.5, hard_ratio=0.8)
    turns = [_turn("user", "a"), _turn("assistant", "b")]

    # ① 越过 soft、未越 hard ⇒ 置位（供展示层消费）
    policy.api_input = 600
    assert policy.maybe_compact(turns) is None
    assert policy.soft_exceeded is True, "跨软阈值必须置位"

    # ② 回到安全区 ⇒ 复位
    policy.api_input = 100
    policy.maybe_compact(turns)
    assert policy.soft_exceeded is False, "回到安全区必须复位"

    # ③ 文案与分支存在（loop 侧的唯一消费者）
    assert "compaction_soft_notice" in lmod.DEFAULT_LOOP_MESSAGES, \
        "软阈值提示文案必须存在（可经 [prompts].loop_messages 覆盖）"
    src = Path(lmod.__file__).read_text(encoding="utf-8")
    assert "not _soft_before" in src, \
        "loop 必须**真的消费** soft_exceeded（仅有 getattr 探测不算——需有消费分支）"
    print("✅ P0-4 soft_ratio 有可见消费者（soft_exceeded + warn 事件文案）")


def test_a6_skip_reasons_single_source():
    """A6（2026-10-16）：压缩阻塞原因集**单源**——命令层文案表必须完整对齐。

    `_compact` 的 docstring 曾写 `tail_covers_all`（实现返回 `nothing_older`）
    ⇒ 文档漂移；命令层 `_COMPACT_SKIP_TEXT` 是手写映射 ⇒ 新增原因会静默落进
    兜底文案。本测试锁死两者与 `COMPACT_SKIP_REASONS` 一致。
    """
    from deeparche.core.compaction import (COMPACT_SKIP_REASONS,
                                          COMPACT_SKIP_TEXT)
    from deeparche.product.orch.actions import session as _sess

    assert set(COMPACT_SKIP_TEXT) == set(COMPACT_SKIP_REASONS), (
        "文案表必须与原因集逐项对应："
        f"缺 {sorted(set(COMPACT_SKIP_REASONS) - set(COMPACT_SKIP_TEXT))} / "
        f"多 {sorted(set(COMPACT_SKIP_TEXT) - set(COMPACT_SKIP_REASONS))}")
    assert _sess.COMPACT_SKIP_TEXT is COMPACT_SKIP_TEXT, \
        "命令面必须**引用**内核单源（不得自留副本——2026-10-18 下沉）"
    assert "tail_covers_all" not in COMPACT_SKIP_REASONS, "不得保留文档漂移的旧名"
    print(f"✅ A6 原因集单源（{len(COMPACT_SKIP_REASONS)} 项 · 文案表 core 单源共用）")


def test_compaction_event_tail_anchor():
    """typed CompactionEvent 的 tail_start_id 锚定 recent；折叠区不回视图。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager("SYS")
    ctx.add_user("旧问题 1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="旧回复 1")]))
    ctx.add_user("旧问题 2")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="旧回复 2")]))
    ctx.add_user("最近的问题")
    recent = ctx.turns[-1].event_id
    ctx.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="最近的回答")]))
    ctx.apply_compaction({"summary": "摘要", "source": "model",
                          "tail_start_id": recent,
                          "pinned_ids": [], "prefix_ids": [], "index": 1})
    view = [t.text or "" for t in ctx.turns]
    assert view[0] == "摘要", view
    assert "最近的问题" in view and "最近的回答" in view, view
    assert not any("旧问题" in t for t in view), view
    print("✅ typed 摘要锚定 recent（视图 = 摘要 + recent；折叠区不回视图）")


def test_tail_rounds_and_zero_tail():
    """T>0 保留完整回合；T=0 空闲 summary-only；手动与自动同配置。"""
    turns = []
    for i in range(10):
        turns.append(_turn("user", f"问题{i}"))
        turns.append(_turn("assistant", f"回答{i} " + "内容" * 200))

    # T=2：token 预算再小也不得削减基础回合
    p = _policy(max_tokens=100000, tail_tokens=1, tail_turns=2,
                pinned_user_policy="none")
    p.api_input = 99000
    out = p.maybe_compact(turns)
    assert out is not None, "越 hard 应触发压缩"
    texts = [t.text or "" for t in out]
    assert any("回答9" in t for t in texts), texts
    assert any("回答8" in t for t in texts), f"tail_turns=2 应保留最近 2 回合: {texts}"
    assert not any("回答7" in t for t in texts), f"更早回合应进折叠区: {texts}"

    # T=1：只保最近 1 回合
    p1 = _policy(max_tokens=100000, tail_tokens=1, tail_turns=1,
                 pinned_user_policy="none")
    p1.api_input = 99000
    t1 = [t.text or "" for t in p1.maybe_compact(turns)]
    assert any("回答9" in t for t in t1), t1
    assert not any("回答8" in t for t in t1), f"tail_turns=1 只保 1 回合: {t1}"

    # 手动 /compact 与自动使用同一 tail_turns=2（不再隐式只留 1 条）
    pe = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="none")
    oute, why = pe.compact_now(turns)
    assert oute is not None, why
    te = [t.text or "" for t in oute]
    assert any("回答8" in t for t in te) and any("回答9" in t for t in te), \
        f"手动 /compact 必须遵守 tail_turns=2: {te}"
    assert not any("回答7" in t for t in te), te

    # T=0 空闲（末条 assistant 已完成）且 none ⇒ summary-only
    p0 = _policy(max_tokens=100000, tail_tokens=1, tail_turns=0,
                 pinned_user_policy="none")
    p0.api_input = 99000
    out0 = p0.maybe_compact(turns)
    t0 = [t.text or "" for t in out0]
    assert out0 is not None and not any("回答9" in t for t in t0), \
        f"空闲 T=0 应 summary-only: {t0}"
    assert p0.last_compaction["tail_count"] == 0
    print("✅ T>0 完整回合 / T=0 空闲 summary-only / 手动自动同配置")


def test_short_tail_boundary_nothing_older():
    """T 是硬下界：完整回合不足时不压缩，保留现有回合。"""
    def rounds(n: int) -> list[Turn]:
        turns: list[Turn] = []
        for i in range(n):
            turns += [_turn("user", f"短问{i}"), _turn("assistant", f"短答{i}")]
        return turns

    # 1 个完整回合 + T=2：_compact 与 maybe_compact 都返回 nothing_older
    one = rounds(1)
    p = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                pinned_user_policy="recent", economy_min_tokens=0)
    out, why = p._compact(one, force=True)
    assert out is None and why == "nothing_older", (out, why)
    assert p.last_summary is None and p.last_compaction == {}
    p2 = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="recent", economy_min_tokens=0)
    p2.api_input = 99000
    assert p2.maybe_compact(one) is None
    assert p2.stuck_reason == "nothing_older"
    assert p2.last_summary is None and p2.last_compaction == {}
    # 手动 /compact 同一语义
    p3 = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="recent")
    out3, why3 = p3.compact_now(one)
    assert out3 is None and why3 == "nothing_older", (out3, why3)
    assert p3.last_summary is None

    # 2 个完整回合 + T=3：同样 nothing_older
    p4 = _policy(max_tokens=100000, tail_tokens=0, tail_turns=3,
                 pinned_user_policy="recent")
    out4, why4 = p4._compact(rounds(2), force=True)
    assert out4 is None and why4 == "nothing_older", (out4, why4)

    # 3 个完整回合 + T=2：正常压缩，保留最近 2 个完整回合
    p5 = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="recent", economy_min_tokens=0)
    out5, why5 = p5._compact(rounds(3), force=True)
    assert out5 is not None, why5
    texts = [t.text or "" for t in out5]
    assert any("短答2" in t for t in texts), texts
    assert any("短答1" in t for t in texts), texts
    assert not any("短答0" in t for t in texts), texts
    assert p5.last_compaction["tail_count"] == 4
    print("✅ 短会话 T 硬下界（1/2 回合 nothing_older；3 回合 T=2 正常）")


def test_pinned_user_policy_matrix_and_summary_input():
    """policy all/recent/none、P 上限、R 不重叠、摘要输入 = Foldable。"""
    turns = []
    for i in range(15):
        turns.append(_turn("user", f"用户问题{i}"))
        turns.append(_turn("assistant", f"助手回答{i}"))
    common = dict(max_tokens=100000, tail_tokens=0, tail_turns=2,
                  economy_min_tokens=0)
    outs = {}
    for policy, recent in (("none", 0), ("all", 0),
                           ("recent", 10), ("recent", 99)):
        p = _policy(pinned_user_policy=policy,
                    pinned_user_recent=recent, **common)
        out, why = p._compact(turns, force=True)
        assert out is not None, why
        outs[(policy, recent)] = (out, p.last_compaction)
    assert outs[("none", 0)][1]["pinned"] == 0
    assert outs[("all", 0)][1]["pinned"] == 13
    assert outs[("recent", 10)][1]["pinned"] == 10
    assert outs[("recent", 99)][1]["pinned"] == 13
    recent_texts = [t.text or "" for t in outs[("recent", 10)][0]]
    assert any("用户问题3" in t for t in recent_texts), recent_texts
    assert not any("用户问题0" in t for t in recent_texts), recent_texts
    # R 的最后 2 个 user 不能同时进入 PinnedUser（否则重复）
    pinned_texts = [m.get("content", "") for m in
                    outs[("recent", 10)][1]["pinned_msgs"]]
    assert not any("用户问题13" == t or "用户问题14" == t
                   for t in pinned_texts), pinned_texts
    assert any("用户问题13" in t for t in recent_texts), recent_texts
    assert any("用户问题14" in t for t in recent_texts), recent_texts

    # 摘要输入严格 = Foldable：不含 PinnedUser / R
    rec = _RecordingSummarizer()
    p = _policy(pinned_user_policy="recent", pinned_user_recent=10,
                summarizer=rec, **common)
    out, why = p._compact(turns, force=True)
    assert out is not None, why
    summary_users = [m.get("content", "") for m in rec.messages
                     if m.get("role") == "user"]
    assert any("用户问题0" in t for t in summary_users), summary_users
    assert not any("用户问题3" in t for t in summary_users), summary_users
    assert not any("用户问题13" in t for t in summary_users), summary_users

    # 超单条 cap 的 user 不 pin，recent 继续向更早补足
    cap_turns = []
    for i in range(6):
        text = "超长" * 200 if i == 3 else f"短问{i}"
        cap_turns += [_turn("user", text), _turn("assistant", f"答{i}")]
    pc = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="recent", pinned_user_recent=2,
                 pinned_user_tokens=10, economy_min_tokens=0)
    out, why = pc._compact(cap_turns, force=True)
    assert out is not None, why
    chosen = [m.get("content", "") for m in pc.last_compaction["pinned_msgs"]]
    assert len(chosen) == 2 and all("超长" not in t for t in chosen), chosen
    assert any("短问1" in t for t in chosen), chosen
    assert any("短问2" in t for t in chosen), chosen
    print("✅ pinned policy matrix（none/all/recent/P 上限/不重叠/摘要输入/cap 补足）")


def test_tail_zero_inflight_and_event_replay():
    """T=0 的 S：空闲/当前 user/工具批次/最终 assistant；事件回放不丢 S。"""
    from deeparche.core.context import ContextManager

    def build(*, with_tool: bool = False):
        ctx = ContextManager("SYS")
        ctx.ensure_epoch("SYS", [])
        ctx.add_user("历史问题")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="历史回答")]))
        ctx.add_user("当前问题")
        if with_tool:
            ctx.add_assistant(Turn(role="assistant", parts=[
                Part(type="tool_call", tool_call_id="c1",
                     tool_name="fake_read", tool_arguments={})]))
            ctx.add_tool_result("c1", "fake_read", "文件内容")
        return ctx

    def compact(ctx):
        p = _policy(max_tokens=100000, tail_tokens=0, tail_turns=0,
                    pinned_user_policy="none", economy_min_tokens=0)
        out, why = p._compact(ctx.turns, force=True)
        assert out is not None, why
        ctx.apply_compaction(p.last_compaction)
        return p, ctx.turns

    # 当前 user 未回答：summary + 当前 user
    p, view = compact(build())
    texts = [t.text or "" for t in view]
    assert any("当前问题" in t for t in texts)
    assert not any("历史回答" in t for t in texts)
    assert p.last_compaction["tail_count"] == 1
    assert p.last_compaction["tail_start_id"] is not None

    # 在途工具批次：summary + user/tool 完整批次
    p, view = compact(build(with_tool=True))
    roles = [t.role for t in view]
    assert roles[0] == "user" and roles[1:] == ["user", "assistant", "tool"], roles
    assert view[-1].parts[0].tool_result == "文件内容"
    assert p.last_compaction["tail_count"] == 3

    # 空闲（末条普通 assistant 最终文本）：summary-only
    ctx = build()
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="当前回答")]))
    p, view = compact(ctx)
    assert len(view) == 1 and view[0].kind == COMPACTION_KIND, \
        [t.text for t in view]
    assert p.last_compaction["tail_count"] == 0
    assert p.last_compaction["tail_start_id"] is None
    print("✅ T=0 S（当前 user / 完整工具批次 / 空闲 summary-only；回放保留 S）")


def test_compaction_after_summary_only_then_active_users():
    """R1 回归：已压缩视图 + 在途 user 的第二次 /compact 不得抛 ContextWindowError。

    目标场景（OUT-000816 / PLAN-000479 WP1）：
    A 先空闲压缩（summary-only 候选，无在途 S）；
    B 追加 4 条 active user（无 completed assistant）；
    C 第二次 compact_now 成功；
    D apply_compaction 不抛 ContextWindowError；
    E 事件/内存 turns/投影一致；真实活动 S 完整保留，且不进入摘要输入。
    """
    from deeparche.core.context import KIND_COMPACTION, ContextManager

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    for i in range(6):
        ctx.add_user(f"历史问题{i}" + "（历史内容）" * 8)
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="text", text=f"历史回答{i}" + "内容" * 20)]))

    # A. 空闲压缩：无在途回合（最后是 completed assistant）。
    assert inflight_start(ctx.turns) == len(ctx.turns)
    p1 = _policy(max_tokens=4096, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="none")
    first, why1 = p1.compact_now(ctx.turns)
    assert first is not None, why1
    ctx.apply_compaction(p1.last_compaction)
    assert [t.kind for t in ctx.turns].count(COMPACTION_KIND) == 1

    # B. 追加 4 条 active user（无 assistant ⇒ 整个后缀都是在途 S）。
    for i in range(4):
        ctx.add_user(f"活动用户{i}")
    active = [f"活动用户{i}" for i in range(4)]
    active_ids = [t.event_id for t in ctx.turns
                  if (t.text or "") in active]
    assert len(active_ids) == 4, active_ids
    before = ctx.turns
    assert inflight_start(before) == before.index(
        next(t for t in before if (t.text or "") == "活动用户0"))

    # C. 第二次 /compact 成功，且 tail 完整覆盖活动 S。
    rec = _RecordingSummarizer()
    p2 = _policy(max_tokens=4096, tail_tokens=0, tail_turns=2,
                 pinned_user_policy="none", summarizer=rec)
    second, why2 = p2.compact_now(ctx.turns)
    assert second is not None, why2
    assert p2.last_compaction["tail_count"] == 4, p2.last_compaction
    assert p2.last_compaction["tail_start_id"] == active_ids[0], \
        p2.last_compaction["tail_start_id"]
    tail_index = next(i for i, t in enumerate(before)
                      if t.event_id == p2.last_compaction["tail_start_id"])
    assert tail_index <= inflight_start(before) < len(before), \
        (tail_index, inflight_start(before), len(before))
    # 活动 S 不进入摘要输入；上一轮 retained tail 的前半段进入折叠。
    blob = json.dumps(rec.messages, ensure_ascii=False)
    assert "活动用户" not in blob, blob
    assert "历史问题4" in blob or "历史问题5" in blob, blob

    # D. apply 不抛 ContextWindowError。
    event_id = ctx.apply_compaction(p2.last_compaction)

    # E. 事件/投影/回放一致：视图 = 新摘要 + 4 条活动 user（逐字）。
    view = ctx.turns
    assert [t.text for t in view if t.kind == COMPACTION_KIND] == ["测试摘要"]
    assert [t.text for t in view if (t.text or "") in active] == active
    assert len(view) == 5, [t.text for t in view]
    events = [e for e in ctx.events if e.kind == KIND_COMPACTION]
    assert len(events) == 2, [e.kind for e in ctx.events]
    assert events[-1].event_id == event_id
    assert events[-1].payload["tail_start_id"] == active_ids[0]
    replay = ContextManager.from_events(
        "SYS", [e.to_dict() for e in ctx.events])
    assert [t.text for t in replay.turns
            if t.kind == COMPACTION_KIND] == ["测试摘要"]
    assert [t.text for t in replay.turns
            if (t.text or "") in active] == active
    print("✅ 空闲压缩 + 4 条在途 user：第二次 compact/apply 不抛错；S 完整保留")


def test_compaction_marker_after_last_assistant_is_boundary():
    """marker 位于最后 assistant 之后：它是完成边界，不是在途回合起点。

    - `inflight_start([user, assistant, marker])` = 3（marker 后无 S）；
    - 仅 marker 的视图上再次 apply（无 tail）不得误判“活动回合不可 evict”；
    - summary-only 视图 + 4 条 active user：第二次 /compact 必须如实
      nothing_older，不得把 active user 的任意前缀折进摘要。
    """
    from deeparche.core.context import ContextManager

    marker = Turn(role="user", kind=COMPACTION_KIND,
                  parts=[Part(type="text", text="摘要")])
    assert inflight_start([_turn("user", "旧问"),
                           _turn("assistant", "旧答"), marker]) == 3
    assert inflight_start([marker, _turn("user", "活动0")]) == 1

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    for i in range(4):
        ctx.add_user(f"历史问题{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"历史回答{i}")]))
    p = _policy(max_tokens=4096, tail_tokens=0, tail_turns=0,
                pinned_user_policy="none")
    first, why = p.compact_now(ctx.turns)
    assert first is not None, why
    ctx.apply_compaction(p.last_compaction)
    assert [t.kind for t in ctx.turns] == [COMPACTION_KIND]

    # marker-only 视图上再次 apply（无 tail）：旧实现 inflight=0 会误拒。
    event_id = ctx.apply_compaction({
        "summary": "第二摘要", "source": "model", "index": 2,
        "schema_status": SCHEMA_STATUS_SOFT_FALLBACK,
        "tail_start_id": None, "pinned_ids": [], "prefix_ids": [],
        "folded": 1, "pinned": 0,
    })
    assert event_id
    assert [t.text for t in ctx.turns if t.kind == COMPACTION_KIND] == ["第二摘要"]

    for i in range(4):
        ctx.add_user(f"活动用户{i}")
    assert inflight_start(ctx.turns) == 1
    for tail_turns in (2, 0):
        rec = _RecordingSummarizer()
        p2 = _policy(max_tokens=4096, tail_tokens=0, tail_turns=tail_turns,
                     pinned_user_policy="none", summarizer=rec)
        out, why2 = p2.compact_now(ctx.turns)
        assert out is None and why2 == "nothing_older", (tail_turns, out, why2)
        assert rec.messages == [], "在途 user 不得进入摘要请求"
        assert p2.last_compaction == {}
    print("✅ marker 在最后 assistant 之后 = 完成边界；在途 user 不被折叠")


def test_compaction_unclosed_tool_batch_structural_refusal():
    """未闭合工具批次：请求摘要前结构拒绝；闭合后整个 S（含批次）保留。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    for i in range(4):
        ctx.add_user(f"历史问题{i}" + "（历史）" * 10)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"历史回答{i}")]))
    ctx.add_user("当前问题")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="fake_read",
        tool_arguments={"path": "a.py"})]))

    rec = _RecordingSummarizer()
    p = _policy(max_tokens=4096, tail_tokens=0, tail_turns=2,
                pinned_user_policy="none", summarizer=rec)
    before_events = [(e.event_id, e.kind) for e in ctx.events]
    before_turns = [t.to_dict() for t in ctx.turns]
    out, why = p.compact_now(ctx.turns)
    assert out is None and why == "unclosed_batch", (out, why)
    assert rec.messages == [], "结构拒绝不得发送摘要请求"
    assert p.last_summary is None and p.last_compaction == {}
    assert [(e.event_id, e.kind) for e in ctx.events] == before_events
    assert [t.to_dict() for t in ctx.turns] == before_turns

    # 闭合批次（结果到达）后：整个活动 S 逐字保留，apply 不抛错。
    ctx.add_tool_result("c1", "fake_read", "文件内容")
    out2, why2 = p.compact_now(ctx.turns)
    assert out2 is not None, why2
    assert p.last_compaction["tail_count"] == 5, p.last_compaction
    assert [t.role for t in out2] == [
        "user", "user", "assistant", "user", "assistant", "tool"], out2
    assert out2[-3].text == "当前问题" and out2[-1].parts[0].tool_result == "文件内容"
    event_id = ctx.apply_compaction(p.last_compaction)
    view = ctx.turns
    assert [t.role for t in view] == [
        "user", "user", "assistant", "user", "assistant", "tool"]
    assert view[0].kind == COMPACTION_KIND
    assert view[-3].text == "当前问题"
    assert view[-1].parts[0].tool_result == "文件内容"
    events = [e for e in ctx.events if e.kind == "sys_compaction"]
    assert events and events[-1].event_id == event_id
    print("✅ 未闭合批次请求前结构拒绝（无摘要/无事件）；闭合后批次整体保留")


def test_compaction_consecutive_twice_no_error():
    """连续两次 /compact：第二次如实结构跳过，不抛 ContextWindowError。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    for i in range(6):
        ctx.add_user(f"历史问题{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"历史回答{i}" + "内容" * 20)]))
    p = _policy(max_tokens=4096, tail_tokens=0, tail_turns=2,
                pinned_user_policy="none")
    first, why = p.compact_now(ctx.turns)
    assert first is not None, why
    ctx.apply_compaction(p.last_compaction)
    before_turns = [t.to_dict() for t in ctx.turns]
    before_events = [(e.event_id, e.kind) for e in ctx.events]

    second, why2 = p.compact_now(ctx.turns)
    assert second is None and why2 == "nothing_older", (second, why2)
    assert [t.to_dict() for t in ctx.turns] == before_turns
    assert [(e.event_id, e.kind) for e in ctx.events] == before_events

    # T=0 后视图只剩 marker：第二次 /compact 如实 no_turns（不抛错）。
    ctx2 = ContextManager("SYS")
    ctx2.ensure_epoch("SYS", [])
    for i in range(4):
        ctx2.add_user(f"问题{i}")
        ctx2.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"回答{i}")]))
    p0 = _policy(max_tokens=4096, tail_tokens=0, tail_turns=0,
                 pinned_user_policy="none")
    r1, why3 = p0.compact_now(ctx2.turns)
    assert r1 is not None, why3
    ctx2.apply_compaction(p0.last_compaction)
    assert [t.kind for t in ctx2.turns] == [COMPACTION_KIND]
    r2, why4 = p0.compact_now(ctx2.turns)
    assert r2 is None and why4 == "no_turns", (r2, why4)
    print("✅ 连续两次 /compact（T>0 nothing_older / T=0 no_turns；无异常）")


def test_tail_tokens_extends_complete_rounds_only():
    """tail_tokens=0 不吸收旧 tail；>0 只向前扩完整回合，不削减 R_base。"""
    turns = []
    for i in range(6):
        turns += [_turn("user", f"u{i}"), _turn("assistant", f"a{i}")]

    def tail_count(tokens: int) -> int:
        p = _policy(max_tokens=100000, tail_tokens=tokens, tail_turns=1,
                    pinned_user_policy="none", economy_min_tokens=0)
        out, why = p._compact(turns, force=True)
        assert out is not None, why
        return p.last_compaction["tail_count"]

    assert tail_count(0) == 2          # 只 R_base（u5/a5）
    assert tail_count(10) == 2         # 不足一个完整回合：不扩
    assert tail_count(20) == 4         # 扩一个完整回合（u4/a4）
    p = _policy(max_tokens=100000, tail_tokens=1, tail_turns=1,
                pinned_user_policy="none", economy_min_tokens=0)
    out, why = p._compact(turns, force=True)
    texts = [t.text or "" for t in out]
    assert any("a5" == t for t in texts), texts
    assert not any("a4" == t for t in texts), texts
    print("✅ tail_tokens=0 不追加；>0 只扩完整回合；R_base 不被削减")


def test_notice_counts_as_user_boundary_and_pin():
    """notice 保持当前 role=user 口径：计入 F/R 与 pinned 选择。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u0")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a0")]))
    ctx.append_control("sys_notice", {"text": "通知"})
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a1")]))
    ctx.add_user("u2")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="a2")]))
    p = _policy(max_tokens=100000, tail_tokens=0, tail_turns=2,
                pinned_user_policy="recent", pinned_user_recent=10,
                economy_min_tokens=0)
    out, why = p._compact(ctx.turns, force=True)
    assert out is not None, why
    texts = [t.text or "" for t in out]
    assert any("通知" in t for t in texts), texts
    assert p.last_compaction["pinned"] == 2, p.last_compaction
    ctx.apply_compaction(p.last_compaction)
    assert any(t.text == "通知" for t in ctx.turns), [t.text for t in ctx.turns]
    print("✅ notice 当前 role=user 口径（F/R 与 pinned 均一致）")


def test_cmd_compact_persists_session():
    """B5 回归（2026-10-16 实测）：`/compact` 必须**落盘**——此前只改内存。

    缺陷：本命令替换 `context.turns` + 往内存 `messages_log` 追加摘要标记，
    但**无 save_session** ⇒ 重启后会话文件仍是压缩前（实测：命令报
    "17 → 7 消息"，而落盘日志仍 17 条、压缩标记 0 个）⇒ 手动压缩白做。
    对照 `/revert`：回滚路径本就 save_session。
    """
    from types import SimpleNamespace

    from deeparche.product.orch.actions.session import cmd_compact

    summary_text = "模型写的摘要正文"

    class _Policy:
        max_tokens = 100000

        def compact_now(self, turns):
            # 与内核契约一致：成功时才写尝试级摘要状态（命令在尝试开始会
            # 先清理；此处必须重新写入，否则视为无摘要元信息）。
            self.last_summary = summary_text
            # 内核在每次 `_compact` 后必给出 typed 压缩信息——展示层据此落盘，
            # 不得反推（CMP-2A：纯摘要 + source/index + 视图锚点）。
            self.last_compaction = {"index": 1, "source": "model",
                                    "summary": summary_text,
                                    "tail_count": 1, "pinned_msgs": []}
            return [Turn(role="user", kind=COMPACTION_KIND,
                         parts=[Part(type="text", text=summary_text)]),
                    turns[-1]], ""

    saved = {}

    class _Mgr:
        """事件感知 fake（P4 选项 A）：save_index 记录（不再有 save 兜底）。"""

        def save_index(self, sid, **kw):
            saved["sid"] = sid
            saved["kw"] = kw
            return None

    emitted = []
    ctx = SimpleNamespace(
        context=SimpleNamespace(turns=[_turn("user", "旧问题"),
                                       _turn("assistant", "旧回复"),
                                       _turn("user", "新问题")],
                                apply_compaction=lambda info: None,
                                # 事件真源标记（save_session 走 save_index 分支）
                                event_journal=object()),
        components=SimpleNamespace(compaction=_Policy()),
        messages_log=[{"role": "user", "content": "旧问题"},
                      {"role": "assistant", "content": "旧回复"},
                      {"role": "user", "content": "新问题"}],
        session_mgr=_Mgr(),
        current_session_id="sess-1",
        session=SimpleNamespace(system_message="sys", checkpoint={}),
        cost_tracker=None,
        emit=lambda text, level=None: emitted.append(text),
    )
    cmd_compact(ctx, "")

    assert saved, "B5：/compact 必须落盘（save_index）——否则重启后压缩白做"
    assert saved["sid"] == "sess-1", saved
    # 事件真源：messages_log 是写索引前的内容真源（索引只存 count/meta）
    assert any((m.get("compaction") or {}).get("index") == 1
               for m in ctx.messages_log), \
        f"落盘日志必须含 typed 压缩字段: {ctx.messages_log}"
    assert any((m.get("content") or "") == summary_text
               for m in ctx.messages_log), ctx.messages_log
    assert len(ctx.messages_log) == 4, \
        f"落盘日志 = 原 3 条 + 摘要标记: {ctx.messages_log}"
    assert any("压缩完成" in t for t in emitted), emitted
    # D7 摘要可见（B4 回归）：摘要正文与前后 token 必须可见
    assert any("模型写的摘要正文" in t for t in emitted), \
        f"摘要正文必须展示: {emitted}"
    # 渲染分叉守卫（2026-10-16 用户指正）：本命令**不得**自算 token——
    # 上下文规模只有一个口径（真实 usage → 每轮成本行）
    assert not any("token ≈" in t for t in emitted), \
        f"不得自拼估算 token（展示层分叉）: {emitted}"
    assert any("视图构成" in t for t in emitted), f"结构事实应可见: {emitted}"
    print("✅ /compact 落盘 + 摘要可见（B5/B4 回归）")


def test_compaction_defaults_single_source():
    """A（2026-10-16 审计）：压缩默认值**唯一声明点** + 未配置时取值逐字不变。

    背景：同一批数字此前声明在 **5 处**——`CompactionPolicy.__init__` /
    `orch/bootstrap.BuildConfig` / `product/orch/config.SessionConfig` /
    同文件 `resolve_session_config` 解析器 / `RuntimeConfig`——改一处不改其余
    ⇒ 静默漂移（产品层自述"数值默认唯一来源是域代码"却未遵守）。
    现唯一声明点 = `core/compaction.py` 模块级 `DEFAULT_*`，其余四处引用。

    判据：
    ① 常量 == **改造前的字面量**（零行为变化）；本表就是历史口径的见证——
       要改默认值必须显式改这里，不允许漂移悄悄发生；
    ② 三处声明点（BuildConfig / SessionConfig / RuntimeConfig）与策略实例
       四方同值（单源真的被引用，而不是"常量写了但没人用"）；
    ③ 产品解析路径未配置 toml ⇒ 逐字落回同一批值。
    """
    from deeparche.orch.bootstrap import BuildConfig
    from deeparche.product.orch.config import (
        RuntimeConfig,
        SessionConfig,
        resolve_session_config,
    )

    # ① 历史口径（2026-10-16 单源收口前的逐字值）
    assert (DEFAULT_SOFT_RATIO, DEFAULT_HARD_RATIO,
            DEFAULT_FORCE_RATIO) == (0.5, 0.8, 0.9)
    assert DEFAULT_TAIL_TOKENS == 0
    assert DEFAULT_TAIL_TURNS == 2
    assert DEFAULT_PINNED_USER_POLICY == "recent"
    assert DEFAULT_PINNED_USER_RECENT == 10
    assert DEFAULT_ECONOMY_MIN_TOKENS == 0
    # 2026-10-19（用户裁定）：0 = **不限**（原"0 = 不 pin"语义已反转）
    assert DEFAULT_PINNED_USER_TOKENS == 0
    assert DEFAULT_PINNED_WINDOW_FRAC == 0.0
    assert DEFAULT_TAIL_WINDOW_FRAC == 0.5
    # 2026-10-19（用户裁定）：防抖上限提配置面——0 = 不限（默认）
    assert DEFAULT_MAX_CONSECUTIVE_COMPACTIONS == 0

    # ② 四方同值
    p, b = _policy(), BuildConfig()
    s, r = SessionConfig(), RuntimeConfig()
    assert (p.soft_ratio, p.hard_ratio, p.force_ratio) == (
        b.compact_soft, b.compact_hard, b.compact_force) == (
        s.compact_soft, s.compact_hard, s.compact_force) == (
        r.compact_soft, r.compact_hard, r.compact_force) == (
        DEFAULT_SOFT_RATIO, DEFAULT_HARD_RATIO, DEFAULT_FORCE_RATIO)
    assert (p.tail_tokens, p.tail_turns) == (
        b.compact_tail, b.compact_tail_turns) == (
        s.compact_tail, s.compact_tail_turns) == (
        DEFAULT_TAIL_TOKENS, DEFAULT_TAIL_TURNS)
    assert (p.pinned_user_policy, p.pinned_user_recent) == (
        b.compact_pinned_user_policy, b.compact_pinned_user_recent) == (
        s.compact_pinned_user_policy, s.compact_pinned_user_recent) == (
        DEFAULT_PINNED_USER_POLICY, DEFAULT_PINNED_USER_RECENT)
    assert (p.economy_min_tokens, p.pinned_user_tokens, p.pinned_window_frac,
            p.tail_window_frac) == (
        b.compact_economy_min_tokens, b.compact_pinned_user_tokens,
        b.compact_pinned_window_frac, b.compact_tail_window_frac) == (
        s.compact_economy_min_tokens, s.compact_pinned_user_tokens,
        s.compact_pinned_window_frac, s.compact_tail_window_frac) == (
        DEFAULT_ECONOMY_MIN_TOKENS, DEFAULT_PINNED_USER_TOKENS,
        DEFAULT_PINNED_WINDOW_FRAC, DEFAULT_TAIL_WINDOW_FRAC)

    # ③ 未配置 toml ⇒ 与域默认**逐字相同**（零行为变化的另一面）
    assert resolve_session_config(None) == s, "未配置必须逐字落回域默认"
    assert resolve_session_config({}) == s
    print("✅ A 压缩默认值单源（常量 = 策略 = BuildConfig = SessionConfig = RuntimeConfig）")


def test_compaction_new_knobs_take_effect():
    """B（2026-10-16 审计）：四项新增配置面**真的参与决策**（默认值不变）。

    四项此前硬编码在策略内、不可配：`economy_min_tokens`(400) /
    `pinned_user_tokens`(1500) / `pinned_window_frac`(0.15) /
    `tail_window_frac`(0.5)。逐项验证"配了就有可观测差异"——否则是**死键**
    （"配了静默不生效"是本项目已知的缺陷形态）。
    """
    from deeparche.orch.bootstrap import build_agent

    # ① economy_min_tokens：可折叠量很小 ⇒ 默认 400 判 below_economy；
    #    调到 0 ⇒ 同一批轮次可压（显式路径不受它约束——那是 force）
    turns = []
    for i in range(3):
        turns.append(_turn("user", f"问题{i}"))
        turns.append(_turn("assistant", f"答{i}"))
    common = dict(max_tokens=100000, tail_tokens=0, tail_turns=1,
                  pinned_user_tokens=1)
    tight = _policy(economy_min_tokens=400, **common)
    loose = _policy(economy_min_tokens=0, **common)
    assert tight._compact(turns, force=False)[1] == "below_economy"
    assert loose._compact(turns, force=False)[1] == "", \
        "economy_min_tokens=0 ⇒ 不再因经济性否决"

    # ② pinned_user_tokens：低于用户消息体量 ⇒ 不再逐字保留（进可折叠）
    base = dict(max_tokens=100000, tail_tokens=0, tail_turns=1,
                economy_min_tokens=0)
    keep = _policy(pinned_user_tokens=1500, **base)
    drop = _policy(pinned_user_tokens=1, **base)
    keep._compact(turns, force=False)
    drop._compact(turns, force=False)
    assert keep.last_compaction["pinned"] == 2, keep.last_compaction
    assert drop.last_compaction["pinned"] == 0, drop.last_compaction

    # ③ pinned_window_frac：上限 = min(pinned_user_tokens, 窗口 × 占比)；
    #    **任一项为 0 = 该项不限**（2026-10-19 用户裁定——原"0 = 不 pin"已反转）
    assert _policy(max_tokens=100000)._pinnable_user_tokens() == 0, \
        "两项默认均为 0 ⇒ 不限（<=0 表示不限）"
    assert _policy(
        max_tokens=100000,
        pinned_user_tokens=1500)._pinnable_user_tokens() == 1500
    assert _policy(
        max_tokens=1000, pinned_user_tokens=1500,
        pinned_window_frac=0.15)._pinnable_user_tokens() == 150
    assert _policy(
        max_tokens=1000, pinned_user_tokens=1500,
        pinned_window_frac=0.5)._pinnable_user_tokens() == 500
    assert _policy(
        max_tokens=1000, pinned_user_tokens=10,
        pinned_window_frac=0.15)._pinnable_user_tokens() == 10
    # 行为面：300 token 的用户消息在 1000 窗口下超过 15%（150）⇒ 不 pin
    win_turns = [_turn("user", "长" * 300), _turn("assistant", "a" * 400),
                 _turn("user", "q"), _turn("assistant", "b" * 400),
                 _turn("user", "尾部问题"), _turn("assistant", "尾部回答")]
    narrow_window = _policy(max_tokens=1000, tail_tokens=0,
                                     tail_turns=1, economy_min_tokens=0,
                                     pinned_user_tokens=1500,
                                     pinned_window_frac=0.15)
    narrow_window._compact(win_turns, force=False)
    assert narrow_window.last_compaction["pinned"] == 1, \
        narrow_window.last_compaction
    wide_window = _policy(max_tokens=1000, tail_tokens=0, tail_turns=1,
                                   economy_min_tokens=0, pinned_user_tokens=1500,
                                   pinned_window_frac=0.5)
    wide_window._compact(win_turns, force=False)
    assert wide_window.last_compaction["pinned"] == 2, wide_window.last_compaction

    # ④ tail_window_frac：tail 预算 = min(tail_tokens, 窗口 × 占比)
    hist = []
    for i in range(12):
        hist.append(_turn("user", f"问题{i}"))
        hist.append(_turn("assistant", "内容" * 1000))
    tail_base = dict(max_tokens=100000, tail_tokens=16384, tail_turns=1,
                     pinned_user_tokens=1, economy_min_tokens=0)
    wide = _policy(**tail_base)
    narrow = _policy(tail_window_frac=0.05, **tail_base)
    wide._compact(hist, force=False)
    narrow._compact(hist, force=False)
    assert (narrow.last_compaction["tail_count"]
            < wide.last_compaction["tail_count"]), \
        (narrow.last_compaction["tail_count"], wide.last_compaction["tail_count"])

    # ⑤ 平台装配透传 + clone 继承（漏传 ⇒ 用户配了静默不生效）
    comps = build_agent(api_key="k", base_url="https://x/v1", model="m",
                        context_window=100000,
                        compact_economy_min_tokens=0,
                        compact_pinned_user_policy="none",
                        compact_pinned_user_recent=0,
                        compact_pinned_user_tokens=10,
                        compact_pinned_window_frac=0.3,
                        compact_tail_window_frac=0.25)
    pol = comps.compaction
    assert (pol.economy_min_tokens, pol.pinned_user_tokens,
            pol.pinned_window_frac, pol.tail_window_frac) == (0, 10, 0.3, 0.25), \
        (pol.economy_min_tokens, pol.pinned_user_tokens,
         pol.pinned_window_frac, pol.tail_window_frac)
    assert (pol.pinned_user_policy, pol.pinned_user_recent) == ("none", 0), \
        (pol.pinned_user_policy, pol.pinned_user_recent)
    cl = pol.clone()
    assert (cl.economy_min_tokens, cl.pinned_user_tokens,
            cl.pinned_window_frac, cl.tail_window_frac) == (0, 10, 0.3, 0.25), \
        "clone 必须继承新增参数（否则子代理静默退回默认）"
    assert (cl.pinned_user_policy, cl.pinned_user_recent) == ("none", 0), \
        "clone 必须继承 pinned_user_policy/recent"
    print("✅ B 四项新旋钮生效（经济性 / pinned 上限 / 两个窗口占比 + 装配透传 + clone）")


def test_tail_rounds_ignore_compaction_marker():
    """压缩标记**不占回合边界**；短会话不足 T 回合时如实 nothing_older。"""
    from deeparche.core.types import Turn

    marker = Turn(role="user", kind=COMPACTION_KIND, parts=[Part(
        type="text", text="…早前内容摘要…")])

    # 2 个真实完整回合 + marker + T=2：marker 若计入会多出一个可折回合而压缩；
    # marker 不计入 ⇒ R=全部现有回合、region=[] ⇒ nothing_older。
    turns = [_turn("用户0", "问0"), _turn("assistant", "答0"),
             _turn("用户1", "问1"), _turn("assistant", "答1"), marker]
    policy = _policy(max_tokens=262144, tail_tokens=8000, tail_turns=2,
                     pinned_user_policy="recent", economy_min_tokens=0)
    out, why = policy._compact(turns, force=True)
    assert out is None and why == "nothing_older", (out, why)
    assert policy.last_summary is None and policy.last_compaction == {}

    # 3 个真实回合 + 长工具 body + marker + T=2：仍有更早 region 可压缩，
    # 证明压缩标记之后的第二次压缩仍然可达。
    def call(i: int) -> Turn:
        return Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{i}", tool_name="fake_read",
            tool_arguments={})])

    def result(i: int) -> Turn:
        return Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id=f"c{i}", tool_name="fake_read",
            tool_result="填" * 2000)])

    def note(i: int) -> Turn:
        return Turn(role="assistant",
                    parts=[Part(type="text", text=f"第{i}段完成。")])

    turns2 = [_turn("user", "问0"), _turn("assistant", "答0"),
              _turn("user", "问1"), _turn("assistant", "答1"),
              _turn("user", "当前问")]
    for i in range(10):
        turns2 += [call(i), result(i), note(i)]
    turns2.append(marker)
    p2 = _policy(max_tokens=262144, tail_tokens=8000, tail_turns=2,
                 pinned_user_policy="recent", economy_min_tokens=0)
    out2, why2 = p2._compact(turns2, force=True)
    assert out2 is not None, why2
    assert any(t.kind == COMPACTION_KIND for t in out2)
    print("✅ 压缩标记不占回合边界（短会话 nothing_older；多回合仍可二次压缩）")


def test_tail_break_keeps_region_for_heavy_turns():
    """单 user 短会话 nothing_older；多回合重轮 region 仍可压缩。"""
    def call(i: int) -> Turn:
        return Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id=f"c{i}", tool_name="fake_read",
            tool_arguments={})])

    def heavy(i: int, n: int = 10000) -> Turn:
        return Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id=f"c{i}", tool_name="fake_read",
            tool_result="填" * n)])

    def note(i: int) -> Turn:
        return _turn("assistant", f"第{i}段完成。")

    def body(n: int) -> list[Turn]:
        out: list[Turn] = []
        for i in range(n):
            out += [call(i), heavy(i), note(i)]
        return out

    huge = [call(99), heavy(99, 400000)]      # 超大轮（base64 图片轮形态）
    # 单 user 回合 < T=2：R=全部可用回合，region 为空 ⇒ nothing_older。
    single_user_shapes = {
        "S1′ 重工具轮 + 小 tail(2000)": ([_turn("user", "读 20 次")] + body(20), 2000),
        "S2 末条超大轮": ([_turn("user", "看图")] + body(10) + huge, 8000),
        "S3 超大轮在中间": ([_turn("user", "看图")] + body(10) + huge + body(10), 8000),
    }
    for name, (turns, tail_tokens) in single_user_shapes.items():
        policy = _policy(max_tokens=262144, tail_tokens=tail_tokens,
                         tail_turns=2, pinned_user_policy="none")
        out, why = policy._compact(turns, force=True)
        assert out is None and why == "nothing_older", (name, out, why)
        assert policy.last_summary is None

    # 4 个 user 回合 + T=2：F 中有早期重轮；region 非空且可压缩。
    heavy_region = [_turn("user", "问0"), _turn("assistant", "答0"),
                    _turn("user", "问1"), call(98), heavy(98, 400000),
                    _turn("assistant", "答1"), _turn("user", "问2"),
                    _turn("assistant", "答2"), _turn("user", "当前问")]
    p = _policy(max_tokens=262144, tail_tokens=2000, tail_turns=2,
                pinned_user_policy="none", economy_min_tokens=0)
    out, why = p._compact(heavy_region, force=True)
    assert out is not None, why
    assert p.last_compaction["folded"] > 0, p.last_compaction
    print("✅ 单 user 短会话 nothing_older；多回合重轮 region 仍可压缩")


def test_compaction_marker_carries_view_anchor():
    """标记携带**视图锚点**（2026-10-19）：`tail_count` + `pinned` 两半。

    不再有 `tail_start` / `view_len`（视图坐标 ≠ 消息流坐标 ⇒ 恒有偏差；
    轮次进行中完全不可比——守卫曾因此**误伤中止运行**）。现锚点 =
    **标记自身在消息流里的位置**（由「存储流产生即写」保证）+ `tail_count`。
    ⇒ 落盘只需两个字段，且**轮次进行中（日志尚未含本回合消息）也不中止**。

    红证：把 `tail_start` 重新加回必填参数，第 1 段必红（TypeError）。
    """
    from deeparche.product.orch.checkpoint import append_compaction_summary

    def marker_info(n: int) -> dict:
        return {"index": n, "source": "model", "summary": f"摘要{n}"}

    log: list[dict] = []
    # 轮次进行中：日志为空/只有标记——落盘只需锚点两半，**无坐标参数**
    _info = dict(marker_info(1), tail_count=4,
                 pinned_msgs=[{"role": "user", "content": "u"}])
    assert append_compaction_summary(log, _info) is True
    assert len(log) == 1
    field = log[-1].get("compaction") or {}
    assert field.get("index") == 1 and field.get("source") == "model", field
    assert field.get("summary") == "摘要1", field
    assert field.get("tail_count") == 4, field
    assert len(field.get("pinned") or []) == 1, field
    assert "tail_start" not in field and "view_len" not in field, field
    # 第 2 次（日志只有上一个标记）——同样不得中止
    assert append_compaction_summary(
        log, dict(marker_info(2), tail_count=4)) is True
    assert len(log) == 2
    print("✅ 标记携带视图锚点（tail_count + pinned；无坐标字段；轮次进行中不中止）")


def test_fold_input_tool_calls_all_results_and_no_tail():
    """PLAN-000428 C2：tool_calls/多 result 进入摘要输入；tail/reasoning 不进。"""
    turns = [
        _turn("user", "EARLY-GOAL 保留这个目标"),
        Turn(role="assistant", parts=[
            Part(type="reasoning", text="REASON-MUST-NOT-ENTER",
                 thinking_signature="SIG-SECRET"),
            Part(type="tool_call", tool_call_id="c1", tool_name="fake_read",
                 tool_arguments={"path": "src/a.py"}),
            Part(type="tool_call", tool_call_id="c2", tool_name="shell",
                 tool_arguments={"command": "pytest -q"}),
        ]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="fake_read",
                 tool_result="RESULT-ONE fake_read 事实"),
            Part(type="tool_result", tool_call_id="c2", tool_name="shell",
                 tool_result="RESULT-TWO shell 事实"),
        ]),
        _turn("assistant", "最终回答"),
        _turn("user", "历史问题 A"),
        _turn("assistant", "历史回答 A"),
        _turn("user", "TAIL-MARKER 最近尾巴"),
        _turn("assistant", "TAIL-ANSWER 最近回答"),
    ]
    rec = _RecordingSummarizer()
    policy = _policy(max_tokens=4096, tail_turns=1,
                     pinned_user_policy="none", summarizer=rec)
    result, why = policy.compact_now(turns)
    assert result is not None, why
    blob = json.dumps(rec.messages, ensure_ascii=False)
    # tool_calls 真正进入输入（name + 参数 + id）
    assert "fake_read" in blob and "src/a.py" in blob and "c1" in blob, blob
    assert "shell" in blob and "pytest -q" in blob and "c2" in blob, blob
    # 一个 tool 轮里的多个 tool_result 全部保留（不是只取第一个）
    assert "RESULT-ONE" in blob and "RESULT-TWO" in blob, blob
    # reasoning / 最近 tail 不进入摘要输入
    assert "REASON-MUST-NOT-ENTER" not in blob and "SIG-SECRET" not in blob, blob
    assert "TAIL-MARKER" not in blob and "TAIL-ANSWER" not in blob, blob
    print("✅ 摘要输入含 tool_calls/全部 tool result；无 reasoning/recent tail")


def test_previous_summary_merged_single_active_marker():
    """PLAN-000428 C2 previous summary A：旧摘要进新摘要；视图只留新 marker。"""
    class _SecondSummary(_RecordingSummarizer):
        def summarize(self, messages, instructions="", **kwargs):
            self.messages = list(messages)
            return SummaryResult("第二摘要", SCHEMA_STATUS_SOFT_FALLBACK)

    turns = _long_turns(10)
    first_policy = _policy(max_tokens=4096, tail_turns=2,
                           pinned_user_policy="none")
    first, why = first_policy.compact_now(turns)
    assert first is not None, why
    assert any(t.kind == COMPACTION_KIND for t in first)
    # 第二次压缩的输入 = 第一次结果（含旧 marker）+ 新历史
    second_turns = list(first) + _long_turns(6)
    rec = _SecondSummary()
    second_policy = _policy(max_tokens=4096, tail_turns=2,
                            pinned_user_policy="none", summarizer=rec)
    second, why = second_policy.compact_now(second_turns)
    assert second is not None, why
    assert rec.messages and rec.messages[0].get("role") == "user", \
        rec.messages[:1]
    assert rec.messages[0].get("previous_summary") is True, rec.messages[:1]
    assert "测试摘要" in rec.messages[0].get("content", ""), rec.messages[0]
    markers = [t for t in second if t.kind == COMPACTION_KIND]
    assert len(markers) == 1, markers
    assert markers[0].text == "第二摘要", markers[0].text
    # 旧 marker 仍在输入列表（旧 Turn/事件不被删除/重写）
    assert any(t.kind == COMPACTION_KIND and t.text == "测试摘要"
               for t in second_turns)
    print("✅ previous summary A（旧摘要进输入；活动视图只留新 marker）")


def test_previous_summary_event_preserved_and_replay():
    """C2 A：两次压缩后旧 sys_compaction 事件仍在；活动视图只有新摘要。"""
    from deeparche.core.context import KIND_COMPACTION, ContextManager

    class _Fixed(Summarizer):
        def __init__(self, text):
            self._text = text

        def summarize(self, messages, instructions="", **kwargs):
            return SummaryResult(self._text, SCHEMA_STATUS_SOFT_FALLBACK)

    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    for i in range(4):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"a{i}")]))
    p1 = _policy(max_tokens=100000, tail_turns=2, pinned_user_policy="none",
                 summarizer=_Fixed("S1"))
    first, why = p1.compact_now(ctx.turns)
    assert first is not None, why
    ctx.apply_compaction(p1.last_compaction)

    for i in range(4, 8):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"a{i}")]))
    p2 = _policy(max_tokens=100000, tail_turns=2, pinned_user_policy="none",
                 summarizer=_Fixed("S2"))
    second, why = p2.compact_now(ctx.turns)
    assert second is not None, why
    ctx.apply_compaction(p2.last_compaction)

    events = [e for e in ctx.events if e.kind == KIND_COMPACTION]
    assert len(events) == 2, [e.kind for e in ctx.events]
    markers = [t.text for t in ctx.turns if t.kind == COMPACTION_KIND]
    assert markers == ["S2"], markers
    replay = ContextManager.from_events(
        "SYS", [e.to_dict() for e in ctx.events])
    replayed = [t.text for t in replay.turns if t.kind == COMPACTION_KIND]
    assert replayed == ["S2"], replayed
    print("✅ 旧 sys_compaction 事件保留（2 条）；活动视图/回放只有新摘要")


def test_summary_prompt_tag_contract():
    """PLAN-000428 C2：8 段 Markdown 骨架 + 标签作为条目内语义。"""
    prompt = SUMMARY_SYSTEM_PROMPT
    required = (
        "[GOAL]", "[TODO]", "[用户要求]", "[约束]", "[事实]", "[决策]",
        "[变更]", "[文件]", "[命令]", "[错误]", "[推测]", "[建议]",
        "[未验证]", "[风险]", "[下一步]", "[等待决定]", "[需要信息]",
        "[偏离]", "[经验]", "[已执行]", "[执行失败]", "[未执行]",
    )
    missing = [tag for tag in required if tag not in prompt]
    assert not missing, f"摘要提示词缺少标签: {missing}"
    sections = (
        "## Goal", "## Constraints & Preferences", "## Completed Work",
        "## Current State", "## Blockers", "## Key Decisions",
        "## Pending User Asks", "## Critical Context & Files",
    )
    positions = []
    for heading in sections:
        assert heading in prompt, f"摘要提示词缺少 8 段骨架: {heading!r}"
        positions.append(prompt.index(heading))
    assert positions == sorted(positions), "8 段顺序必须固定"
    for phrase in ("不是 goal/todo 工具", "空标签", "省略", "不得虚构",
                   "原始路径", "错误码", "命令原文", "(none)",
                   "标题必须逐字使用英文原文",
                   "除 8 个标题外，正文语言与对话主要语言一致"):
        assert phrase in prompt, f"摘要提示词缺少约束: {phrase!r}"
    for old in ("## Objective", "## Details",
                "## Decisions & rationale", "## Pending & next step"):
        assert old not in prompt, f"旧英文标题未清除: {old!r}"
    print("✅ 摘要 8 段骨架 + 标签条目语义（GOAL/TODO 是标签；空段 (none)）")


def test_llm_summarizer_uses_tag_prompt():
    """内核 LLMSummarizer 实际把标签模板作为 system 发送（可达性回归）。"""
    class _FakeLLM:
        def __init__(self):
            self.messages = None

        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            self.messages = messages
            yield StreamEvent(type="text", delta=_summary8(goal="目标", next_step="继续"))
            yield StreamEvent(type="done", finish_reason="stop")

    llm = _FakeLLM()
    summarizer = LLMSummarizer(llm, no_response_timeout_s=180)
    result = summarizer.summarize([{"role": "user", "content": "早期内容"}])
    assert result is not None
    assert result.schema_status == SCHEMA_STATUS_EXACT
    assert result.text and "[GOAL]" in result.text
    assert llm.messages and llm.messages[0]["role"] == "system"
    assert llm.messages[0]["content"] == SUMMARY_SYSTEM_PROMPT
    assert "[GOAL]" in llm.messages[0]["content"]
    print("✅ LLMSummarizer 使用标签模板作为 system")


def test_llm_summarizer_validates_output_contract():
    """C1：core LLMSummarizer 接受 exact/soft；hard invalid fail-closed。"""
    import warnings

    class _FakeLLM:
        def __init__(self, text: str = "", *, finish: str = "stop",
                     tool_call: dict | None = None):
            self._text = text
            self._finish = finish
            self._tool_call = tool_call

        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            if self._text:
                yield StreamEvent(type="text", delta=self._text)
            if self._tool_call:
                yield StreamEvent(type="tool_call",
                                  tool_call=self._tool_call)
            yield StreamEvent(type="done", finish_reason=self._finish)

    good = _summary8()
    exact = LLMSummarizer(_FakeLLM(good), no_response_timeout_s=180).summarize(
        [{"role": "user", "content": "早期内容"}])
    assert exact is not None and exact.text == good.strip(), exact
    assert exact.schema_status == SCHEMA_STATUS_EXACT, exact

    missing = good.replace("## Blockers\n- (none)\n", "")
    soft = LLMSummarizer(_FakeLLM(missing), no_response_timeout_s=180).summarize(
        [{"role": "user", "content": "早期内容"}])
    assert soft is not None and soft.text == missing.strip(), \
        "soft 必须保留原文（不自动补段）"
    assert soft.schema_status == SCHEMA_STATUS_SOFT_FALLBACK, soft
    assert "## Blockers" not in soft.text

    length = LLMSummarizer(
        _FakeLLM(good, finish="length"),
        no_response_timeout_s=180).summarize(
            [{"role": "user", "content": "早期内容"}])
    assert length is not None and length.text == good.strip(), \
        "length 是正常长度终止（DEC-000150）"
    assert length.schema_status == SCHEMA_STATUS_EXACT

    bad_cases = [
        ("finish-tool-calls", _FakeLLM(good, finish="tool_calls")),
        ("finish-content-filter", _FakeLLM(good, finish="content_filter")),
        ("toolcall", _FakeLLM(
            good, tool_call={"id": "c1", "name": "x", "arguments": {}})),
    ]
    for name, llm in bad_cases:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            out = LLMSummarizer(
                llm, no_response_timeout_s=180).summarize(
                    [{"role": "user", "content": "早期内容"}])
        assert out is None, name
        assert any("checkpoint" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
    print("✅ LLMSummarizer 输出契约验证（exact/soft 接受；hard invalid fail-closed）")


def test_compaction_schema_status_result_event_context():
    """C2：exact/soft 的 schema_status 进入结果、事件与下一上下文。

    - exact -> schema_status=exact；
    - soft -> schema_status=soft_fallback，摘要原文不变（不补段）；
    - hard invalid -> fail-closed，事件/上下文不变；
    - 摘要请求只发生一次（无额外语义请求）。
    """
    import warnings

    from deeparche.core.context import KIND_COMPACTION, ContextManager

    class _FakeLLM:
        def __init__(self, text: str, *, finish: str = "stop"):
            self._text = text
            self._finish = finish
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            self.calls += 1
            yield StreamEvent(type="text", delta=self._text)
            yield StreamEvent(type="done", finish_reason=self._finish)

    def _rounds() -> ContextManager:
        ctx = ContextManager("SYS")
        for i in range(6):
            ctx.add_user(f"用户问题 {i}")
            ctx.add_assistant(Turn(role="assistant", parts=[
                Part(type="text", text="回答" * 120)]))
        return ctx

    def _compact(text: str, *, finish: str = "stop"):
        ctx = _rounds()
        llm = _FakeLLM(text, finish=finish)
        policy = _policy(max_tokens=100000, tail_turns=2,
                         pinned_user_policy="none",
                         summarizer=LLMSummarizer(
                             llm, no_response_timeout_s=180))
        result, why = policy.compact_now(ctx.turns)
        return ctx, policy, result, why, llm

    exact_text = _summary8()
    ctx, policy, result, why, llm = _compact(exact_text)
    assert result is not None, why
    assert llm.calls == 1, "一次压缩只能有一次摘要请求"
    assert policy.last_compaction["schema_status"] == SCHEMA_STATUS_EXACT, \
        policy.last_compaction
    marker = next(t for t in result if t.kind == COMPACTION_KIND)
    assert marker.schema_status == SCHEMA_STATUS_EXACT
    assert marker.text == exact_text.strip()
    event_id = ctx.apply_compaction(policy.last_compaction)
    event = next(e for e in ctx.events if e.event_id == event_id)
    assert event.payload["schema_status"] == SCHEMA_STATUS_EXACT, event.payload
    projected = next(t for t in ctx.turns if t.kind == COMPACTION_KIND)
    assert projected.schema_status == SCHEMA_STATUS_EXACT
    assert projected.text == exact_text.strip()

    soft_text = exact_text.replace("## Blockers\n- (none)\n", "")
    ctx, policy, result, why, llm = _compact(soft_text)
    assert result is not None, why
    assert llm.calls == 1, "soft 不得触发额外语义请求"
    assert policy.last_compaction["schema_status"] == \
        SCHEMA_STATUS_SOFT_FALLBACK, policy.last_compaction
    marker = next(t for t in result if t.kind == COMPACTION_KIND)
    assert marker.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert marker.text == soft_text.strip(), "soft 必须保留摘要原文"
    assert "## Blockers" not in marker.text, "不得自动补段"
    event_id = ctx.apply_compaction(policy.last_compaction)
    event = next(e for e in ctx.events if e.event_id == event_id)
    assert event.payload["schema_status"] == SCHEMA_STATUS_SOFT_FALLBACK
    assert event.payload["summary"] == soft_text.strip()
    projected = next(t for t in ctx.turns if t.kind == COMPACTION_KIND)
    assert projected.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert projected.text == soft_text.strip()

    # hard invalid：fail-closed，不写事件、不改上下文。
    ctx = _rounds()
    before_events = [e.to_dict() for e in ctx.events]
    before_turns = [(t.event_id, t.text, t.kind) for t in ctx.turns]
    llm = _FakeLLM(exact_text, finish="tool_calls")
    policy = _policy(max_tokens=100000, tail_turns=2,
                     pinned_user_policy="none",
                     summarizer=LLMSummarizer(llm, no_response_timeout_s=180))
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        result, why = policy.compact_now(ctx.turns)
    assert result is None and why == "summary_failed", (result, why)
    assert llm.calls == 1
    assert policy.last_summary is None and policy.last_compaction == {}
    assert [e.to_dict() for e in ctx.events] == before_events
    assert [(t.event_id, t.text, t.kind) for t in ctx.turns] == before_turns
    assert not any(e.kind == KIND_COMPACTION for e in ctx.events)
    print("✅ C2 schema_status：结果/事件/下一上下文可见；soft 原文保留；"
          "hard 事件上下文不变")


def test_summary_validation_hard_invalid():
    """C1：hard invalid 必须 fail-closed（空/非字符串/toolCall/异常终止）。"""
    good = _summary8()
    hard_cases = [
        ("empty", "", {}),
        ("whitespace", "  \n\t ", {}),
        ("non-string", None, {}),
        ("tool-calls-reason", good, {"finish_reason": "tool_calls"}),
        ("content-filter", good, {"finish_reason": "content_filter"}),
        ("unknown-reason", good, {"finish_reason": "error"}),
        ("missing-reason", good, {"finish_reason": ""}),
        ("toolcall-text", good + '\n<tool_call>{"name": "x"}</tool_call>\n',
         {}),
        ("toolcall-event", good, {"tool_calls": [{"id": "c1"}]}),
        ("over-output", good,
         {"output_tokens": 300, "max_output_tokens": 200}),
    ]
    for name, text, kwargs in hard_cases:
        options = dict(kwargs)
        options.setdefault("finish_reason", "stop")
        check = validate_summary_output(text, **options)
        assert check.text is None and check.schema_status is None, name
        assert check.hard_error, name
    for reason in ("stop", "length", "max_tokens", "end_turn",
                   "stop_sequence"):
        check = validate_summary_output(good, finish_reason=reason)
        assert check.schema_status == SCHEMA_STATUS_EXACT, reason
    print("✅ summary hard invalid fail-closed；正常终止集合接受")


def test_summary_validation_exact_soft_canonical():
    """C1：exact/canonical -> exact；结构偏差 -> soft 保留原文。"""
    good = _summary8()
    exact = validate_summary_output(good, finish_reason="stop")
    assert exact.schema_status == SCHEMA_STATUS_EXACT
    assert exact.text == good.strip()
    assert exact.canonicalized is False and exact.missing_sections == ()

    # 全 ### 层级 + 大小写/空白：已知 heading 无损归一后 exact
    h3 = "\n".join(
        ("###   " + line[3:].lower() + "  ") if line.startswith("## ")
        else line
        for line in good.splitlines())
    canon = validate_summary_output(h3, finish_reason="stop")
    assert canon.schema_status == SCHEMA_STATUS_EXACT
    assert canon.canonicalized is True
    assert canon.text.startswith("## Goal\n")

    # 固定中文本地化别名 -> exact（标题逐字归一为英文）
    zh = (
        "## 目标\n- g\n"
        "## 约束与偏好\n- c\n"
        "## 已完成工作\n- d\n"
        "## 当前状态\n- s\n"
        "## 阻塞\n- b\n"
        "## 关键决策\n- k\n"
        "## 待处理的用户请求\n- p\n"
        "## 关键上下文与文件\n- f\n"
    )
    zh_check = validate_summary_output(zh, finish_reason="stop")
    assert zh_check.schema_status == SCHEMA_STATUS_EXACT
    assert zh_check.text.splitlines()[0] == "## Goal"

    # 非空纯文本（无任何二级 heading/section）：non_summary hard invalid
    plain = validate_summary_output("不是 8 段摘要", finish_reason="stop")
    assert plain.text is None and plain.schema_status is None
    assert plain.hard_error == "non_summary", plain.hard_error

    # 缺段：soft，保留原文，不自动补段
    missing_text = good.replace("## Blockers\n- (none)\n", "")
    missing = validate_summary_output(missing_text, finish_reason="stop")
    assert missing.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert missing.text == missing_text.strip()
    assert "## Blockers" in missing.missing_sections
    assert missing.text.count("## ") == 7

    # 归一后仍非 exact：soft 保留原文（不返回归一后的文本）
    h3_missing_text = "\n".join(
        ("### " + line[3:]) if line.startswith("## ") else line
        for line in missing_text.splitlines())
    canon_soft = validate_summary_output(h3_missing_text, finish_reason="stop")
    assert canon_soft.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert canon_soft.canonicalized is True
    assert canon_soft.text == h3_missing_text.strip()
    assert "### Goal" in canon_soft.text

    # 额外段
    extra_text = good + "## Extra\n- x\n"
    extra = validate_summary_output(extra_text, finish_reason="stop")
    assert extra.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert "## Extra" in extra.extra_sections
    assert extra.text == extra_text.strip()

    # 顺序偏差
    swapped_text = good.replace(
        "## Blockers\n- (none)\n"
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n",
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n"
        "## Blockers\n- (none)\n")
    assert swapped_text != good
    swapped = validate_summary_output(swapped_text, finish_reason="stop")
    assert swapped.schema_status == SCHEMA_STATUS_SOFT_FALLBACK

    # 非标准 preamble
    pre_text = "以下是摘要：\n" + good
    pre = validate_summary_output(pre_text, finish_reason="stop")
    assert pre.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert pre.preamble is True
    assert pre.text == pre_text.strip()

    # 空 section -> soft
    empty_text = good.replace("## Blockers\n- (none)\n", "## Blockers\n\n")
    empty = validate_summary_output(empty_text, finish_reason="stop")
    assert empty.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert "## Blockers" in empty.empty_sections

    # 正文内部 ### 不提升；未知 ### 不升级
    nested_text = good.replace(
        "## Completed Work\n- [已执行] 摘要请求已隔离\n",
        "## Completed Work\n- [已执行] 摘要请求已隔离\n"
        "### Goal\n- 内部子标题\n### Note\n- 未知标题\n")
    nested = validate_summary_output(nested_text, finish_reason="stop")
    assert nested.schema_status == SCHEMA_STATUS_EXACT
    assert "### Goal" in nested.text and "### Note" in nested.text

    # 重复段 -> soft（extra 记录）
    dup_text = good + "## Goal\n- duplicate\n"
    dup = validate_summary_output(dup_text, finish_reason="stop")
    assert dup.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert "## Goal" in dup.extra_sections
    print("✅ summary exact/canonical -> exact；缺/多/序/preamble/空段 -> "
          "soft 保留原文")


def test_summary_structure_gate_zero_sections_reject():
    """PLAN-000479 D3：0 个二级 heading/section -> non_summary hard invalid。

    普通回答、agents 编排文本、自定义 agent 的自然语言摘要都没有按摘要
    协议分段——结构判定与 agent 身份无关（同一契约）。
    """
    zero_cases = [
        ("ordinary-answer", "I can help with that. Let me know what you need."),
        ("agents-orchestration",
         "Agents orchestration: 已把任务分派给 coder 子代理；等待结果返回。"),
        ("custom-agent-natural",
         "本次会话主要完成了压缩窗口修复，剩余工作是补齐回归。"),
        # 只有一级 heading（不是二级 section）仍视为 0 段
        ("heading-level-1-only", "# 摘要\n没有二级 section 的正文。"),
    ]
    for name, text in zero_cases:
        check = validate_summary_output(text, finish_reason="stop")
        assert check.text is None, name
        assert check.schema_status is None, name
        assert check.hard_error == "non_summary", (name, check.hard_error)
        assert check.accepted_result() is None, name
    print("✅ 0 个二级 heading/section -> non_summary（普通回答/agents/自定义）")


def test_summary_structure_gate_one_to_seven_soft():
    """PLAN-000479 D3：1–7 个二级 heading/section -> soft_fallback。"""
    # 1 个二级 heading + 其余为空/(none)：短会话合法
    short = (
        "## Current State\n- (none)\n"
        "## Blockers\n\n"
        "## Pending User Asks\n(none)\n"
    )
    one_heading = "## Goal\n- (none)\n"
    for name, text in (("short-session-one-heading", one_heading),
                       ("short-session-extra-empty", short)):
        check = validate_summary_output(text, finish_reason="stop")
        assert check.text == text.strip(), name
        assert check.schema_status == SCHEMA_STATUS_SOFT_FALLBACK, name
        assert check.headings, name

    # 任意文本二级 heading 均计入（不要求官方 heading）
    unknown = "## 实际进展\n- 摘要正文\n"
    unknown_check = validate_summary_output(unknown, finish_reason="stop")
    assert unknown_check.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert unknown_check.text == unknown.strip()

    # 7 个规范 heading、缺 1 段 -> soft（保留原文，不补段）
    good = _summary8()
    seven = good.replace("## Blockers\n- (none)\n", "")
    seven_check = validate_summary_output(seven, finish_reason="stop")
    assert seven_check.schema_status == SCHEMA_STATUS_SOFT_FALLBACK
    assert seven_check.text == seven.strip()
    assert len(seven_check.headings) == 7, seven_check.headings
    assert "## Blockers" in seven_check.missing_sections
    assert "## Blockers" not in seven_check.text, "不得自动补段"

    # 8 个规范段（全部非空、顺序正确、无 preamble）-> exact
    exact = validate_summary_output(good, finish_reason="stop")
    assert exact.schema_status == SCHEMA_STATUS_EXACT
    assert exact.text == good.strip()
    print("✅ 1–7 段 -> soft（允许空/(none)/任意 heading）；8 段 -> exact")


def test_llm_summarizer_no_response_falls_back():
    """摘要无响应 → 中止请求 + None；调用方 fail-closed，不机械折叠。"""
    import warnings

    class _NoResponseLLM:
        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            yield StreamEvent(
                type="error", delta="Stream error: ReadTimeout",
                extra={"no_response": True})
            # 若调用方仍继续消费，下面的事件会被记录（证明 abort 生效）
            yield StreamEvent(type="text", delta="should-not-be-used")

    summarizer = LLMSummarizer(_NoResponseLLM(), no_response_timeout_s=180)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = summarizer.summarize([{"role": "user", "content": "x"}])
    assert out is None
    assert any("无响应" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    print("✅ LLMSummarizer 无响应 → None（中止请求；调用方 fail-closed）")


def test_injected_flag_uses_capability_not_session_acceptance():
    """0.43.1 P2-2：接受 session 但忽略（LLMSummarizer）不得报 injected=true。"""
    class _FakeLLM:
        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            yield StreamEvent(type="text", delta=_summary8(goal="x"))
            yield StreamEvent(type="done", finish_reason="stop")

    class _SessionSummarizer(Summarizer):
        supports_session_prefix = True

        def summarize(self, messages, instructions="", *, session=None, **kw):
            assert session is not None
            return SummaryResult("session-summary",
                                 SCHEMA_STATUS_SOFT_FALLBACK)

    turns = _long_turns()
    prefix = {"messages": [{"role": "user", "content": "prefix"}], "tools": []}

    p_llm = _policy(
        max_tokens=4096, summarizer=LLMSummarizer(_FakeLLM()),
        prefix_provider=lambda: prefix)
    p_llm.api_input = 4000
    assert p_llm.maybe_compact(turns) is not None
    assert p_llm.last_compaction["injected"] is False

    p_session = _policy(
        max_tokens=4096, summarizer=_SessionSummarizer(),
        prefix_provider=lambda: prefix)
    p_session.api_input = 4000
    assert p_session.maybe_compact(turns) is not None
    assert p_session.last_compaction["injected"] is True
    print("✅ injected 按能力标志记录（LLMSummarizer=false；真前缀=true）")


def test_event_context_wired_to_llm_summarizer():
    """0.43.1 P2-3：core LLMSummarizer 的 side-call 收到 event_context。"""
    class _EventCtx:
        def __init__(self):
            self.calls = []

        def append_request_intent(self, *args, **kwargs):
            self.calls.append("request")
            return {"call_id": "sum-1"}

        def append_model_result(self, *args, **kwargs):
            self.calls.append("result")

    class _FakeLLM:
        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            yield StreamEvent(type="text", delta=_summary8(goal="x"))
            yield StreamEvent(type="done", finish_reason="stop")

    ctx = _EventCtx()
    policy = _policy(
        max_tokens=4096, summarizer=LLMSummarizer(_FakeLLM()),
        event_context=ctx)
    policy.api_input = 4000
    turns = _long_turns()
    assert policy.maybe_compact(turns) is not None
    assert ctx.calls == ["request", "result"], ctx.calls
    assert policy.clone().event_context is None, "clone 不得继承旧 event_context"
    print("✅ LLMSummarizer 收 event_context，request/result 各一次；clone 不继承")


def test_latest_request_usage_uses_last_not_total():
    """0.43.1 P2-4：resume 压缩种子取最后一次请求 input，而非累计。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    ctx.add_user("u")
    total = Usage(input_tokens=300)
    last = Usage(input_tokens=100)
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a")]),
                      usage=total, step_usages=[last])
    assert ctx.latest_usage().input_tokens == 300
    assert ctx.latest_request_usage().input_tokens == 100
    print("✅ latest_request_usage=last；latest_usage 仍为累计")


def test_latest_request_usage_legacy_ledger():
    """旧 ledger 无 last：有 step_usages 取最后；无则 None，绝不回退 total。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    ctx.add_user("u")
    ev = ctx.add_assistant(Turn(role="assistant",
                                parts=[Part(type="text", text="a")]),
                           usage=Usage(input_tokens=300))
    eid = ev.event_id
    ctx.import_usage({
        eid: {
            "total": Usage(input_tokens=300).to_dict(),
            "last": None,
            "step_usages": [
                Usage(input_tokens=90).to_dict(),
                Usage(input_tokens=110).to_dict(),
            ],
        }
    })
    assert ctx.latest_usage().input_tokens == 300
    assert ctx.latest_request_usage().input_tokens == 110

    ctx.import_usage({
        eid: {
            "total": Usage(input_tokens=300).to_dict(),
            "last": None,
        }
    })
    assert ctx.latest_usage().input_tokens == 300
    assert ctx.latest_request_usage() is None
    print("✅ 旧 ledger：step_usages 取最后；无 step 返回 None，不回退 total")


def test_compaction_event_observability():
    """compaction end extra 记录 max_tokens/api_input/input_source。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage

    class FakeCompaction:
        max_tokens = 1048576
        api_input = 128281
        input_source = "live"
        last_compaction = {}

        def maybe_compact(self, turns):
            return None

    class FakeLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="答")
            yield StreamEvent(type="done", content="答",
                              usage=Usage(input_tokens=128281,
                                          output_tokens=2))

    context = ContextManager(system_message="s")
    loop = AgentLoop(
        llm=FakeLLM(), context=context,
        tools=ToolRegistry(), compaction=FakeCompaction())
    events = list(loop.run_stream("任务"))
    end = next(e for e in events
               if e.type == "compaction" and e.delta == "end")
    assert end.extra["max_tokens"] == 1048576, end.extra
    assert end.extra["api_input"] == 128281, end.extra
    assert end.extra["input_source"] == "live", end.extra
    assistant = next(
        e for e in context.events
        if e.kind == "turn"
        and (e.payload.get("turn") or {}).get("role") == "assistant")
    assert assistant.payload["context_window"] == 1048576, assistant.payload
    print("✅ compaction end extra：max_tokens/api_input/input_source；assistant 窗口快照")


def test_summary_prompt_is_outside_main_context():
    """摘要模板属于摘要侧；不进入主上下文（build_messages 字节不变）。"""
    from deeparche.core.context import ContextManager

    class _FakeLLM:
        def complete(self, messages):
            return ("x", None, None, None)

    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    before = ctx.build_messages(mark_sent=False)
    LLMSummarizer(_FakeLLM(), summary_prompt=SUMMARY_SYSTEM_PROMPT)
    after = ctx.build_messages(mark_sent=False)
    assert after == before, "摘要模板变更不得改写主上下文"
    assert all(SUMMARY_SYSTEM_PROMPT not in str(m) for m in after), \
        "摘要模板不得进入主上下文"
    print("✅ 摘要模板不进入主上下文（build_messages 字节不变）")


def test_compaction_window_schema_and_missing_refs():
    """Phase 3a：compaction 必须配对 durable 窗口 schema；引用缺失可见失败。"""
    from deeparche.core.context import KIND_COMPACTION, ContextManager
    from deeparche.core.event_window import (ContextWindowCheckpoint,
                                             ContextWindowError)
    from deeparche.core.types import Part, Turn

    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    ctx.add_user("u2")
    u1 = ctx.turns[0].event_id
    u2 = ctx.turns[2].event_id
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": u2, "pinned_ids": [u1], "prefix_ids": [],
    })
    assert [e.kind for e in ctx.events[-1:]] == [KIND_COMPACTION], \
        [e.kind for e in ctx.events]
    checkpoint = ContextWindowCheckpoint.from_dict(ctx.events[-1].payload)
    assert checkpoint.summary_event_id == ctx.events[-1].event_id
    assert checkpoint.retained_tail_start_id == u2
    assert checkpoint.pinned_event_ids == (u1,)
    assert ctx.context_window is not None
    assert ctx.context_window.summary_event_id == checkpoint.summary_event_id

    # 引用缺失：不得写半套窗口/静默丢弃。
    before = len(ctx.events)
    try:
        ctx.apply_compaction({
            "summary": "SUM2", "source": "model", "index": 2,
            "tail_start_id": u2, "pinned_ids": ["evt-missing"],
            "prefix_ids": [],
        })
    except ContextWindowError:
        pass
    else:
        raise AssertionError("缺失 pinned 引用必须 fail-visible")
    assert len(ctx.events) == before

    # 旧 schema（只有 sys_compaction、payload 无 checkpoint 字段）必须失败。
    old_events = [e.to_dict() for e in ctx.events]
    old_events.append({
        "event_id": "evt-old-compaction", "seq": 999,
        "kind": KIND_COMPACTION,
        "payload": {"summary": "old", "source": "model", "index": 9,
                    "tail_start_id": None, "pinned_ids": [],
                    "prefix_ids": []},
        "ts": "2026-11-20T00:00:00Z",
    })
    try:
        ContextManager.from_events("SYS", old_events)
    except ContextWindowError as exc:
        assert "schema" in str(exc), exc
    else:
        raise AssertionError("旧窗口 schema 必须 fail-visible（不双读）")
    print("✅ compaction 单事件 schema + 引用缺失/旧 schema 可见失败")


def test_summary_only_cleanup_removes_reasoning_in_memory():
    """PLAN-000429 T3：summary 输入在 foldable 内存副本中移除 reasoning。

    边界：
    - summary 输入无 reasoning（含空文本 + signature 的整块）；
    - tool call/result 事实保留；
    - 原 turns / EventLog 不变，无 sys_context_cleanup；
    - 不读取用户 [context.cleanup] 配置（manual 未启用 reasoning 也照常清）；
    - 媒体只留路径/标记，不进入 base64，不重复占位。
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.request_cleanup import CleanupSettings

    ctx = ContextManager(
        "SYS",
        cleanup=CleanupSettings(
            enabled=True,
            manual_categories=("media",),   # 用户 /cleanup 不允许 reasoning
            auto_categories=(),
            auto_mode="off",
        ),
    )
    ctx.add_user("历史问题 1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="", thinking_signature="SIG-EMPTY"),
        Part(type="reasoning", text="REASON-1", thinking_signature="SIG-1"),
        Part(type="text", text="最终答案 1"),
    ]))
    ctx.add_user("历史问题 2", [
        Part(type="media", media_base64="aGVsbG8=",
             mime_type="image/png", media_path="x.png")])
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="REASON-2", thinking_signature="SIG-2"),
        Part(type="tool_call", tool_call_id="c1", tool_name="fake_read",
             tool_arguments={"path": "x.py"}),
    ]))
    ctx.add_tool_result("c1", "fake_read", "TOOL-FACT: 42")
    ctx.add_user("历史问题 3")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="REASON-TAIL", thinking_signature="SIG-3"),
        Part(type="text", text="中间答案 3"),
    ]))
    ctx.add_user("当前问题")

    before_events = [(e.event_id, e.kind) for e in ctx.events]
    before_turns = [t.to_dict() for t in ctx.turns]
    before_msgs = ctx.build_messages(mark_sent=False)

    rec = _RecordingSummarizer()
    policy = _policy(max_tokens=4096, tail_turns=2,
                     pinned_user_policy="none", summarizer=rec)
    result, reason = policy.compact_now(ctx.turns)
    assert result is not None, f"存在可折叠历史时应生成摘要（{reason}）"

    # A/D：摘要输入无 reasoning，且用户 manual 配置不由 summary 读取。
    blob = json.dumps(rec.messages, ensure_ascii=False)
    assert "REASON-" not in blob, blob
    assert "SIG-" not in blob, blob
    assert "summary-only:" not in blob, "内存身份不得进入摘要输入"

    # F：工具事实/最终文本仍存在。
    assert "TOOL-FACT: 42" in blob, blob
    assert "fake_read" in blob and "c1" in blob, blob
    assert "最终答案 1" in blob, blob

    # E：媒体不编码；只出现一次路径标记，不产生 cleanup media 占位。
    assert "aGVsbG8=" not in blob, "媒体 base64 不得进入摘要"
    assert blob.count("[Attached image/png: x.png]") == 1, blob
    assert "media omitted" not in blob, blob

    # B/C：原 turns / EventLog / 请求投影不变，且不写 cleanup 事件。
    assert [t.to_dict() for t in ctx.turns] == before_turns
    assert [(e.event_id, e.kind) for e in ctx.events] == before_events
    assert ctx.build_messages(mark_sent=False) == before_msgs
    assert all(e.kind != "sys_context_cleanup" for e in ctx.events)
    reasoning = [p.text for t in ctx.turns for p in t.parts
                 if p.type == "reasoning"]
    assert "REASON-1" in reasoning and "REASON-2" in reasoning
    assert any(p.thinking_signature == "SIG-EMPTY"
               for t in ctx.turns for p in t.parts)

    # 结果仍是正常压缩视图（摘要轮 + tail 原文），不是改活动上下文。
    assert any(t.kind == COMPACTION_KIND for t in result)
    assert any((t.text or "") == "当前问题" for t in result)
    print("✅ summary-only cleanup（reasoning 内存移除/事实保留/无事件）")


def test_summary_only_cleanup_eventless_turn_copy():
    """summary-only cleanup 对无 event_id 的 foldable 轮次同样只改副本。

    通过公共 CompactionPolicy 入口验证（不依赖生产私有符号）：手工
    fixture 无 event_id，摘要输入仍不得含 reasoning，原轮次保留原文。
    """
    turns = [
        _turn("user", "u1"),
        Turn(role="assistant", parts=[
            Part(type="reasoning", text="EVENTLESS-R",
                 thinking_signature="SIG"),
            Part(type="text", text="a1"),
        ]),
        _turn("user", "u2"),
        _turn("assistant", "a2"),
        _turn("user", "u3"),
        _turn("assistant", "a3"),
    ]
    rec = _RecordingSummarizer()
    policy = _policy(max_tokens=4096, tail_turns=2,
                     pinned_user_policy="none", summarizer=rec)
    result, reason = policy.compact_now(turns)
    assert result is not None, f"存在可折叠历史时应生成摘要（{reason}）"
    blob = json.dumps(rec.messages, ensure_ascii=False)
    assert "EVENTLESS-R" not in blob and "SIG" not in blob, blob
    assert "a1" in blob, blob
    assert any(p.type == "reasoning"
               for t in turns for p in t.parts), "原轮次必须保留 reasoning"
    print("✅ summary-only cleanup（无 event_id 的副本仍可清 reasoning）")


def test_cleanup_overlay_survives_compaction_pin():
    """PLAN-000073：cleanup 只作用于请求投影；压缩 pinned 轮仍显示占位。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.request_cleanup import CleanupSettings
    from deeparche.core.types import Part, Turn

    ctx = ContextManager("SYS", cleanup=CleanupSettings(enabled=True))
    ctx.add_user("history", [Part(type="media", media_base64="aGVsbG8=",
                                  mime_type="image/png")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="seen")]))
    ctx.build_messages(mark_sent=True)
    ctx.mark_delivered()
    ctx.add_user("current")
    event_id = ctx.turns[0].event_id
    current_id = ctx.turns[-1].event_id
    ctx.cleanup_apply(categories=("media",), scope="before_current")
    ctx.apply_compaction({
        "summary": "summary-body",
        "source": "manual",
        "index": 1,
        "tail_start_id": current_id,
        "pinned_ids": [event_id],
        "prefix_ids": [],
    })
    msgs = ctx.build_messages(mark_sent=False)
    text = str(msgs)
    assert "summary-body" in text
    assert "media omitted" in text
    assert "aGVsbG8=" not in text
    # 原始投影（turns）仍保留原文；只有请求投影被清理
    pinned = next(t for t in ctx.turns if t.event_id == event_id)
    assert pinned.parts[1].media_base64 == "aGVsbG8="
    print("✅ cleanup overlay × compaction pinned（请求投影占位/原文保留）")


def _add_usage_round(ctx, index: int, tokens: int, *,
                     with_steps: bool = True) -> None:
    """写入真实 user/assistant 回合（assistant 携带真实 usage）。"""
    ctx.add_user(f"u{index}")
    usage = Usage(input_tokens=tokens)
    ctx.add_assistant(
        Turn(role="assistant",
             parts=[Part(type="text", text=f"a{index}")]),
        usage=usage,
        step_usages=[usage] if with_steps else None,
    )


def _usage_ctx(rounds: int, tokens: int, *, with_steps: bool = True):
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    for i in range(rounds):
        _add_usage_round(ctx, i, tokens, with_steps=with_steps)
    return ctx


def _compaction_policy(*, summarizer=None, usage_provider=None):
    kwargs = {"usage_provider": usage_provider}
    if summarizer is not None:
        kwargs["summarizer"] = summarizer
    return _policy(max_tokens=100000, tail_turns=2, tail_tokens=0,
                   pinned_user_policy="none", **kwargs)


def _compact_and_apply(ctx, policy) -> None:
    result, why = policy.compact_now(ctx.turns)
    assert result is not None, why
    ctx.apply_compaction(policy.last_compaction)
    policy.reset_after_compaction()


def test_cmd_compact_resets_usage_seed():
    """R2：手工 /compact 成功后旧 usage 不再是下一次自动压缩的种子。

    回归的是 R1 前的真实缺陷：命令层 apply_compaction 后没有 reset
    policy，旧 api_input 继续驱动下一轮 maybe_compact（无新真实 usage
    也会再次压缩）。
    """
    from types import SimpleNamespace

    from deeparche.core.context import KIND_COMPACTION
    from deeparche.product.orch.actions.session import cmd_compact

    class _Journal:
        def __init__(self):
            self.events = []

        def sync_existing(self, events):
            self.events = list(events)

        def append(self, ev, critical=None):
            self.events.append(ev.to_dict())

        def append_many(self, events, critical=None):
            self.events.extend(ev.to_dict() for ev in events)

        def flush(self):
            pass

    ctx = _usage_ctx(8, 90000)
    ctx.attach_event_journal(_Journal())
    policy = _compaction_policy(usage_provider=ctx.latest_request_usage)
    policy.api_input = 90000
    policy.input_source = "live"

    saved = {}

    class _Mgr:
        def save_index(self, sid, **kw):
            saved["sid"] = sid
            saved["kw"] = kw

    emitted = []
    shell = SimpleNamespace(
        context=ctx,
        components=SimpleNamespace(compaction=policy),
        messages_log=[{"role": "user", "content": "u"},
                      {"role": "assistant", "content": "a"}],
        session_mgr=_Mgr(),
        current_session_id="sess-r2",
        session=SimpleNamespace(system_message="SYS", checkpoint={}),
        cost_tracker=None,
        emit=lambda text, level=None: emitted.append(text),
    )
    cmd_compact(shell, "")

    assert saved, "手工 /compact 必须落盘（既有 B5 语义）"
    assert any("压缩完成" in t for t in emitted), emitted
    assert policy.api_input is None, \
        f"手工压缩后旧 api_input 必须失效: {policy.api_input}"
    assert policy.input_source == "none", policy.input_source
    floor = ctx.usage_floor_seq
    assert floor > 0, floor
    assert ctx.latest_request_usage() is None, \
        "压缩前 tail assistant usage 不得越过 usage boundary"
    before = len([e for e in ctx.events if e.kind == KIND_COMPACTION])
    assert before == 1, before
    assert policy.maybe_compact(ctx.turns) is None, \
        "无新真实 usage 时下一次 maybe_compact 必须 None"
    after = len([e for e in ctx.events if e.kind == KIND_COMPACTION])
    assert after == before, "不得仅凭旧 usage 再次压缩"
    print("✅ 手工 /compact：floor 建立 + reset；无新 usage 不重复压缩")


def test_manual_compaction_usage_thresholds():
    """R2：手工压缩后，只有边界之后的新真实 usage 才按 hard 阈值决策。"""
    from deeparche.core.context import KIND_COMPACTION

    ctx = _usage_ctx(8, 90000)
    policy = _compaction_policy(usage_provider=ctx.latest_request_usage)
    policy.api_input = 90000
    policy.input_source = "live"
    _compact_and_apply(ctx, policy)

    floor = ctx.usage_floor_seq
    assert floor > 0, floor
    seq_by_id = {e.event_id: e.seq for e in ctx.events}
    tail_assistants = [t for t in ctx.turns
                       if t.role == "assistant" and t.event_id]
    assert tail_assistants, "压缩后活动视图应保留 tail assistant"
    assert all(seq_by_id[t.event_id] <= floor for t in tail_assistants), \
        "tail assistant 事件必须位于 usage boundary 之前"
    assert ctx.latest_request_usage() is None
    assert policy.maybe_compact(ctx.turns) is None

    compactions = len([e for e in ctx.events if e.kind == KIND_COMPACTION])
    assert compactions == 1, compactions

    _add_usage_round(ctx, 100, 10000)
    low = ctx.latest_request_usage()
    assert low is not None and low.input_tokens == 10000, low
    policy.api_input = 10000
    policy.input_source = "live"
    assert policy.maybe_compact(ctx.turns) is None, "低于 hard 不得压缩"
    assert len([e for e in ctx.events if e.kind == KIND_COMPACTION]) \
        == compactions, "低于 hard 不得写压缩事件"

    _add_usage_round(ctx, 101, 95000)
    high = ctx.latest_request_usage()
    assert high is not None and high.input_tokens == 95000, high
    policy.api_input = 95000
    policy.input_source = "live"
    result = policy.maybe_compact(ctx.turns)
    assert result is not None, "高于 hard 必须允许压缩"
    assert policy.last_compaction.get("api_input") == 95000, \
        policy.last_compaction
    print("✅ 手工压缩后：无新 usage 不压；10K 不压；95K 允许")


def test_auto_compaction_usage_boundary_no_regression():
    """R2：自动压缩 apply 成功后 reset；新真实 usage 仍按 hard 阈值决策。"""
    from deeparche.core.context import KIND_COMPACTION
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry

    class _NoUsageLLM:
        def stream(self, messages, tools=None, capabilities=None, **kwargs):
            yield StreamEvent(type="text", delta="答")
            yield StreamEvent(type="done", content="答")

    ctx = _usage_ctx(8, 90000)
    policy = _compaction_policy(usage_provider=ctx.latest_request_usage)
    policy.api_input = 90000
    policy.input_source = "live"
    loop = AgentLoop(llm=_NoUsageLLM(), context=ctx,
                     tools=ToolRegistry(), compaction=policy)
    list(loop.run_stream("next"))

    compactions = [e for e in ctx.events if e.kind == KIND_COMPACTION]
    assert len(compactions) == 1, \
        f"自动压缩应恰好 apply 一次: {[e.kind for e in ctx.events]}"
    assert policy.last_compaction, "自动压缩应记录 typed last_compaction"
    assert policy.api_input is None, policy.api_input
    assert policy.input_source == "none", policy.input_source
    floor = ctx.usage_floor_seq
    assert floor == compactions[0].seq, (floor, compactions[0].seq)
    assert ctx.latest_request_usage() is None
    assert policy.maybe_compact(ctx.turns) is None, \
        "自动压缩后无新 usage 不得再次压缩"
    assert len([e for e in ctx.events if e.kind == KIND_COMPACTION]) == 1

    _add_usage_round(ctx, 100, 10000)
    low = ctx.latest_request_usage()
    assert low is not None and low.input_tokens == 10000, low
    policy.api_input = 10000
    policy.input_source = "live"
    assert policy.maybe_compact(ctx.turns) is None, "低于 hard 不得压缩"
    assert len([e for e in ctx.events if e.kind == KIND_COMPACTION]) == 1

    _add_usage_round(ctx, 101, 95000)
    high = ctx.latest_request_usage()
    assert high is not None and high.input_tokens == 95000, high
    policy.api_input = 95000
    policy.input_source = "live"
    assert policy.maybe_compact(ctx.turns) is not None, \
        "自动压缩后新 usage 高于 hard 仍必须允许压缩"
    print("✅ 自动压缩：reset + floor；无新/低 usage 不压；高于 hard 允许")


def test_usage_floor_resume_window_branch_reset():
    """R2：from_events/from_window/from_branch 重建 floor；reset 后归零。"""
    from deeparche.core.context import KIND_COMPACTION, ContextManager

    ctx = _usage_ctx(8, 90000)
    policy = _compaction_policy()
    policy.api_input = 90000
    policy.input_source = "live"
    _compact_and_apply(ctx, policy)
    floor = ctx.usage_floor_seq
    assert floor > 0, floor
    events = [e.to_dict() for e in ctx.events]
    ledger = ctx.export_usage()
    payload = next(
        e["payload"] for e in reversed(events)
        if e["kind"] == KIND_COMPACTION)

    resumed = ContextManager.from_events("SYS", events, ledger)
    assert resumed.usage_floor_seq == floor, resumed.usage_floor_seq
    assert resumed.latest_request_usage() is None
    resumed_policy = _compaction_policy(
        usage_provider=resumed.latest_request_usage)
    assert resumed_policy.maybe_compact(resumed.turns) is None, \
        "resume 不得把压缩前 tail usage 当新窗口种子"

    windowed = ContextManager.from_window("SYS", events, payload, ledger)
    assert windowed.usage_floor_seq == floor, windowed.usage_floor_seq
    assert windowed.latest_request_usage() is None

    branch = ContextManager.from_branch(
        "SYS", events, next_seq=max(e["seq"] for e in events) + 1,
        usage_ledger=ledger)
    assert branch.usage_floor_seq == floor, branch.usage_floor_seq
    assert branch.latest_request_usage() is None

    cleared = ContextManager.from_events("SYS", events, ledger)
    cleared.clear()
    assert cleared.usage_floor_seq == 0, cleared.usage_floor_seq
    assert cleared.latest_request_usage() is None

    reset = ContextManager.from_events("SYS", events, ledger)
    reset.reset_with_turns([])
    assert reset.usage_floor_seq == 0, reset.usage_floor_seq
    assert reset.latest_request_usage() is None
    _add_usage_round(reset, 200, 12345)
    usage = reset.latest_request_usage()
    assert usage is not None and usage.input_tokens == 12345, usage
    print("✅ from_events/from_window/from_branch floor 重建；reset 归零")


def test_ledger_last_and_no_step_usage_boundary():
    """R2：无 step_usages 事件不得用 None 覆盖 ledger last；边界不误触发。"""
    from deeparche.core.context import ContextManager

    ctx = ContextManager("SYS")
    _add_usage_round(ctx, 0, 300, with_steps=False)
    events = [e.to_dict() for e in ctx.events]
    ledger = ctx.export_usage()
    restored = ContextManager.from_events("SYS", events, ledger)
    usage = restored.latest_request_usage()
    assert usage is not None and usage.input_tokens == 300, usage
    assert restored.latest_usage().input_tokens == 300

    no_last = {k: {**v, "last": None} for k, v in ledger.items()}
    restored2 = ContextManager.from_events("SYS", events, no_last)
    assert restored2.latest_request_usage() is None, \
        "无 step_usages 且无 last 时不得回退 total"
    assert restored2.latest_usage().input_tokens == 300

    ctx2 = _usage_ctx(8, 90000, with_steps=False)
    policy = _compaction_policy()
    policy.api_input = 90000
    policy.input_source = "live"
    _compact_and_apply(ctx2, policy)
    floor = ctx2.usage_floor_seq
    replay = ContextManager.from_events(
        "SYS", [e.to_dict() for e in ctx2.events], ctx2.export_usage())
    assert replay.usage_floor_seq == floor, replay.usage_floor_seq
    assert replay.latest_request_usage() is None, \
        "无 step_usages 的 tail usage 同样不得越过 boundary"
    replay_policy = _compaction_policy(
        usage_provider=replay.latest_request_usage)
    assert replay_policy.maybe_compact(replay.turns) is None, \
        "无 step_usages 边界不得误触发压缩"
    print("✅ ledger last 不被 None 覆盖；无 step_usages 边界不误触发")


def test_previous_summary_usage_boundary_replay():
    """R2：两次压缩后旧事件保留、视图/回放只有新摘要，旧 usage 不越边界。"""
    from deeparche.core.context import KIND_COMPACTION, ContextManager

    class _Fixed(Summarizer):
        def __init__(self, text):
            self._text = text

        def summarize(self, messages, instructions="", **kwargs):
            return SummaryResult(self._text, SCHEMA_STATUS_SOFT_FALLBACK)

    ctx = _usage_ctx(4, 90000)
    p1 = _compaction_policy(summarizer=_Fixed("S1"))
    p1.api_input = 90000
    p1.input_source = "live"
    _compact_and_apply(ctx, p1)

    for i in range(4, 8):
        _add_usage_round(ctx, i, 90000)
    p2 = _compaction_policy(summarizer=_Fixed("S2"))
    p2.api_input = 90000
    p2.input_source = "live"
    _compact_and_apply(ctx, p2)

    events = [e for e in ctx.events if e.kind == KIND_COMPACTION]
    assert len(events) == 2, [e.kind for e in ctx.events]
    markers = [t.text for t in ctx.turns if t.kind == COMPACTION_KIND]
    assert markers == ["S2"], markers
    floor = ctx.usage_floor_seq
    assert floor == events[-1].seq, (floor, events[-1].seq)
    assert ctx.latest_request_usage() is None, \
        "第一次/第二次压缩前 tail usage 都不得越过当前 boundary"

    replay = ContextManager.from_events(
        "SYS", [e.to_dict() for e in ctx.events], ctx.export_usage())
    assert [t.text for t in replay.turns
            if t.kind == COMPACTION_KIND] == ["S2"]
    assert replay.usage_floor_seq == floor, replay.usage_floor_seq
    assert replay.latest_request_usage() is None
    replay_policy = _compaction_policy(
        usage_provider=replay.latest_request_usage)
    assert replay_policy.maybe_compact(replay.turns) is None
    print("✅ previous summary/旧事件保留；活动/回放只有新摘要；usage 边界不回归")


if __name__ == "__main__":
    tests = [
        test_compact_basic,
        test_tail_skip_oversized_turn_and_media_fold,
        test_soft_ratio_no_compact,
        test_single_track_trigger,
        test_estimated_usage_ignored,
        test_compaction_clone_isolated,
        test_fold_weight_is_per_turn_content,
        test_compaction_loop_events,
        test_compaction_stream_passthrough,
        test_summarizer_protocol_and_fail_closed,
        test_compact_now_explicit_and_reasoned,
        test_cmd_compact_persists_session,
        test_tail_rounds_and_zero_tail,
        test_short_tail_boundary_nothing_older,
        test_pinned_user_policy_matrix_and_summary_input,
        test_tail_zero_inflight_and_event_replay,
        test_compaction_after_summary_only_then_active_users,
        test_compaction_marker_after_last_assistant_is_boundary,
        test_compaction_unclosed_tool_batch_structural_refusal,
        test_compaction_consecutive_twice_no_error,
        test_tail_tokens_extends_complete_rounds_only,
        test_notice_counts_as_user_boundary_and_pin,
        test_compact_failure_leaves_context_intact,
        test_compact_summary_failure_is_atomic,
        test_compact_failure_clears_stale_summary_state,
        test_compact_apply_failure_clears_summary_and_context_intact,
        test_compaction_event_tail_anchor,
        test_compaction_card_from_typed_field,
        test_g_single_caliber_guard,
        test_d2_view_consistency_pinned_persisted,
        test_typed_marker_not_in_model_bytes,
        test_tail_start_kernel_single_source_and_empty_storage,
        test_compaction_turn_predicate_is_typed,
        test_p0_4_soft_ratio_has_visible_effect,
        test_a6_skip_reasons_single_source,
        test_compaction_defaults_single_source,
        test_compaction_new_knobs_take_effect,
        test_tail_rounds_ignore_compaction_marker,
        test_tail_break_keeps_region_for_heavy_turns,
        test_compaction_marker_carries_view_anchor,
        test_fold_input_tool_calls_all_results_and_no_tail,
        test_previous_summary_merged_single_active_marker,
        test_previous_summary_event_preserved_and_replay,
        test_summary_prompt_tag_contract,
        test_llm_summarizer_uses_tag_prompt,
        test_summary_validation_hard_invalid,
        test_summary_validation_exact_soft_canonical,
        test_summary_structure_gate_zero_sections_reject,
        test_summary_structure_gate_one_to_seven_soft,
        test_llm_summarizer_validates_output_contract,
        test_compaction_schema_status_result_event_context,
        test_llm_summarizer_no_response_falls_back,
        test_injected_flag_uses_capability_not_session_acceptance,
        test_event_context_wired_to_llm_summarizer,
        test_latest_request_usage_uses_last_not_total,
        test_latest_request_usage_legacy_ledger,
        test_cmd_compact_resets_usage_seed,
        test_manual_compaction_usage_thresholds,
        test_auto_compaction_usage_boundary_no_regression,
        test_usage_floor_resume_window_branch_reset,
        test_ledger_last_and_no_step_usage_boundary,
        test_previous_summary_usage_boundary_replay,
        test_compaction_event_observability,
        test_compaction_window_schema_and_missing_refs,
        test_summary_prompt_is_outside_main_context,
        test_summary_only_cleanup_removes_reasoning_in_memory,
        test_summary_only_cleanup_eventless_turn_copy,
        test_cleanup_overlay_survives_compaction_pin,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n压缩测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n压缩测试全部通过 ✅（{len(tests)} 项）")
