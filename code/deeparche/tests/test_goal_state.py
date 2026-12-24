#!/usr/bin/env python3
"""会话级目标状态机测试（P3——`product/orch/goal.py`）。

为什么必须有这些断言（每条都钉一个**机制**，不是"看起来对"）
------------------------------------------------------------
1. **同一时刻仅 1 个活跃目标**：多目标并行会把轮次/成本闸门摊薄 ⇒ 建立第二个必须**可见拒绝**。
2. **三条硬闸门无条件生效**：轮次上限 / 成本上限 / 连续无进展——由 `record_round` 单入口触发，
   **不依赖调用方自觉**（这是"防成本爆炸"的核心）。
3. **`resume` 不重置预算**：因越界暂停的目标，唤醒**必须显式加预算**——否则唤醒就是绕过成本闸门的后门。
   `manual` / `no_progress` 暂停可直接解（后者清零 streak）。
4. **`progressed` 三态**：True 清零 / False +1 / **None 不计**（无法判定时不猜测）。
5. 落盘两态：**默认内存 ⇒ 不落盘**；注入会话级策略 ⇒ 有落点、**原子写**（目录里不留
   临时文件）、文件损坏 ⇒ **可见错误**（不装作没目标）、缺失 ⇒ None。
   （落点属**会话级** `<sessions_dir>/<sid>/.state/goal.json`——由
   `product/orch/session_store.py` 的旁路产物名册整体携带；工作区级 `goal.json`
   落点已于 R4 废弃，见 `tests/test_session_sidecars.py` 的携带验证。）

运行：python tests/test_goal_state.py
"""

import json
import os
import sys
from contextlib import contextmanager

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import (  # noqa: E402
    assert_raises, scratch_path, setup_stdout,
)

from deeparche.product.orch.goal import (                              # noqa: E402
    ACTIVE, DONE, PAUSED, PAUSE_COST, PAUSE_MANUAL, PAUSE_NO_PROGRESS,
    PAUSE_RESTART, PAUSE_ROUNDS, GoalError, GoalStore, describe, finish,
    gate_reason, lock, pause, record_round, resume, set_goal,
)


def _ws() -> str:
    return scratch_path("p3goal_")


@contextmanager
def _as_other_process(G, mark: str = "run-other-process"):
    """模拟"另一个进程"：替换**进程标记单源**（`goal.current_run_mark`）。

    为什么替换函数而不是伪造文件内容（F2 2026-10-13）：`run_mark` 现由
    `GoalStore.save()` 每次落盘盖章 ⇒ 生产路径**确实会**建立该前置；
    模拟"新进程"= 让本进程的标记变一个值，不需要手写 JSON。
    此前单测手工预写 `run_mark="run-old"` 自造前置——而当时生产路径根本不写
    `run_mark` ⇒ 重启保护恒空转却被该前置掩盖。
    """
    orig = G.current_run_mark
    G.current_run_mark = lambda: mark
    try:
        yield mark
    finally:
        G.current_run_mark = orig


def test_persist_location_and_empty_text_refused():
    """落点两态（**默认内存 ⇒ 不落盘**；注入 ⇒ 会话级落盘）+ 空正文拒绝 + 损坏可见。"""
    from deeparche.product.orch import goal as G
    from deeparche.product.tools._state import ToolStateStore

    wd = _ws()
    # ① 默认：内存 ⇒ 无落点（**默认不落盘**——底座语义）
    mem = GoalStore(wd)
    assert mem.path is None, mem.path
    assert mem.load() is None, "无目标时应返回 None（不是抛错）"
    try:
        set_goal(mem, "   ")
        raise AssertionError("空正文必须拒绝")
    except GoalError as exc:
        assert "不能为空" in str(exc), exc
    # ② 注入落盘实现（会话级策略的形态）⇒ 有落点、原子写、往返一致
    store = G.GoalStore(wd, state=ToolStateStore(wd, tool="goal"))
    goal = set_goal(store, "把 X 做完", max_rounds=3, max_cost=1.5, max_no_progress=2)
    assert store.path is not None and store.path.is_file(), store.path
    leftovers = [p.name for p in store.path.parent.glob(".*tmp")]
    assert not leftovers, f"原子写不得残留临时文件：{leftovers}"
    again = store.load()
    assert again is not None and again.text == "把 X 做完" and again.id == goal.id
    assert again.budget["max_rounds"] == 3 and again.budget["max_no_progress"] == 2
    # ③ 损坏 ⇒ 可见错误（不静默当作无目标）
    store.path.write_text("{ not json", encoding="utf-8")
    try:
        store.load()
        raise AssertionError("损坏文件必须可见报错")
    except GoalError as exc:
        assert "无法解析" in str(exc), exc
    print("✅ 默认内存（不落盘）+ 注入落盘（原子写/往返）+ 空正文拒绝 + 损坏可见")


def test_only_one_active_goal():
    """同一时刻仅 1 个活跃目标：未结项时建立第二个 ⇒ 可见拒绝；`done` 后可新建。"""
    wd = _ws()
    store = GoalStore(wd)
    first = set_goal(store, "目标一")
    for state in (ACTIVE, PAUSED):        # active 与 paused 都算"未完成"
        if state == PAUSED:
            pause(store, reason=PAUSE_MANUAL)
        try:
            set_goal(store, "目标二")
            raise AssertionError(f"存在 {state} 目标时不得再建（预算闸门会被摊薄）")
        except GoalError as exc:
            assert first.id in str(exc), exc
            # 目标 ID 与中文括号之间有一个空格（双击 id 不连带括号）
            assert f"已有未完成目标 {first.id} （state={state}）——" in str(exc), exc
    finish(store)
    second = set_goal(store, "目标二")
    assert second.id != first.id and store.load().state == ACTIVE
    print("✅ 仅 1 个活跃目标（active/paused 都拦；done 后可新建）")


def test_hard_gates_trip_automatically():
    """三条硬闸门：越界即自动暂停（不依赖调用方自觉）。"""
    # ① 轮次
    st = GoalStore(_ws())
    set_goal(st, "轮次闸门", max_rounds=2, max_cost=100.0, max_no_progress=99)
    record_round(st, rounds=1); record_round(st, rounds=1)
    g = st.load()
    assert g.state == PAUSED and g.pause_reason == PAUSE_ROUNDS, (g.state, g.pause_reason)
    assert g.id in describe(g, cfg=st.goal_cfg) and "/goal resume" in describe(g, cfg=st.goal_cfg), \
        "展示须给出契约值（id/状态）与续跑命令锚点（不耦合文案）"
    # ② 成本
    st2 = GoalStore(_ws())
    set_goal(st2, "成本闸门", max_rounds=99, max_cost=0.5, max_no_progress=99)
    record_round(st2, cost_delta=0.5)
    g2 = st2.load()
    assert g2.state == PAUSED and g2.pause_reason == PAUSE_COST, (g2.state, g2.pause_reason)
    # ③ 连续无进展
    st3 = GoalStore(_ws())
    set_goal(st3, "无进展闸门", max_rounds=99, max_cost=99.0, max_no_progress=2)
    record_round(st3, progressed=False); record_round(st3, progressed=False)
    g3 = st3.load()
    assert g3.state == PAUSED and g3.pause_reason == PAUSE_NO_PROGRESS, \
        (g3.state, g3.pause_reason)
    # 展示断言只锚**契约值/命令锚点**（项目纪律：不耦合中文文案子串）
    d3 = describe(g3, cfg=st3.goal_cfg)
    assert g3.id in d3 and PAUSED in d3 and PAUSE_NO_PROGRESS in d3, d3
    assert "/goal resume" in d3, d3
    print("✅ 硬闸门三条（轮次/成本/连续无进展 —— 越界即暂停，`describe` 给出续跑指引）")


def test_progressed_tristate_semantics():
    """`progressed` 三态：True 清零 / False +1 / None **不计**（无法判定不猜测）。"""
    st = GoalStore(_ws())
    set_goal(st, "进展语义", max_rounds=99, max_cost=99.0, max_no_progress=99)
    record_round(st, progressed=False)
    record_round(st, progressed=False)
    assert st.load().no_progress_streak == 2
    record_round(st, progressed=True)
    g = st.load()
    assert g.no_progress_streak == 0 and g.last_progress_at is not None, g
    record_round(st, progressed=None)
    record_round(st, progressed=None)
    assert st.load().no_progress_streak == 0, "None 不得被当成无进展计入"
    print("✅ 进展三态（True 清零 / False +1 / None 不计——不猜测）")


def test_resume_does_not_bypass_budget():
    """`resume` 不重置预算：越界暂停必须显式加预算；manual/no_progress 可直接解。"""
    st = GoalStore(_ws())
    set_goal(st, "预算不重置", max_rounds=1, max_cost=99.0, max_no_progress=99)
    record_round(st, rounds=1)
    assert st.load().state == PAUSED
    try:
        resume(st)                          # 无预算增量 ⇒ 拒绝（否则成了绕过闸门的后门）
        raise AssertionError("越界暂停后无预算增量不得唤醒")
    except GoalError as exc:
        assert "加预算" in str(exc), exc
    g = resume(st, add_rounds=5)
    assert g.state == ACTIVE and g.budget["max_rounds"] == 6, g.budget
    assert g.rounds_used == 1, "唤醒不得清零已用轮次"
    # no_progress：直接解 + 清零 streak
    st2 = GoalStore(_ws())
    set_goal(st2, "无进展唤醒", max_rounds=99, max_cost=99.0, max_no_progress=1)
    record_round(st2, progressed=False)
    g2 = resume(st2)
    assert g2.state == ACTIVE and g2.no_progress_streak == 0, g2
    # manual：直接解
    st3 = GoalStore(_ws())
    set_goal(st3, "手动暂停")
    pause(st3, reason=PAUSE_MANUAL, note="用户在忙")
    assert resume(st3).state == ACTIVE
    # done 不可复活
    finish(st3)
    try:
        resume(st3)
        raise AssertionError("已结项不得唤醒")
    except GoalError as exc:
        assert "已结项" in str(exc), exc
    print("✅ 唤醒不绕过预算（越界需显式加预算；manual/no_progress 直接解；done 不复活）")


def test_gate_judgement_single_source_and_wake_log_bounded():
    """闸门判定单源（`gate_reason` 与操作内部一致）+ 唤醒记录有界。"""
    st = GoalStore(_ws())
    g = set_goal(st, "判定单源", max_rounds=1, max_cost=99.0, max_no_progress=99)
    assert gate_reason(g) is None
    g.rounds_used = 1
    assert gate_reason(g) == PAUSE_ROUNDS
    g.state = PAUSED
    assert gate_reason(g) is None, "非 active 不再判越界（paused/done 本就不推进）"
    # 唤醒记录有界（给足预算——本用例只测"有界"，不测闸门）
    st2 = GoalStore(_ws())
    set_goal(st2, "有界唤醒", max_rounds=99999, max_cost=99999.0, max_no_progress=99999)
    for _ in range(60):
        pause(st2, reason=PAUSE_MANUAL)
        resume(st2)
    log = st2.load().wake_log
    assert len(log) <= 50, f"唤醒记录必须有界：{len(log)}（建立+暂停+唤醒共 >120 条）"
    assert json.dumps(log[0], ensure_ascii=False), "唤醒记录应可序列化"
    print("✅ 闸门判定单源（gate_reason）+ 唤醒记录有界（≤50）")


def test_lock_guard_matrix():
    """**锁定守卫矩阵**（2026-10-11 用户裁定）：锁定后**只有用户**能修改/变更/关闭；
    **暂停与继续推进不受限**（锁定不是冻结执行）。"""
    from deeparche.product.orch import goal as G

    wd = _ws()
    store = G.GoalStore(wd)
    G.set_goal(store, "锁定测试目标", by="user")
    G.lock(store, by="user", note="测试锁定")
    assert store.load().locked is True and store.load().locked_by == "user"

    for fn, args, what in ((G.finish, (), "结项（关闭）"),
                           (G.update_text, ("改过的正文",), "修改正文"),
                           (G.set_goal, ("新目标",), "替换目标（变更）")):
        try:
            fn(store, *args, by="agent")
            raise AssertionError(f"锁定后模型{what}应被拒")
        except G.GoalError as exc:
            assert "锁定" in str(exc) and "unlock" in str(exc), (what, exc)

    # 暂停 / 唤醒 / 推进：**模型也能做**（用户点名"暂停应当允许"）
    assert G.pause(store, by="agent", note="模型暂停").state == G.PAUSED
    assert G.resume(store, by="agent").state == G.ACTIVE
    assert G.record_round(store, rounds=1, progressed=True).rounds_used == 1

    # 用户侧不受限
    assert G.update_text(store, "用户改的正文", by="user").text == "用户改的正文"
    assert G.finish(store, by="user").state == G.DONE
    print("✅ 锁定守卫矩阵（模型禁改/禁关；暂停与推进不受限；用户不受限）")


def test_update_text_rules_and_legacy_file():
    """`update_text` 规则（空/一致/已结项 ⇒ 拒）+ **旧 goal.json 兼容**（缺 locked ⇒ 未锁定）。"""
    from deeparche.product.orch import goal as G

    wd = _ws()
    store = G.GoalStore(wd)
    G.set_goal(store, "原正文", by="user")
    for bad in ("   ", "原正文"):
        try:
            G.update_text(store, bad, by="user")
            raise AssertionError(f"{bad!r} 应被拒")
        except G.GoalError:
            pass
    g = G.update_text(store, "新正文", by="user")
    assert g.text == "新正文" and "原：" in (g.wake_log[-1].get("note") or "")
    G.finish(store, by="user")
    try:
        G.update_text(store, "再改", by="user")
        raise AssertionError("已结项不可修改")
    except G.GoalError:
        pass

    # 缺字段兼容（经注入的 state 写"无 locked 字段"的数据）⇒ 默认未锁定（安全默认：不锁）
    from deeparche.product.tools._state import ToolStateStore
    legacy_state = ToolStateStore(wd, tool="goal_legacy")
    legacy_state.write(G.GOAL_STATE_KEY, {"id": "goal-legacy", "text": "旧目标",
                                         "state": "active"})
    legacy = G.GoalStore(wd, state=legacy_state).load()
    assert legacy.locked is False and legacy.locked_at is None, legacy
    print("✅ update_text 规则 + 缺字段兼容（缺 locked ⇒ 默认未锁定）")


def test_describe_shows_lock_state():
    """`describe` 显示锁定态（用户与模型都能看到当前是否锁定 + 约束提示）。"""
    from deeparche.product.orch import goal as G

    wd = _ws()
    store = G.GoalStore(wd)
    G.set_goal(store, "看锁定行", by="user")
    assert "锁定：否" in G.describe(store.load(), cfg=store.goal_cfg)
    G.lock(store, by="user")
    d = G.describe(store.load(), cfg=store.goal_cfg)
    assert "锁定：是" in d and "模型不得修改" in d, d
    print("✅ describe 显示锁定行（是/否 + 约束提示）")


def test_goal_config_defaults_and_model_tighten_only():
    """`[tools.goal]` 声明配置（2026-10-11 裁定 C）：默认值来自配置；**模型只能收紧预算**。"""
    from deeparche.product.orch import goal as G

    # ① 配置节生效（toml 覆盖 + 缺省基线）
    cfg = G.resolve_goal_config({"goal": {"max_rounds": 4, "max_cost": 1.5}})
    assert cfg["max_rounds"] == 4 and cfg["max_cost"] == 1.5, cfg
    assert cfg["max_no_progress"] == G.DEFAULT_MAX_NO_PROGRESS, cfg      # 未覆盖 ⇒ 基线
    assert cfg["on_restart"] == "pause" and cfg["inject"] is True, cfg
    # 非法值不炸（保持基线）
    bad = G.resolve_goal_config({"goal": {"max_rounds": "x", "on_restart": "weird"}})
    assert bad["max_rounds"] == G.DEFAULT_MAX_ROUNDS and bad["on_restart"] == "pause", bad

    # ② 未传预算 ⇒ 取**配置默认**（而不是模块常量）
    wd = _ws()
    store = G.GoalStore(wd, tools_config={"goal": {"max_rounds": 4, "max_cost": 1.5}})
    g = G.set_goal(store, "配置默认目标", by="user")
    assert g.budget_of("max_rounds", 0) == 4, g.budget
    assert g.budget_of("max_cost", 0.0) == 1.5, g.budget   # 默认值类型决定转换（int 会截断）

    # ③ 模型传**更紧**⇒ 接受；传**放宽**⇒ 拒
    store2 = G.GoalStore(_ws(), tools_config={"goal": {"max_rounds": 4, "max_cost": 1.5}})
    tight = G.set_goal(store2, "收紧目标", by="agent", max_rounds=2, max_cost=0.5)
    assert tight.budget_of("max_rounds", 0) == 2, tight.budget
    assert tight.budget_of("max_cost", 0.0) == 0.5, tight.budget
    store3 = G.GoalStore(_ws(), tools_config={"goal": {"max_rounds": 4}})
    try:
        G.set_goal(store3, "放宽目标", by="agent", max_rounds=99)
        raise AssertionError("模型放宽预算应被拒")
    except G.GoalError as exc:
        assert "只能收紧" in str(exc), exc
    # 用户不受限
    loose = G.set_goal(store3, "用户放宽", by="user", max_rounds=99)
    assert loose.budget_of("max_rounds", 0) == 99
    print("✅ [tools.goal] 配置默认 + 模型只能收紧（放宽仍需用户）")


def test_negative_budgets_rejected_and_cost_baseline():
    """F1：负预算拒绝；set/resume 成本基线；暂停期成本不补记。"""
    from deeparche.product.orch.goal_lifecycle import GoalLifecycle

    wd = _ws()
    st = GoalStore(wd)
    for kwargs in ({"max_rounds": -1}, {"max_cost": -0.1},
                   {"max_no_progress": -2}):
        try:
            set_goal(st, "负预算", **kwargs)
            raise AssertionError(f"负预算必须拒绝：{kwargs}")
        except GoalError as exc:
            assert "负数" in str(exc), (kwargs, exc)
        assert st.load() is None, "拒绝后不得留下 active 目标"
    try:
        set_goal(st, "负成本基线", cost_total=-1.0)
        raise AssertionError("负 cost_total 必须拒绝")
    except GoalError as exc:
        assert "负数" in str(exc), exc

    g = set_goal(st, "成本基线", max_rounds=99, max_cost=99,
                 max_no_progress=99, cost_total=2.0)
    assert g.cost_mark == 2.0, g.cost_mark
    g = record_round(st, rounds=1, cost_total=3.0, progressed=True)
    assert g.cost_used == 1.0, g.cost_used
    pause(st, reason=PAUSE_MANUAL)
    # 暂停期累计到 5.0；resume 刷新 baseline，下一轮只记 6.0-5.0。
    life = GoalLifecycle(st, cost_provider=lambda: 5.0)
    g = life.resume(add_cost=10.0)
    assert g.cost_mark == 5.0 and g.cost_used == 1.0, (g.cost_mark, g.cost_used)
    g = record_round(st, rounds=1, cost_total=6.0, progressed=True)
    assert g.cost_used == 2.0, g.cost_used

    # 负数增量/记账同样可见拒绝，不 clamp。
    with assert_raises(GoalError):
        resume(st, add_rounds=-1)
    st2 = GoalStore(_ws())
    set_goal(st2, "负记账")
    for kwargs in ({"rounds": -1}, {"cost_total": -1.0},
                   {"cost_delta": -0.1}):
        try:
            record_round(st2, **kwargs)
            raise AssertionError(f"负记账必须拒绝：{kwargs}")
        except GoalError as exc:
            assert "负数" in str(exc), (kwargs, exc)
    assert st2.load().rounds_used == 0 and st2.load().cost_used == 0.0


def _turn_context(*, tool: bool = False, failed: bool = False,
                  repeats: int = 1):
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn

    ctx = ContextManager("SYS-GOAL")
    ctx.add_user("做一件事")
    for i in range(repeats):
        cid = f"c{i}"
        parts = []
        if tool:
            parts.append(Part(type="tool_call", tool_call_id=cid,
                              tool_name="read", tool_arguments={"path": "x"}))
        else:
            parts.append(Part(type="text", text="已完成（模型自述）"))
        ctx.add_assistant(Turn(role="assistant", parts=parts))
        if tool:
            ctx.add_tool_result(cid, "read", "ok" if not failed else "boom",
                                error_code=("TOOL_CRASH" if failed else None))
    return ctx


def test_stalled_turn_outcome_tristate_and_streak():
    """F1/G-03：TurnOutcome 从 turn/tool 事件派生；streak 只由 goal 保存。"""
    from deeparche.product.orch.goal_lifecycle import (
        GoalLifecycle, TurnOutcome, derive_turn_outcome,
    )

    assert derive_turn_outcome(_turn_context(tool=False)) is not None
    assert derive_turn_outcome(_turn_context(tool=False)).progressed is False
    assert derive_turn_outcome(_turn_context(tool=True)).progressed is True
    assert derive_turn_outcome(_turn_context(tool=True, failed=True)).progressed is False
    assert derive_turn_outcome(_turn_context(tool=True, repeats=5)).progressed is False
    assert TurnOutcome(3, 0, 0, reliable=False).progressed is None

    ctx_empty = __import__("deeparche.core.context", fromlist=["ContextManager"]).ContextManager("SYS")
    assert derive_turn_outcome(ctx_empty) is None

    st = GoalStore(_ws())
    set_goal(st, "stalled", max_rounds=99, max_cost=99, max_no_progress=2)
    life = GoalLifecycle(st, context=_turn_context(tool=False))
    life.complete_turn()
    assert st.load().no_progress_streak == 1, st.load()
    life.complete_turn()
    g = st.load()
    assert g.state == PAUSED and g.pause_reason == PAUSE_NO_PROGRESS, g

    st2 = GoalStore(_ws())
    set_goal(st2, "progress", max_rounds=99, max_cost=99, max_no_progress=2)
    life2 = GoalLifecycle(st2, context=_turn_context(tool=True))
    life2.complete_turn()
    assert st2.load().no_progress_streak == 0, st2.load()


def test_g09_pack_off_and_after_turn_gate():
    """F1.1：pack off 关闭当前派生 block；不触 goal.json/EventLog。"""
    import warnings
    from deeparche.product.orch import goal as G
    from deeparche.product.orch.goal_lifecycle import GoalLifecycle
    from deeparche.product.orch.goal_projection import (
        complete_session_turn, reconcile, reconcile_session,
    )
    from deeparche.product.tools.registry import goal_pack_enabled
    from deeparche.core.tools import ToolRegistry

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cfg = resolve_config_for_test({"goal": {"inject": False,
                                                "auto_continue": True}})
    assert cfg["auto_continue"] is False and cfg["inject"] is False, cfg
    assert any("inject=false" in str(w.message) for w in caught), caught

    assert goal_pack_enabled(tools_config={"product_packs": False}) is False
    assert goal_pack_enabled(registry=ToolRegistry(),
                             tools_config={"product_packs": True}) is False

    wd, sid = _ws(), "ses_pack_off"
    ctx = _turn_context(tool=False)
    store = GoalLifecycle.for_session(
        work_dir=wd, session_id=sid, tools_config=None, context=ctx).store
    goal = set_goal(store, "pack off 目标", max_rounds=99)
    reconcile(ctx, goal, cfg=store.goal_cfg)
    assert any(G.INJECT_MARK_START in str(p.get("text", ""))
               for p in ctx.list_persistent()), "前置 active block 不存在"
    rounds = goal.rounds_used
    before_state = (goal.id, goal.state, goal.text, rounds)
    events_before = [
        (e.kind, json.dumps(dict(e.payload or {}), ensure_ascii=False,
                            sort_keys=True, default=str))
        for e in ctx.events
    ]

    complete_session_turn(
        work_dir=wd, session_id=sid, context=ctx,
        tools_config={"product_packs": False}, count=True)
    after = store.load()
    assert ctx.list_persistent() == [], "pack off 必须关闭当前派生 block"
    assert (after.id, after.state, after.text, after.rounds_used) == before_state
    assert after.rounds_used == rounds, "pack off 不得记账"
    assert events_before == [
        (e.kind, json.dumps(dict(e.payload or {}), ensure_ascii=False,
                            sort_keys=True, default=str))
        for e in ctx.events
    ], "EventLog turn 事件不得删除/改写"

    # pack on：按 goal.json 原状态正常投影，不引入 capability_disabled。
    reconcile_session(work_dir=wd, session_id=sid, context=ctx,
                      tools_config=None, enabled=True)
    assert any(G.INJECT_MARK_START in str(p.get("text", ""))
               for p in ctx.list_persistent()), "pack on 未恢复投影"
    assert "capability_disabled" not in json.dumps(
        ctx.list_persistent(), ensure_ascii=False)

    # 恢复路径 pack off：仍清理 stale block，不改历史。
    reconcile_session(work_dir=wd, session_id=sid, context=ctx,
                      tools_config={"product_packs": False}, enabled=False)
    assert ctx.list_persistent() == [], "reconcile_session pack off 未清理"
    assert store.load().rounds_used == rounds

    # context 不可用：必须 warning，不能静默当已清理。
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        complete_session_turn(
            work_dir=wd, session_id=sid, context=None,
            tools_config={"product_packs": False}, count=True)
        reconcile_session(
            work_dir=wd, session_id=sid, context=None,
            tools_config={"product_packs": False}, enabled=False)
    assert sum("context 不可用" in str(w.message) for w in caught) >= 2, caught


def resolve_config_for_test(tools_config):
    """局部别名：避免与测试内 `resolve` 名称冲突。"""
    from deeparche.product.orch.goal import resolve_goal_config
    return resolve_goal_config(tools_config)


def test_inject_render_restart_guard_and_request_finish():
    """续跑注入渲染 / 重启保护 / 结项降级（2026-10-11 用户裁定）。"""
    from deeparche.product.orch import goal as G

    # ① 注入段：标记 + 状态行 + 正文（截断**可配**）+ 继续规则
    wd = _ws()
    store = G.GoalStore(wd, tools_config={"goal": {"inject_text_max": 8}})
    g = G.set_goal(store, "这是一个很长的目标正文用于验证截断", by="user")
    seg = G.render_inject(g, cfg=store.goal_cfg)
    assert G.INJECT_MARK_START in seg and G.INJECT_MARK_END in seg, seg
    assert "id=" in seg and "状态=active" in seg and "预算：" in seg, seg
    assert "目标：这是一个很长的目…" in seg, seg             # 截断按配置（8 字——按字符切）
    assert "继续规则：" in seg, seg
    assert G.INJECT_MARK_START in G.render_inject(g, text_max=0), "text_max=0 ⇒ 不截断"

    # ② 重启保护：**走真实路径**——建立目标（`save` 盖章为本进程标记）⇒ 换成
    #    "另一个进程"的标记 ⇒ 恢复时自动 pause(restart) + 可见提示。
    st = G.GoalStore(_ws())
    G.set_goal(st, "重启保护目标", by="user")
    assert st.load().run_mark, "生产路径必须盖章 run_mark（F2 判据的前提）"
    with _as_other_process(G):
        got, hint = G.mark_runtime(st)
    assert got.state == G.PAUSED and got.pause_reason == G.PAUSE_RESTART, got
    assert hint and "重启保护" in hint, hint
    # 同进程再跑一次 ⇒ 标记已同 ⇒ 不动；keep 配置 ⇒ 不暂停（只更新标记）
    assert G.mark_runtime(st)[1] == "", "同进程 ⇒ 不再暂停"
    st2 = G.GoalStore(_ws(), tools_config={"goal": {"on_restart": "keep"}})
    G.set_goal(st2, "keep 目标", by="user")
    with _as_other_process(G):
        got2, hint2 = G.mark_runtime(st2)
    assert got2.state == G.ACTIVE and hint2 == "", got2
    assert got2.run_mark == "run-other-process", "keep ⇒ 只更新标记"
    # **负控（红证）**：标记为空 = **修复前**生产路径的真实状态（`save` 不盖章
    # ⇒ 首建目标的 run_mark 恒为空 ⇒ 判据"非空且 ≠ 本次"短路）⇒ 保护不触发。
    # 这条锁住"F2 修的是什么"：若哪天盖章被去掉，上面 ② 会红，而这条负控会绿——
    # 两条一起才说明"修复的是前置建立，而不是放宽判据"。
    st5 = G.GoalStore(_ws())
    with _as_other_process(G, mark=""):
        G.set_goal(st5, "旧状态目标", by="user")
        assert st5.load().run_mark == "", "（负控前提：盖章被替换为空）"
        got5, hint5 = G.mark_runtime(st5)
    assert hint5 == "" and got5.state == G.ACTIVE, \
        "标记为空 ⇒ 不暂停——这正是修复前的行为（保护恒空转）"

    # ③ 结项降级：锁定 + agent ⇒ pause(locked_done_request)；user/未锁定 ⇒ 结项
    st3 = G.GoalStore(_ws())
    G.set_goal(st3, "降级目标", by="user")
    G.lock(st3, by="user")
    parked = G.request_finish(st3, by="agent", note="模型想结项")
    assert parked.state == G.PAUSED, parked
    assert parked.pause_reason == G.PAUSE_LOCKED_DONE, parked
    assert G.request_finish(st3, by="user").state == G.DONE, "用户不受锁定限制"
    st4 = G.GoalStore(_ws())
    G.set_goal(st4, "普通目标", by="user")
    assert G.request_finish(st4, by="agent").state == G.DONE, "未锁定 ⇒ 模型可结项"
    print("✅ 注入渲染（截断可配）+ 重启保护（pause/keep）+ 结项降级暂停")


def test_inject_messages_override_and_byte_identity():
    """D2（2026-10-16）：注入段文案**可配** + 未配置**逐字节不变**。

    为什么逐字节必须锁死：模板化最容易在拼接处翻车——多/少一个空格、`:.4f`
    退化成默认格式、条件片段 `{pause}` 被写成恒空串。这些用 `"id=" in seg`
    这类包含断言**全查不出来**，只有整串 `==` 能发现。

    期望值**写死字面量**（不是"再算一遍"）：它是改造前生产输出的快照，
    是这条锁的全部意义所在。
    """
    from deeparche.product.orch import goal as G

    store = G.GoalStore(_ws(), tools_config={"goal": {}})
    # 显式预算 ⇒ 期望值不依赖 `config.DEFAULTS["goal"]`（默认值改口径不该让本锁红）
    g = G.set_goal(store, "把 X 做完", by="user", max_rounds=4, max_cost=1.5,
                   max_no_progress=2)
    expect = (
        "<!-- goal-start -->\n"
        f"[目标] id={g.id} 状态=active\n"
        "预算：轮次 0/4｜成本 0.0000/1.5｜连续无进展 0/2\n"
        "目标：把 X 做完\n"
        "继续规则：推进该目标；每轮结束按**实际进展**记账（有/无进展）；"
        "预算越界会自动暂停；用户可 `/goal pause` 停止\n"
        "<!-- goal-end -->"
    )
    got = G.render_inject(g)
    assert got == expect, f"\n got={got!r}\nwant={expect!r}"
    assert "暂停原因" not in got, "无暂停原因 ⇒ {pause} 必须是空串（不留括号）"
    # 空串 = 内置默认（与 shell_notes / global_rules 同约定——空串不表达"关闭"）
    assert G.render_inject(g, inject_messages={"goal_inject": ""}) == expect
    # 他键/非表 ⇒ 不影响本段
    assert G.render_inject(g, inject_messages={"skills_updated": "x"}) == expect
    assert G.render_inject(g, inject_messages={}) == expect

    # 条件片段：有暂停原因时**在同一位置**展开（模板不改条件语义）
    paused = G.pause(store, reason=PAUSE_MANUAL, by="user")
    seg_p = G.render_inject(paused)
    assert f"[目标] id={g.id} 状态=paused（暂停原因=manual）\n" in seg_p, seg_p

    # 覆盖生效：占位符全部由消费方填（含 `{pause}` 条件片段与 `{cost}` 精度）
    over = {"goal_inject": "[G] {id}|{state}{pause}|{rounds}/{max_rounds}|"
                           "{cost:.2f}/{max_cost}|{streak}/{max_streak}|{body}"}
    seg_o = G.render_inject(g, inject_messages=over)
    assert seg_o == ("<!-- goal-start -->\n"
                     f"[G] {g.id}|active|0/4|0.00/1.5|0/2|把 X 做完\n"
                     "<!-- goal-end -->"), seg_o
    # 协议标记不可配：覆盖模板不得影响它们（每轮替换同段靠它）
    assert seg_o.startswith(G.INJECT_MARK_START + "\n"), seg_o
    assert seg_o.endswith("\n" + G.INJECT_MARK_END), seg_o
    print("✅ 注入段文案可配（goal_inject 覆盖生效 + 未覆盖逐字节不变 + 标记不可配）")


def test_tiered_cost_gates_goal_budget():
    """分档计费 × goal 预算闸门（2026-10-11 合并统一测试——cost 多轨 × goal）。

    场景：`max_cost` 卡在「低档够用、高档超预算」之间。钉住两点：
    1. 闸门判据取 `CostTracker.total_cost`——**逐 step 算钱**（非线性定价的
       正确口径；若按累计 usage 一次算价会虚高 ⇒ 闸门提前误触发）；
    2. 越界 ⇒ `record_round` **无条件**暂停（`PAUSE_COST`），不依赖调用方自觉。
    """
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing, PriceOverride

    pricing = ModelPricing(
        input_price=1.0, output_price=2.0, reasoning_price=2.0,
        cache_read_price=0.1,
        overrides=(PriceOverride(ctx_over=200_000, input_price=5.0,
                                 output_price=10.0, reasoning_price=10.0,
                                 cache_read_price=0.5),))
    store = GoalStore(_ws())
    g = set_goal(store, "分档预算联测", max_rounds=99, max_cost=0.5,
                 max_no_progress=99)
    assert g.state == ACTIVE, g.state

    tracker = CostTracker(pricing=pricing)

    def turn(n: int) -> float:
        u = Usage(input_tokens=n, cache_miss_tokens=n, output_tokens=1_000)
        tracker.add(u, steps=[u])            # 逐 step 口径（loop sink 同源）
        return tracker.total_cost

    # 轮1：50K 低档 = (50_000×1.0 + 1_000×2.0)/1e6 = 0.052 ⇒ 未越界
    c1 = turn(50_000)
    assert abs(c1 - 0.052) < 1e-9, c1
    g = record_round(store, rounds=1, cost_total=c1)
    assert g.state == ACTIVE and gate_reason(g) is None, (g.state, g.pause_reason)

    # 轮2：250K 跨档 = (250_000×5.0 + 1_000×10.0)/1e6 = 1.26 ⇒ 累计 1.312 > 0.5
    c2 = turn(250_000)
    assert abs(c2 - 1.312) < 1e-9, c2
    g = record_round(store, rounds=1, cost_total=c2)
    assert g.state == PAUSED and g.pause_reason == PAUSE_COST, \
        (g.state, g.pause_reason)
    assert abs(g.cost_used - c2) < 1e-9, (g.cost_used, c2)
    print("✅ 分档 × 预算闸门（低档不触发 / 跨档后 PAUSE_COST 自动暂停）")


def test_tiered_cost_stops_continuation():
    """分档计费 × 续跑停止（2026-10-11 合并统一测试——cost 多轨 × goal 续跑）。

    续跑来源的判定单源 = `gate_reason`：分档成本使预算越界 ⇒ 目标转 paused
    ⇒ 下一轮 `record_round` **可见拒绝**（续跑无法推进——不烧钱）；且唤醒必须
    由用户**显式加预算**且足够（续跑不自行放宽上限）。
    """
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing, PriceOverride

    pricing = ModelPricing(
        input_price=1.0, output_price=2.0, reasoning_price=2.0,
        cache_read_price=0.1,
        overrides=(PriceOverride(ctx_over=200_000, input_price=5.0,
                                 output_price=10.0, reasoning_price=10.0,
                                 cache_read_price=0.5),))
    store = GoalStore(_ws())
    set_goal(store, "分档续跑联测", max_rounds=99, max_cost=0.5,
             max_no_progress=99)
    tracker = CostTracker(pricing=pricing)
    u = Usage(input_tokens=250_000, cache_miss_tokens=250_000,
              output_tokens=1_000)
    tracker.add(u, steps=[u])
    g = record_round(store, rounds=1, cost_total=tracker.total_cost)
    assert g.state == PAUSED and g.pause_reason == PAUSE_COST, \
        (g.state, g.pause_reason)

    # 续跑再记一轮 ⇒ 可见拒绝（GoalError）——"续跑自然停止"的机制
    try:
        record_round(store, rounds=1, cost_total=tracker.total_cost)
    except GoalError as exc:
        assert "active" in str(exc), exc
    else:
        raise AssertionError("暂停后 record_round 必须拒绝（续跑不得推进）")

    # 唤醒须显式加预算（续跑不自行放宽）。resume 本身只加预算、**不立即判闸门**
    # ——不足额时下一轮 record_round 立刻再暂停（闸门单源在 record_round）
    g2 = resume(store, add_cost=0.1)
    assert g2.state == ACTIVE, g2.state
    g2 = record_round(store, rounds=1, cost_total=tracker.total_cost)
    assert g2.state == PAUSED and g2.pause_reason == PAUSE_COST, \
        (g2.state, g2.pause_reason)
    # 预算补足 ⇒ 恢复 active
    g3 = resume(store, add_cost=10.0)
    assert g3.state == ACTIVE, g3.state
    print("✅ 分档 × 续跑停止（越界即拒推进 / 唤醒须显式加预算且足够）")


def test_goal_projection_lifecycle_and_turn_gate():
    """goal.json → user 前缀块：set/pause/update/resume/complete 原地单块投影。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.goal_projection import (
        complete_turn, reconcile,
    )

    wd = _ws()
    ctx = ContextManager("SYS-GOAL")
    system_before = ctx.system_message
    store = GoalStore(wd)
    g = set_goal(store, "投影生命周期", max_rounds=2)

    reconcile(ctx, g, cfg=store.goal_cfg)
    entries = ctx.list_persistent()
    assert len(entries) == 1 and entries[0]["level"] == "user", entries
    first_id = entries[0]["id"]
    assert "状态=active" in entries[0]["text"], entries
    assert ctx.system_message == system_before, "投影不得修改 system"

    g = pause(store, reason=PAUSE_MANUAL, note="测试暂停")
    reconcile(ctx, g, cfg=store.goal_cfg)
    entries = ctx.list_persistent()
    assert len(entries) == 1 and entries[0]["id"] == first_id, entries
    assert "状态=paused" in entries[0]["text"]
    assert "不得继续推进" in entries[0]["text"]

    g = __import__("deeparche.product.orch.goal", fromlist=["update_text"]) \
        .update_text(store, "投影正文已更新", by="user")
    reconcile(ctx, g, cfg=store.goal_cfg)
    assert "投影正文已更新" in ctx.list_persistent()[0]["text"]

    g = resume(store)
    reconcile(ctx, g, cfg=store.goal_cfg)
    assert "状态=active" in ctx.list_persistent()[0]["text"]

    # 回合结束自动记账：第 2 轮触发 rounds 闸门 ⇒ 终止块（不进入下一回合）。
    complete_turn(ctx, store)
    assert store.load().rounds_used == 1
    g = complete_turn(ctx, store)
    assert g.state == PAUSED and g.pause_reason == PAUSE_ROUNDS, g
    assert "状态=paused" in ctx.list_persistent()[0]["text"]
    assert "不得继续推进" in ctx.list_persistent()[0]["text"]
    # paused 回合不记账
    complete_turn(ctx, store)
    assert store.load().rounds_used == 2
    # 重复 marker 收拢为一段（active 仍投影）
    ctx.inject_persistent(ctx.list_persistent()[0]["text"], level="user")
    reconcile(ctx, store.load(), cfg=store.goal_cfg)
    assert len(ctx.list_persistent()) == 1

    # 显式加预算后恢复 → complete → **done 不投影**（旧 active/paused 全移除）
    resume(store, by="user", add_rounds=2)
    finish(store, by="user", note="投影结项")
    # 走 after_turn 同一入口（done 必须 remove，而不是渲染终止块）
    complete_turn(ctx, store, count=False)
    assert ctx.list_persistent() == [], ctx.list_persistent()
    assert ctx.system_message == system_before, "done 移除也不得改 system"
    assert "状态=done" in describe(store.load(), cfg=store.goal_cfg)

    # done 后新 set 重新建立 active 块
    g = set_goal(store, "结项后的新目标")
    reconcile(ctx, g, cfg=store.goal_cfg)
    assert "状态=active" in ctx.list_persistent()[0]["text"]
    reconcile(ctx, None)
    assert ctx.list_persistent() == []
    print("✅ 投影生命周期（done 移除 + active/paused 单块 + 回合闸门）")


def test_goal_restore_reconciles_stale_block_and_interrupt():
    """恢复时替换 stale 块；自动续跑间隔期 Ctrl+C 走通用 on_interrupt。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch import continuation as C
    from deeparche.product.orch import paths as P
    from deeparche.product.orch.goal_projection import reconcile, reconcile_session
    from deeparche.product.tools._state import session_tool_state

    wd, sid = _ws(), "ses_projection"
    store = GoalStore(
        wd, state=session_tool_state(P.sessions_dir(wd), sid, tool="goal"))
    g = set_goal(store, "恢复投影")
    ctx = ContextManager("SYS-GOAL")
    reconcile(ctx, g, cfg=store.goal_cfg)
    old_id = ctx.list_persistent()[0]["id"]
    pause(store, reason=PAUSE_MANUAL, note="已暂停")
    # 模拟 checkpoint 里带旧 active 块：重投影必须换为 paused，且保 id/顺序。
    reconcile_session(work_dir=wd, session_id=sid, context=ctx)
    entries = ctx.list_persistent()
    assert len(entries) == 1 and entries[0]["id"] == old_id, entries
    assert "状态=paused" in entries[0]["text"]

    # 自动续跑间隔期 Ctrl+C：通用入口调用来源回调，goal 变 paused + 终止块。
    import deeparche.product.tools.packs.goal.goal_continuation as _g
    cfg = {"goal": {"auto_continue": True, "continue_interval_s": 1}}
    store2 = GoalStore(
        wd, tools_config=cfg,
        state=session_tool_state(P.sessions_dir(wd), sid, tool="goal"))
    G = __import__("deeparche.product.orch.goal", fromlist=["resume"])
    G.resume(store2, by="user", add_rounds=1, add_cost=1.0)
    provider = _g.GoalContinuationProvider(cfg)
    C.register_provider("goal", provider)
    import time as _time

    orig_sleep = _time.sleep

    def _interrupt(_seconds):
        raise KeyboardInterrupt

    _time.sleep = _interrupt
    try:
        out = C.next_turn_input(
            work_dir=wd, context=ctx, session_id=sid, cost_total=1.0,
            interval_wait=True, inject_messages={"goal_pause": "PAUSED {id}"})
    finally:
        _time.sleep = orig_sleep
        C.unregister_provider("goal")
    assert out is None, out
    current = store2.load()
    assert current.state == PAUSED and current.pause_reason == PAUSE_MANUAL, current
    # done 是终态：恢复时同样移除旧块（不是投影 done 文本）
    finish(store2, by="user", note="恢复后 done")
    reconcile_session(work_dir=wd, session_id=sid, context=ctx)
    assert ctx.list_persistent() == [], ctx.list_persistent()
    assert "状态=done" in describe(store2.load(), cfg=store2.goal_cfg)
    print("✅ 恢复 stale 块 reconcile + 间隔期 Ctrl+C 暂停 + done 移除")


def test_apply_goal_guard_on_restore():
    """恢复会话时的**目标重启保护**（会话级 goal——2026-10-13 校准）。

    背景（为什么必须有）：R4 把 goal 改成会话级后，`main.py` 启动期那次
    `mark_runtime` 读的是**内存 store** ⇒ **恒空转** ⇒ 恢复一个带 `active` 目标的
    会话后，回合边界会**立即自动续跑**（`[tools.goal].auto_continue` 默认 true）烧预算。
    现落在**恢复路径**（`restore.apply_goal_guard`——CLI /sessions resume、--task、服务面同源）。
    """
    from pathlib import Path
    from types import SimpleNamespace

    from deeparche.product.orch import paths as P
    from deeparche.product.orch.restore import apply_goal_guard
    from deeparche.product.tools._state import session_tool_state

    wd, sid = _ws(), "ses_guard1"
    sessions_dir = P.sessions_dir(wd)
    store = GoalStore(wd, state=session_tool_state(sessions_dir, sid, tool="goal"))
    set_goal(store, "上个进程没做完的目标")
    G = __import__("deeparche.product.orch.goal", fromlist=["mark_runtime"])
    assert store.load().run_mark, "生产路径必须盖章 run_mark（F2 判据的前提）"
    assert store.load().state == ACTIVE, "前置：目标应为 active"

    plan = SimpleNamespace(session_id=sid)
    # 换成"另一个进程"的标记 ⇒ 恢复时必须触发重启保护（真实路径，无伪造前置）
    with _as_other_process(G):
        hint = apply_goal_guard(plan, work_dir=wd)
    assert hint and "暂停" in hint, f"应有可见提示：{hint!r}"
    goal = store.load()
    assert goal.state == PAUSED and goal.pause_reason == PAUSE_RESTART, goal.state
    # 幂等：同一进程再恢复一次 ⇒ 标记已是本次 ⇒ 不再暂停、无提示
    assert apply_goal_guard(plan, work_dir=wd) == ""
    # 无会话 id（异常/裁剪面）⇒ 安全跳过（不猜会话）
    assert apply_goal_guard(SimpleNamespace(session_id=""), work_dir=wd) == ""
    print("✅ 恢复会话的目标重启保护（active ⇒ 自动暂停 + 可见提示；幂等；无 sid 跳过）")


def test_b3_zero_budget_displays_unlimited():
    """B3：0 预算显示“不限”，不显示 0/0。"""
    from deeparche.product.orch.goal import render_inject

    store = GoalStore(_ws(), tools_config={"goal": {}})
    g = set_goal(store, "不限预算目标", max_rounds=0, max_cost=0.0,
                 max_no_progress=0)
    text = describe(g, cfg=store.goal_cfg)
    assert "轮次 不限" in text and "成本 不限" in text, text
    assert "连续无进展 不限" in text, text
    assert "0/0" not in text, text
    seg = render_inject(g)
    assert "0/0" not in seg, seg
    assert "0/不限" in seg, seg
    print("✅ B3：0 预算显示“不限”（describe + 投影）")


def test_b8_done_clears_lock_and_status_minimal():
    """B8/B9：done 清 lock 元数据；status 只显示 done。"""
    store = GoalStore(_ws())
    g = set_goal(store, "锁定后结项")
    lock(store, by="user")
    done = finish(store, by="user")
    assert done.state == DONE, done
    assert done.locked is False and done.locked_at is None \
        and done.locked_by == "", done
    d = describe(done, cfg=store.goal_cfg)
    assert "状态=done" in d, d
    assert "锁定：" not in d and "预算：" not in d and "续跑策略" not in d, d
    wake_n = len(done.wake_log)
    again = finish(store, by="user")
    assert again.state == DONE and len(again.wake_log) == wake_n, again.wake_log
    print("✅ B8/B9：done 清 lock 元数据；status 仅 done；complete 幂等")


def test_b4_save_empty_persistent_overwrites_checkpoint():
    """B4：删除最后一条 persistent 后 /save 写空 checkpoint（resume 不复活）。"""
    from types import SimpleNamespace
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.actions.base import save_session

    ctxm = ContextManager("SYS")
    eid = ctxm.inject_persistent("临时注记", level="user")
    ctxm.remove_persistent_id(eid)
    old = {"id": eid, "level": "user", "text": "临时注记"}
    captured: dict = {}

    class _Store:
        def save_index(self, sid, **kw):
            captured.update(kw)

    ctx = SimpleNamespace(
        context=ctxm, current_session_id="s1", messages_log=[],
        cost_tracker=None, session_mgr=_Store(),
        session=SimpleNamespace(
            checkpoint={"persistent": [old]}, system_message="SYS",
            system_spec=None))
    ctxm.attach_event_journal(object(), sync=False)
    save_session(ctx, system_spec={})
    assert captured["checkpoint"]["persistent"] == [], captured
    restored = ContextManager.from_branch(
        "SYS", [], next_seq=1,
        persistent=captured["checkpoint"]["persistent"])
    assert restored.list_persistent() == [], restored.list_persistent()
    print("✅ B4：空 persistent 覆盖 checkpoint；恢复不复活")


def test_b5_b10_persistent_owner_and_force_remove():
    """B5 文案；B10 goal owner / 默认拒绝 / --force 警告。"""
    from types import SimpleNamespace
    from deeparche.builtin.persistent_tool import register_persistent_tools
    from deeparche.core.context import ContextManager
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.goal_projection import reconcile

    wd = _ws()
    store = GoalStore(wd, tools_config={"goal": {}})
    g = set_goal(store, "托管目标")
    ctxm = ContextManager("SYS")
    reg = ToolRegistry()
    register_persistent_tools(reg, lambda: ctxm)
    handler = reg.find_command("/persistent").handler
    lines: list = []
    ctx = SimpleNamespace(context=ctxm,
                          emit=lambda text, level="info": lines.append(str(text)))

    # 旧/普通 persistent 无 managed_by ⇒ unmanaged，可删。
    plain = ctxm.inject_persistent("普通注记", level="user")
    r = handler(ctx, f"remove {plain}")
    assert r.ok and ctxm.list_persistent() == [], (r, ctxm.list_persistent())

    reconcile(ctxm, g, cfg=store.goal_cfg)
    entry = ctxm.list_persistent()[0]
    assert entry.get("managed_by") == f"goal:{g.id}", entry
    restored = ContextManager.from_branch(
        "SYS", [], next_seq=1, persistent=ctxm.list_persistent())
    assert restored.list_persistent()[0].get("managed_by") == f"goal:{g.id}"
    lines.clear()
    r = handler(ctx, f"remove {entry['id']}")
    assert not r.ok and ctxm.list_persistent(), (r, ctxm.list_persistent())
    text = "\n".join(lines)
    assert "--force" in text and "managed_by" in text, text

    lines.clear()
    r = handler(ctx, f"remove {entry['id']} --force")
    assert r.ok and ctxm.list_persistent() == [], (r, ctxm.list_persistent())
    assert any("强制删除" in ln and "重新投影" in ln for ln in lines), lines

    # 重新投影后，模型工具仍拒绝删除（用户主权）。
    reconcile(ctxm, g, cfg=store.goal_cfg)
    eid = ctxm.list_persistent()[0]["id"]
    out = reg.get("persistent_remove").fn(eid)
    assert "管理" in out and "不可删除" in out and ctxm.list_persistent(), out

    # B5：文案改为 checkpoint + /save + /sessions resume，不再说“下一条/重启为空”。
    lines.clear()
    r = handler(ctx, "add 新注记")
    assert r.ok, r
    text = "\n".join(lines)
    assert "每条新 user" in text and "checkpoint" in text, text
    assert "/save" in text and "/sessions resume" in text, text
    assert "下一条" not in text and "重启/新会话为空" not in text, text
    print("✅ B5/B10：goal owner + 默认拒绝 + --force 警告 + checkpoint 文案")


def test_b7_user_activity_pauses_auto_continue():
    """B7：auto_continue 下用户新输入/命令 ⇒ paused；不自动 resume。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.goal_projection import reconcile
    from deeparche.product.orch import paths as P
    from deeparche.product.tools._state import session_tool_state
    import deeparche.product.tools.packs.goal.goal_continuation as _g

    wd, sid = _ws(), "ses_b7"
    cfg = {"goal": {"auto_continue": True}}
    store = GoalStore(wd, tools_config=cfg,
                      state=session_tool_state(P.sessions_dir(wd), sid,
                                               tool="goal"))
    set_goal(store, "自动续跑目标")
    ctx = ContextManager("SYS")
    reconcile(ctx, store.load(), cfg=store.goal_cfg)
    provider = _g.GoalContinuationProvider(cfg)
    msg = provider.on_user_activity(
        work_dir=wd, context=ctx, session_id=sid, reason="用户命令")
    assert "已暂停" in msg and "不会自动恢复" in msg, msg
    current = store.load()
    assert current.state == PAUSED and current.pause_reason == PAUSE_MANUAL, current
    assert "状态=paused" in ctx.list_persistent()[0]["text"]
    assert provider.next_continuation(
        work_dir=wd, context=ctx, session_id=sid) is None, "paused 后不得自动续跑"

    # auto_continue=false：用户输入不改变 active。
    wd2, sid2 = _ws(), "ses_b7_manual"
    store2 = GoalStore(wd2, tools_config={"goal": {"auto_continue": False}},
                       state=session_tool_state(P.sessions_dir(wd2), sid2,
                                                tool="goal"))
    set_goal(store2, "手动目标")
    ctx2 = ContextManager("SYS")
    reconcile(ctx2, store2.load(), cfg=store2.goal_cfg)
    provider2 = _g.GoalContinuationProvider({"goal": {"auto_continue": False}})
    assert provider2.on_user_activity(
        work_dir=wd2, context=ctx2, session_id=sid2) == ""
    assert store2.load().state == ACTIVE
    print("✅ B7：auto 新输入暂停；手动模式不误暂停；无自动 resume")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_negative_budgets_rejected_and_cost_baseline,
        test_stalled_turn_outcome_tristate_and_streak,
        test_g09_pack_off_and_after_turn_gate,
        test_inject_render_restart_guard_and_request_finish,
        test_inject_messages_override_and_byte_identity,
        test_goal_projection_lifecycle_and_turn_gate,
        test_goal_restore_reconciles_stale_block_and_interrupt,
        test_apply_goal_guard_on_restore,
        test_goal_config_defaults_and_model_tighten_only,
        test_lock_guard_matrix,
        test_update_text_rules_and_legacy_file,
        test_describe_shows_lock_state,
        test_persist_location_and_empty_text_refused,
        test_only_one_active_goal,
        test_hard_gates_trip_automatically,
        test_progressed_tristate_semantics,
        test_resume_does_not_bypass_budget,
        test_gate_judgement_single_source_and_wake_log_bounded,
        test_tiered_cost_gates_goal_budget,
        test_tiered_cost_stops_continuation,
        test_b3_zero_budget_displays_unlimited,
        test_b8_done_clears_lock_and_status_minimal,
        test_b4_save_empty_persistent_overwrites_checkpoint,
        test_b5_b10_persistent_owner_and_force_remove,
        test_b7_user_activity_pauses_auto_continue,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"goal_state 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"goal_state 测试全部通过 ✅（{len(tests)} 项）")
