#!/usr/bin/env python3
"""
运行时不变量编号清单（2026-08-14——dsh 借鉴项 ③：不变量文化）。

dsh 精华三纪律的落地（实考 packages/runtime-diagnostics/invariants）：
1. 只断言模块拥有的跨事件/关系（拒绝伪断言——dsh 整改教训）
2. 注册穷尽性：每条不变量在本文编号表态（有契约或明确"无运行时不变量"
   理由——空项也必须写理由，见文件末尾）
3. 断言即测试：每条有直接断言，或明确指向锁定它的既有套件（不重复造断言）

双态：默认 warn（生产 0 回归）；DACH_STRICT_INVARIANTS=1 时 fail-fast。

运行：python tests/test_invariants.py
"""

import os
import sys
import warnings

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.invariants import InvariantError, invariant


def _invariant_default_warns(message, package):
    """断言默认模式产出 RuntimeWarning（不抛——生产 0 回归）。"""
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        invariant(False, message, package=package)
    assert any("不变量" in str(x.message) and message in str(x.message) for x in w), \
        f"默认模式应 warn: {[str(x.message) for x in w]}"
    # 严格模式 fail-fast
    os.environ["DACH_STRICT_INVARIANTS"] = "1"
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                invariant(False, message, package=package)
                assert False, "严格模式应抛 InvariantError"
            except InvariantError as exc:
                assert package in str(exc) and message in str(exc), exc
    finally:
        os.environ.pop("DACH_STRICT_INVARIANTS", None)
    # 条件成立时不动作
    invariant(True, "不触发", package=package)


# ============================================================
# I1 缓存红线：系统消息字节稳定（同配置两次装配一致）
# 拥有者：orch（assemble_session）——前缀缓存命中前提
# ============================================================

def test_i1_system_bytes_stable():
    from deeparche.orch.bootstrap import build_agent
    import tempfile
    # 2026-08-19（污染修复）：work_dir 用临时目录——此前 os.getcwd()
    # 在代码目录建 .deeparche（全量测试在 code\deeparche 跑——污染）
    work = tempfile.mkdtemp(prefix="inv_")
    r1 = build_agent(api_key="sk-test", base_url="https://a/v1",
                     model="mimo-v2.5-pro", work_dir=work)
    r2 = build_agent(api_key="sk-test", base_url="https://a/v1",
                     model="mimo-v2.5-pro", work_dir=work)
    assert r1.session.system_message == r2.session.system_message
    assert len(r1.session.system_message) > 0
    print("✅ I1 缓存红线（系统消息字节稳定）")


# ============================================================
# I2 CANCELLED_MARKER 单源（loop/stream/turn 引用同一对象）
# 拥有者：core/api——轮次未完成标记的判定一致
# ============================================================

def test_i2_cancelled_marker_single_source():
    from deeparche.core.loop import CANCELLED_MARKER as CM_LOOP
    from deeparche.orch.service.stream import CANCELLED_MARKER as CM_STREAM
    from deeparche.orch.turn import CANCELLED_MARKER as CM_TURN
    assert CM_LOOP is CM_STREAM is CM_TURN, "三处必须同一常量对象（单源）"
    print("✅ I2 CANCELLED_MARKER 单源（三处同一对象）")


# ============================================================
# I3 工具注册 _insert 单点（register 装饰器与 add 同形状）
# 拥有者：core.tools——注册路径归一
# ============================================================

def test_i3_tool_registry_single_insert():
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    explicit_params = {"type": "object", "properties": {"text": {"type": "string"}}}

    # add 程序化路径（显式 schema 原样保留）
    reg.add(name="echo_a", description="回显",
            parameters=explicit_params, fn=lambda text="x": text)

    @reg.register(name="echo_b", description="回显")
    def echo_b(text: str = "x") -> str:
        return text

    @reg.register(name="echo_c", description="回显")
    def echo_c(text: str = "x") -> str:
        return text

    # 单点证据 ①：add 显式 schema 原样（不经推断路径）
    assert reg.get("echo_a").parameters == explicit_params
    # 单点证据 ②：同形状 fn 的装饰器推断 schema 一致（同一 _insert 路径）
    assert reg.get("echo_b").parameters == reg.get("echo_c").parameters
    # 单点证据 ③：两路径产物均可执行（同一注册表语义）
    assert reg.get("echo_a").fn("hi") == "hi"
    assert reg.get("echo_b").fn("hi") == "hi"
    print("✅ I3 工具注册单点（add 原样 / 推断一致 / 均可执行）")


# ============================================================
# I4 工具调用 ↔ 结果 1:1 配对（loop 运行时守卫——默认 warn）
# 拥有者：core.loop——悬挂调用防御（历史根因区）
# ============================================================

def test_i4_tool_pairing_guard():
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop(**kw):
        return "ok"

    class FakeLLM:
        def __init__(self):
            self.count = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.count += 1
            if self.count == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "name": "noop", "arguments": {}, "id": "call_1"})
                yield StreamEvent(type="done", content="")
            else:
                yield StreamEvent(type="text", delta="收敛")
                yield StreamEvent(type="done", content="收敛")

    # 正常配对：无告警
    loop = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                     tools=tools)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        list(loop.run_stream("hi"))
    assert not any("配对破裂" in str(x.message) for x in w), \
        f"正常配对不应告警: {[str(x.message) for x in w]}"

    # 破坏配对（monkeypatch execute_parallel 丢结果）→ C3：发送前断言失败
    real_exec = tools.execute_parallel
    tools.execute_parallel = lambda calls, n, **kwargs: []
    try:
        from deeparche.core.context import ToolBatchError

        loop2 = AgentLoop(llm=FakeLLM(), context=ContextManager(system_message="s"),
                          tools=tools)
        try:
            list(loop2.run_stream("hi"))
        except (ValueError, ToolBatchError) as exc:
            # OUT-000249：build_request 在投影前先拒绝 non-closed 批次
            assert ("工具配对破裂" in str(exc)
                    or "未闭合/损坏" in str(exc)), exc
        else:
            raise AssertionError("工具配对破裂必须 fail-loud，不再出网前修复")
    finally:
        tools.execute_parallel = real_exec
    print("✅ I4 工具调用↔结果 1:1 配对守卫（正常静默 + 破裂 fail-loud）")


# ============================================================
# I5 revert 栈回退点递减（运行时守卫）
# 拥有者：orch.revert——软回退视图收敛
# ============================================================

def test_i5_revert_stack_monotonic():
    from deeparche.product.orch.revert import _apply_step

    # 合法（target_seq <= head_seq）：无告警
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        _apply_step({}, None, target_event_id="t", target_seq=0,
                    head_event_id="h", head_seq=1)
    assert not any("越过视图头" in str(x.message) for x in w), w

    # 非法（target_seq > head_seq）：默认 warn + 严格抛错
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        _apply_step({}, None, target_event_id="t", target_seq=5,
                    head_event_id="h", head_seq=3)
    assert any("越过视图头" in str(x.message) for x in w), w
    print("✅ I5 revert 分支头守卫（target_seq 不得越过 head_seq）")


# ============================================================
# I6-I9：锁定于既有套件（引用声明——不重复造断言）
# ============================================================

def test_i10_layer_direction_orch_clean():
    """依赖方向不变量（2026-08-26 编排能力回归编排）：orch 零 api/cli import。

    业务逻辑单源在 orch（actions/turn/stream）——api 只 re-export 兼容。
    orch 层任何 import api/cli 都视为分层破坏（运行时检查——注释除外）。
    """
    import pathlib as _pl
    orch_dir = _pl.Path(__file__).parent.parent / "orch"
    bad = []
    for f in sorted(orch_dir.rglob("*.py")):
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith('"""'):
                continue
            # S2 平台/产品分层：orch 零 api/cli 展示依赖（product.api/cli 属展示侧）；
            # 产品编排子域（product.orch）临时耦合由纯度白名单冻结（Block 3 去耦）
            if ("deeparche.api" in line or "deeparche.product.cli" in line
                    or "deeparche.product.api" in line):
                bad.append(f"{f.name}:{i}: {stripped[:60]}")
    assert not bad, f"orch 层违反依赖方向（零 api/cli import）: {bad[:3]}"


def test_i11_kernel_zero_subagent_cognition():
    """内核零认知不变量（2026-09-10 Phase 2）：core 不再持有子代理工具族名单。

    管理族名单是视图元数据（orch/tool_families.py）——core/tools.py 若
    重新出现 SUBAGENT_TOOL_NAMES，即违"内核对具体能力零认知"。
    """
    import deeparche.core.tools as ct
    assert not hasattr(ct, "SUBAGENT_TOOL_NAMES"), \
        "core.tools 不应持有子代理工具族名单（已外迁 orch/tool_families）"
    from deeparche.orch.tool_families import SUBAGENT_TOOL_NAMES as names
    # I11 意图 = "内核零认知"（core.tools 无该符号）；计数只是附带钉死
    # （T5 新增 subagent_steer ⇒ 7 → 8）
    assert "subagent" in names and len(names) == 11, names
    print("✅ I11 内核零认知（管理族名单在 orch，core 无该符号）")


def test_i12_injection_cache_safe_append_only():
    """I12 注入缓存安全：已发送历史字节零触碰（尾部追加）；未发送轮首可折入。

    2026-09-14 修复回归（ROADMAP §零.3）：此前未消耗注入无条件前插到最后
    一条 user 消息——该消息已发送时改写请求历史位点（缓存前缀失效）。
    """
    from deeparche.core.context import ContextManager
    ctx = ContextManager("sys")
    ctx.add_user("第一轮")
    m1 = ctx.build_messages()          # 发送：user 消息进入"已发送"水位
    ctx.inject("后台结果")
    m2 = ctx.build_messages()
    assert m2[0] == m1[0], "system 字节变化"
    assert m2[1] == m1[1], "已发送 user 消息字节被改写（缓存红线破坏）"
    assert len(m2) == len(m1) + 1 and m2[-1]["role"] == "user" \
        and "后台结果" in (m2[-1]["content"] or ""), m2
    # C1：注入已是持久 NoticeEvent——即使新轮未发送也独立追加，
    # 不再折入 user（实时/sessions resume 同一投影）。
    ctx2 = ContextManager("s")
    ctx2.add_user("新轮")
    ctx2.inject("注入A")
    m3 = ctx2.build_messages()
    assert len(m3) == 3, m3
    assert m3[1]["content"] == "新轮"
    assert "注入A" in (m3[2]["content"] or "")
    print("✅ I12 注入缓存安全（已发送零触碰 + 通知独立事件）")


def test_i13_compaction_summary_event_passthrough():
    """I13 压缩摘要事件链路：loop extra → DisplayEvent.extra（落盘唯一来源）。

    2026-09-14 修复回归：此前 orch 转换层丢 extra → 展示层恒取 None →
    摘要永不进入 messages_log（回滚/恢复视图与缓存复现断链）。
    """
    from types import SimpleNamespace
    from deeparche.orch.service.stream import StreamSession
    fake = SimpleNamespace(_thinking=False, _thinking_parts=[])
    raw = SimpleNamespace(
        type="compaction", delta="end",
        extra={"summary": "<compaction-summary index=1>x</compaction-summary>"})
    out = StreamSession._convert(fake, raw)
    assert len(out) == 1, out
    assert out[0].extra.get("summary", "").startswith("<compaction-summary"), \
        f"extra 未透传: {out[0].extra}"
    start = StreamSession._convert(
        fake, SimpleNamespace(type="compaction", delta="start", extra=None))
    assert start[0].extra == {}, start[0].extra
    print("✅ I13 压缩摘要 extra 透传（回滚视图落盘链）")


def test_i14_stream_abandon_close_is_safe():
    """I14 弃流安全：消费者提前 close 生成器不触发 GeneratorExit 期间 yield。

    2026-09-14 修复回归：`finally` 内的 flush/提醒事件 yield——弃流时
    RuntimeError: generator ignored GeneratorExit（展示层弃流噪音/收口中断）。
    """
    from types import SimpleNamespace
    from deeparche.orch.service.stream import StreamSession

    class FakeLoop:
        def run_stream(self, user_input, media_parts=None):
            for i in range(5):
                yield SimpleNamespace(type="text", delta=f"chunk{i}",
                                      extra=None)
            yield SimpleNamespace(type="done", content="", usage=None,
                                  extra=None)

        def cancel(self):
            pass

    fake = SimpleNamespace(
        _loop=FakeLoop(), _user_input="hi", _media_parts=None,
        _env_filter=SimpleNamespace(flush=lambda: ""),
        _thinking_parts=[], _raw_done_content=None, _subagent_mgr=None,
        final_content="")
    it = StreamSession.__iter__(fake)
    next(it)
    it.close()  # 提前弃流——不得抛 RuntimeError

    # 扩展（OUT-000244）：真实 AgentLoop + StreamSession 弃流后
    # 上下文配对有效（核心 finalizer 经内层 run_stream.close 触发）
    from deeparche.core.context import TOOL_ABORTED_TEXT, ContextManager
    from deeparche.core.errors import TOOL_CANCELLED
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent
    from deeparche.tests._approval_fixture import DenyPort

    reg = ToolRegistry()

    @reg.register(name="danger", description="danger",
                  parameters={"type": "object", "properties": {}})
    def danger() -> str:
        return "should not run"

    class OneCallLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="tool_call", tool_call={
                "id": "c1", "name": "danger", "arguments": {}})
            yield StreamEvent(type="done")

    ctx = ContextManager(system_message="s")
    loop = AgentLoop(llm=OneCallLLM(), context=ctx, tools=reg, max_turns=2,
                     safety_checker=lambda name, resources: ("ask", "需审批"),
                     approval=DenyPort())
    ss = StreamSession(loop, "go")
    outer = iter(ss)
    for ev in outer:
        if ev.type == "confirm_request":
            break
    else:
        raise AssertionError("未到达 confirm_request")
    outer.close()  # 弃流 → StreamSession.close 内层 → AgentLoop finalizer
    turns = ctx.turns
    assert [t.role for t in turns] == ["user", "assistant", "tool"], turns
    part = turns[-1].parts[0]
    assert part.tool_call_id == "c1", part
    assert part.tool_result == TOOL_ABORTED_TEXT, part
    assert part.error_code == TOOL_CANCELLED, part
    ctx.build_request()
    ctx.add_user("next")
    ctx.build_request()
    print("✅ I14 弃流安全 + 上下文闭合（close 不抛 + 批次补取消 + 会话可续）")


def test_i15_tool_round_narrative_persisted_like_sent():
    """I15 落盘形状=实发形状：工具轮叙述随 tool_call 条目；终稿=末轮正文。

    2026-09-14 修复回归：此前 append_tool_call content=None + 终稿写跨轮
    累积 → 重建后叙述位置错误、与实发不一致（缓存复现/回滚视图失真）。
    """
    from types import SimpleNamespace
    from deeparche.orch.service.stream import StreamSession
    from deeparche.tests.support.context_fixture import context_from_messages

    class FakeLoop:
        def run_stream(self, user_input, media_parts=None):
            yield SimpleNamespace(type="text", delta="先查一下", extra=None)
            yield SimpleNamespace(type="tool_call", tool_call_id="c1",
                                  tool_name="t", tool_arguments={"a": 1},
                                  extra=None)
            yield SimpleNamespace(type="tool_result", tool_call_id="c1",
                                  tool_name="t", tool_result="r",
                                  tool_status="ok", extra=None)
            yield SimpleNamespace(type="text", delta="终答在此", extra=None)
            yield SimpleNamespace(type="done", content="终答在此", usage=None,
                                  extra=None)

        def cancel(self):
            pass

    ss = StreamSession(FakeLoop(), "x")
    list(ss)
    entries = ss.log.to_list()
    assert entries[0]["role"] == "assistant"
    assert entries[0]["content"] == "先查一下", entries[0]
    assert entries[0]["tool_calls"], entries[0]
    assert ss.last_round_content == "终答在此", ss.last_round_content
    assert ss.final_content == "先查一下终答在此", \
        "final_content 保持跨轮累积语义（展示契约）"
    full = entries + [{"role": "assistant", "content": ss.last_round_content}]
    turns = context_from_messages("SYS", full).turns
    assert [p.type for p in turns[0].parts] == ["text", "tool_call"], \
        turns[0].parts
    assert turns[-1].text == "终答在此"
    print("✅ I15 落盘形状=实发（叙述随工具条目；终稿=末轮）")


def test_i6_to_i9_locked_in_suites():
    """引用声明：以下不变量已有专用套件锁定（单一断言来源）。"""
    from deeparche.core.errors import is_tool_error_code
    # I6 错误码四码集中 + 非空才落库 → test_tool_error_codes.py
    assert is_tool_error_code(None)  # 轻量冒烟（契约仍在此可见）
    # I7 fallback 首项后不切换 → test_providers.py
    # I8 usage 终止路径完整性 → test_llm_errors.py
    # I9 错误码不进模型消息字节 → test_tool_error_codes.py
    import importlib.util
    for suite in ("test_tool_error_codes", "test_providers", "test_llm_errors"):
        spec = importlib.util.find_spec(suite)
        assert spec is not None, f"锁定套件缺失: {suite}"
    print("✅ I6-I9 锁定引用（错误码/fallback/usage/字节红线——既有套件单一断言来源）")


# ============================================================
# 双态 helper 行为（默认 warn / 严格 fail-fast）
# ============================================================

def test_dual_mode_helper():
    _invariant_default_warns("测试不变量关系", "test")
    print("✅ invariant 双态（默认 warn + 严格抛错 + 成立静默）")


# ============================================================
# 空项表态（dsh 纪律 3：无运行时不变量必须给理由）
# ============================================================

# llm 层（adapter/fallback/pricing）：无运行时不变量——协议转换层无
#   自有可变状态跨事件关系（纯函数/委托）；正确性由 test_providers /
#   test_usage_parsing 锁定（引用声明 I7）。
# cli/api 展示层：无运行时不变量——消费契约由 api 层规范化（DisplayEvent
#   字段即契约）；渲染正确性由 test_cli_integration / test_completer 锁定。
# builtin 工具层：无运行时不变量——工具 = name+desc+schema+fn 纯函数；
#   副作用边界由沙箱/安全策略（core 层）守卫，工具层无自有跨事件状态。


if __name__ == "__main__":
    tests = [
        test_i1_system_bytes_stable,
        test_i2_cancelled_marker_single_source,
        test_i3_tool_registry_single_insert,
        test_i4_tool_pairing_guard,
        test_i5_revert_stack_monotonic,
        test_i6_to_i9_locked_in_suites,
        test_i10_layer_direction_orch_clean,
        test_i11_kernel_zero_subagent_cognition,
        test_i12_injection_cache_safe_append_only,
        test_i13_compaction_summary_event_passthrough,
        test_i14_stream_abandon_close_is_safe,
        test_i15_tool_round_narrative_persisted_like_sent,
        test_dual_mode_helper,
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
        print(f"\n不变量清单: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n不变量清单全部通过 ✅（{len(tests)} 项）")
