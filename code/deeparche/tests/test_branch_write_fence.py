#!/usr/bin/env python3
"""会话分支写栅栏（PLAN-000455 T3 / OUT-000747；含合并的 T4 集成测试）。

覆盖：

- fork / revert_plan→commit / undo_revert 统一使用 session mutation fence；
- revert plan 的 reservation 从 plan 持有到 commit/abort（含 API 分离窗口）；
- 旧 title token 在 plan（generation 推进）后立即失效；fence 后后台事件
  不进入分支/回退前缀；
- 真实内容 append 仍 BranchPlanStale；旧/外部/已 abort 的 plan 不可 commit
  （BranchPlanFenceLost，BranchPlanStale 子类）；
- 确定性 title gate：title 在 plan→commit 窗口完成/调度均被丢弃
  （threading.Event/Barrier 同步，无 sleep、无“join 掩盖竞争”）；
- 取消（abort 幂等）、会话切换 abort 收口、undo 空栈 no-op 不取 fence；
- 结构性 Context 替换（跨窗口 revert 的 from_branch）generation 延续；
- 0 兼容：缺 fence_id/expected_generation 的 plan fail-visible。

运行：python tests/test_branch_write_fence.py
"""

from __future__ import annotations

import dataclasses
import sys
import tempfile
import threading
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    SessionMutationBusy,
    SessionWriteFenced,
)
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.product.orch.auto_title import maybe_schedule_title  # noqa: E402
from deeparche.product.orch.session_branch import (  # noqa: E402
    BranchPlanFenceLost,
    BranchPlanStale,
    SessionBranchService,
)


def _ctx(work: str, *, with_snapshot: bool = True):
    from deeparche.tests.test_commands_side_effects import make_ctx
    return make_ctx(work, confirm_result=True, with_snapshot=with_snapshot)


def _emit(ctx) -> list[str]:
    out: list[str] = []
    ctx.emit = lambda text, level="info": out.append(text)
    return out


def _seed(ctx, pairs: int = 2) -> None:
    c = ctx.context
    for i in range(pairs):
        c.add_user(f"u{i}")
        c.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text=f"a{i}")]))
    c.flush_event_journal()


def _raw(store, sid: str) -> list[dict]:
    journal = store.open_journal(sid, read_only=True)
    try:
        return [dict(ev) if isinstance(ev, dict) else ev.to_dict()
                for ev in journal.iter_events()]
    finally:
        journal.close()


def _expect(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"期望 {exc_type.__name__}，实际未抛出")


def _title_events(events: list[dict], kind: str) -> list[dict]:
    return [ev for ev in events if str(ev.get("kind") or "") == kind]


class _NoopModelCalls:
    """title 调度夹具：记录 invoke 次数（被 fence 时不得调用）。"""

    def __init__(self) -> None:
        self.calls = 0

    def is_enabled(self, name: str) -> bool:
        return True

    def invoke(self, name: str, **_fields):
        self.calls += 1
        return {"title": "不应发生"}


def test_fork_plan_fence_invalidates_title_token_and_skips_after_plan():
    """fork plan 推进 generation ⇒ 旧 title token 失效；结果事件原子拒绝。"""
    work = tempfile.mkdtemp(prefix="bwf_fork_token_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        old_context = ctx.context
        sid = ctx.current_session_id
        # title 线程在 fork 前取得 token 并已落请求事实（计划边界内）。
        token = old_context.acquire_background_token("model_calls.title")
        req = old_context.append_request_intent(
            [{"role": "user", "content": "title probe"}], None, model="m",
            background_token=token)
        assert old_context.events[-1].payload["background_sidecall"] is True

        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_head(sid)
        assert plan.fence_id
        assert plan.expected_generation == 1
        assert old_context.session_generation == 1
        assert old_context.active_session_fence is plan.fence
        assert old_context.validate_background_token(token) is False

        before = old_context.event_version
        exc = _expect(SessionWriteFenced, lambda: old_context.append_model_result(
            request_id=str(req.get("call_id") or ""), name="title",
            background_token=token))
        assert exc.reason == "stale_generation"
        assert old_context.event_version == before, "被拒绝的 append 不得写事件"
        assert _title_events([ev.to_dict() for ev in old_context.events],
                             "sys_model_result") == []

        svc.commit_fork(plan)
        assert old_context.active_session_fence is None, "commit 必须释放 fence"
        new_sid = ctx.current_session_id
        assert new_sid and new_sid != sid
        new_events = _raw(ctx.session_mgr, new_sid)
        assert _title_events(new_events, "sys_request"), (
            "plan 前的 title 请求属于快照前缀")
        assert _title_events(new_events, "sys_model_result") == [], (
            "plan 后的后台结果不得进入分支前缀")
        # 无 fence 后事件：源会话头停留在计划边界。
        assert max(int(ev.seq) for ev in old_context.events) == (
            plan.expected_max_seq)
        # fork 子会话 generation 从 0 开始（新 Context；旧 token 因 context_id 失效）。
        assert ctx.context is not old_context
        assert ctx.context.session_generation == 0
        fresh = ctx.context.acquire_background_token("model_calls.title")
        assert ctx.context.validate_background_token(fresh) is True
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ fork plan：旧 token 失效 / 结果原子拒绝 / 前缀不含 fence 后事件")


def test_title_thread_fenced_between_fork_plan_and_commit_no_stale():
    """确定性复现 harness flake：title 结果在 plan→commit 窗口写入被 fence。

    线程顺序由 Event 明确编排（request 落盘 → plan → 放行 result →
    commit），不依赖 sleep；thread.join 只用于确认线程已退出。
    """
    work = tempfile.mkdtemp(prefix="bwf_fork_thread_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        old_context = ctx.context
        sid = ctx.current_session_id
        ready = threading.Event()
        go = threading.Event()
        done = threading.Event()
        result: dict = {}

        def worker() -> None:
            try:
                token = old_context.acquire_background_token(
                    "model_calls.title")
                req = old_context.append_request_intent(
                    [{"role": "user", "content": "title thread"}], None,
                    model="m", background_token=token)
                result["request_id"] = str(req.get("call_id") or "")
                ready.set()
                assert go.wait(timeout=5)
                try:
                    old_context.append_model_result(
                        request_id=result["request_id"], name="title",
                        background_token=token)
                    result["appended"] = True
                except SessionWriteFenced as exc:
                    result["fenced"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=worker, name="bg-fork-title")
        thread.start()
        try:
            assert ready.wait(timeout=5), "title 请求未在 fork 前落盘"
            svc = SessionBranchService(ctx)
            plan = svc.plan_fork_head(sid)
            go.set()
            assert done.wait(timeout=5), "title 结果写入未完成"
            thread.join(timeout=5)
            assert not thread.is_alive()
        finally:
            go.set()
            thread.join(timeout=5)

        assert "appended" not in result, "旧 token 不得在 plan 后写入"
        fenced = result.get("fenced")
        assert isinstance(fenced, SessionWriteFenced), fenced
        assert fenced.reason == "stale_generation"
        # title 事件被拒 ⇒ fence 窗口内无任何 append，fork 不 stale。
        forked = svc.commit_fork(plan)
        assert forked.new_session_id
        new_events = _raw(ctx.session_mgr, forked.new_session_id)
        assert _title_events(new_events, "sys_request"), "plan 前事实在前缀"
        assert _title_events(new_events, "sys_model_result") == []
        assert max(int(ev.seq) for ev in old_context.events) == (
            plan.expected_max_seq)
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 确定性 title gate：plan→commit 窗口写入被 fence，fork 不 stale")


def test_fork_plan_reservation_busy_abort_and_fence_lost():
    """短 fence 互斥；abort 幂等释放且不回退 generation；旧 plan fail-visible。"""
    work = tempfile.mkdtemp(prefix="bwf_fork_abort_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        sid = ctx.current_session_id
        svc = SessionBranchService(ctx)

        plan1 = svc.plan_fork_head(sid)
        _expect(SessionMutationBusy, lambda: svc.plan_fork_head(sid))
        _expect(SessionMutationBusy,
                lambda: ctx.context.acquire_background_token("late"))
        # 主内容写入在 fence 下语义不变（栅栏只约束结构操作/后台 token）。
        ctx.context.add_user("during-fence")
        ctx.context.flush_event_journal()
        assert ctx.context.active_session_fence is plan1.fence

        svc.abort_branch_plan(plan1)
        svc.abort_branch_plan(plan1)  # 幂等
        assert ctx.context.active_session_fence is None
        generation = ctx.context.session_generation
        assert generation == plan1.expected_generation == 1

        plan2 = svc.plan_fork_head(sid)
        assert plan2.expected_generation == generation + 1
        _expect(BranchPlanFenceLost, lambda: svc.commit_fork(plan1))

        legacy = dataclasses.replace(
            plan2, fence=None, fence_id=None, expected_generation=0)
        exc = _expect(BranchPlanFenceLost, lambda: svc.commit_fork(legacy))
        assert isinstance(exc, BranchPlanStale)
        assert exc.code == "plan_fence_lost"
        svc.abort_branch_plan(plan2)

        # 真实内容变化仍 stale（fence 不隐藏主内容变化）。
        plan3 = svc.plan_fork_head(sid)
        ctx.context.add_user("stale-content")
        ctx.context.flush_event_journal()
        stale = _expect(BranchPlanStale, lambda: svc.commit_fork(plan3))
        assert not isinstance(stale, BranchPlanFenceLost)
        assert ctx.context.active_session_fence is None
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ fork reservation：Busy / abort 幂等 / 旧 plan FenceLost / 内容仍 stale")


def test_revert_plan_reservation_blocks_title_until_abort():
    """revert plan reservation 跨调用持有：title 调度 D2 丢弃，abort 后恢复。"""
    work = tempfile.mkdtemp(prefix="bwf_revert_res_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        sid = ctx.current_session_id
        svc = SessionBranchService(ctx)

        plan = svc.plan_revert_turn(sid, 1, "context")
        assert plan.fence_id and plan.expected_generation == 1
        assert ctx.context.active_session_fence is plan.fence
        _expect(SessionMutationBusy,
                lambda: ctx.context.acquire_background_token("model_calls.title"))
        _expect(SessionMutationBusy,
                lambda: svc.plan_revert_turn(sid, 1, "context"))

        fake = _NoopModelCalls()
        messages = [{"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "ok"}]
        assert maybe_schedule_title(
            session=ctx.session, session_mgr=ctx.session_mgr,
            session_id=sid, messages_log=messages, model_calls=fake,
            context=ctx.context) is False
        assert fake.calls == 0, "active fence 期间不得启动 title sidecall"
        assert ctx.session.checkpoint.get("title_attempted") is True

        svc.abort_branch_plan(plan)
        token = ctx.context.acquire_background_token("model_calls.title")
        assert token.generation == 1, "abort 不回退 generation"
        # D2：title 不重试（title_attempted 保持 true）。
        assert maybe_schedule_title(
            session=ctx.session, session_mgr=ctx.session_mgr,
            session_id=sid, messages_log=messages, model_calls=fake,
            context=ctx.context) is False
        assert fake.calls == 0
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ revert reservation：title Busy/D2 丢弃；abort 释放且 generation 不回退")


def test_revert_commit_releases_fence_and_content_still_stale():
    """revert commit 成功释放 reservation；plan 后真实内容 append 仍 stale。"""
    work = tempfile.mkdtemp(prefix="bwf_revert_commit_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        old_context = ctx.context

        plan = svc.plan_revert_turn(sid, 1, "context")
        result = svc.commit_revert(plan)
        assert result.no_op is False
        assert old_context.active_session_fence is None
        assert old_context.session_generation == plan.expected_generation
        token = old_context.acquire_background_token("model_calls.title")
        assert token.generation == plan.expected_generation

        plan2 = svc.plan_revert_turn(sid, 1, "context")
        ctx.context.add_user("after-plan")
        ctx.context.flush_event_journal()
        stale = _expect(BranchPlanStale, lambda: svc.commit_revert(plan2))
        assert not isinstance(stale, BranchPlanFenceLost)
        assert ctx.context.active_session_fence is None, "stale 也必须释放 fence"
        assert len(ctx.session.checkpoint.get("revert_stack") or []) == 1
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ revert commit：释放 reservation；内容 append 仍 BranchPlanStale")


def test_revert_branch_context_inherits_generation():
    """跨窗口 revert 走 from_branch：新 Context 继承旧 generation（不回落 0）。"""
    work = tempfile.mkdtemp(prefix="bwf_revert_branch_gen_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        c = ctx.context
        c.add_user("u0")
        c.add_assistant(Turn(role="assistant",
                             parts=[Part(type="text", text="a0")]))
        u1 = c.add_user("u1")
        c.add_assistant(Turn(role="assistant",
                             parts=[Part(type="text", text="a1")]))
        c.flush_event_journal()
        c.apply_compaction({
            "summary": "SUM0", "source": "model", "index": 1,
            "tail_start_id": u1.event_id,
            "pinned_ids": [], "prefix_ids": [],
        })
        c.add_user("u2")
        c.add_assistant(Turn(role="assistant",
                             parts=[Part(type="text", text="a2")]))
        c.flush_event_journal()
        sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        old_context = ctx.context

        old_token = old_context.acquire_background_token("model_calls.title")
        plan = svc.plan_revert_event(sid, u1.event_id, "context")
        assert plan.cut.boundary_seq < int(old_context.window_boundary_seq), (
            "夹具必须跨窗口（branch 模式）")
        assert old_context.validate_background_token(old_token) is False
        result = svc.commit_revert(plan)
        assert result.no_op is False
        assert ctx.context is not old_context, "跨窗口 revert 必须替换 Context"
        assert old_context.active_session_fence is None
        assert ctx.context.session_generation == plan.expected_generation
        assert ctx.context.session_generation > 0
        assert ctx.context.validate_background_token(old_token) is False
        fresh = ctx.context.acquire_background_token("model_calls.title")
        assert fresh.generation == plan.expected_generation

        undone = svc.undo_revert(sid, 1)
        assert undone.performed is True and undone.undo_depth == 0
        assert ctx.context.session_generation == plan.expected_generation + 1
        assert ctx.context.active_session_fence is None
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 跨窗口 revert/undo：from_branch generation 延续；fence 全程释放")


def test_undo_empty_stack_no_fence_and_generation():
    """undo 空栈 no-op 不取 fence（generation 不推进）；有栈 undo 全程持有。"""
    work = tempfile.mkdtemp(prefix="bwf_undo_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        sid = ctx.current_session_id
        svc = SessionBranchService(ctx)

        generation = ctx.context.session_generation
        empty = svc.undo_revert(sid, 1)
        assert empty.performed is False
        assert ctx.context.session_generation == generation
        assert ctx.context.active_session_fence is None

        plan = svc.plan_revert_turn(sid, 1, "context")
        svc.commit_revert(plan)
        before_undo = ctx.context.session_generation
        undone = svc.undo_revert(sid, 1)
        assert undone.performed is True and undone.undo_depth == 0
        assert ctx.context.session_generation == before_undo + 1
        assert ctx.context.active_session_fence is None
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ undo：空栈不取 fence；有栈全程持有并释放")


def test_cli_revert_cancel_aborts_reservation():
    """命令面取消（confirm=False）必须 abort；下一次回退不再被旧 reservation 挡。"""
    work = tempfile.mkdtemp(prefix="bwf_cli_cancel_")
    try:
        from deeparche.product.orch.actions.revert import cmd_sessions_revert
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        generation = ctx.context.session_generation
        ctx.confirm = lambda *a, **k: False
        cancelled = cmd_sessions_revert(ctx, "context turn 1")
        assert cancelled.ok is True
        assert ctx.context.session_generation == generation + 1
        assert ctx.context.active_session_fence is None, "取消必须释放 fence"
        assert ctx.session.checkpoint.get("revert_stack") == []
        ctx.confirm = lambda *a, **k: True
        executed = cmd_sessions_revert(ctx, "context turn 1")
        assert executed.ok is True
        assert len(ctx.session.checkpoint.get("revert_stack") or []) == 1
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ CLI 取消：abort 释放 reservation；下一次回退立即生效")


def test_runtime_plan_replacement_fork_abort_and_session_switch():
    """API 面：新 revert_plan 替代旧计划；fork 会话切换 abort 未提交计划。"""
    import os

    from deeparche.tests._config_fixture import write_config
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.core.types import Usage
    import deeparche.orch.providers as providers_mod

    toml = """\
[approval]
tool_confirmation = false

[snapshot]
enabled = false

[model_calls.title]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${BWF_KEY}"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"
"""

    class _TextAdapter:
        model = "fake-model"
        base_url = "https://fake.local/v1"
        api_key = "k"
        thinking = None
        timeout = 120.0
        max_retries = 1
        append_suffix = True
        headers: dict = {}
        prompt_cache = None
        _client = None

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            yield {"type": "text", "delta": "回答"}
            yield {"type": "done",
                   "usage": Usage(input_tokens=1, output_tokens=1)}

    work = Path(tempfile.mkdtemp(prefix="bwf_runtime_"))
    write_config(work, "deeparche.toml", toml, encoding="utf-8")
    orig = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _TextAdapter()
    os.environ["BWF_KEY"] = "k"
    try:
        from deeparche.product.api import ProductRuntime
        from deeparche.product.api.display import StaleGeneration

        with scoped_user_config(prefix="bwf_home_"):
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                att = rt.attach("controller")
                rt.run("q1")
                rt.run("q2")
                users = [ev for ev in rt.context.events
                         if ev.kind == "turn"
                         and (ev.payload.get("turn") or {}).get("role")
                         == "user"]
                assert len(users) >= 2
                source_sid = rt.session_id

                plan1 = rt.revert_plan(att.attachment_id,
                                       event_id=users[0].event_id,
                                       scope="context")
                plan2 = rt.revert_plan(att.attachment_id,
                                       event_id=users[0].event_id,
                                       scope="context")
                # 新计划替代旧计划：旧 plan 已被 abort/消费。
                _expect(ValueError, lambda: rt.revert_commit(
                    att.attachment_id, plan1.plan_id))
                result = rt.revert_commit(att.attachment_id, plan2.plan_id)
                assert result.messages_discarded >= 0

                rt.run("q3")
                rt.run("q4")
                plan3 = rt.revert_plan(att.attachment_id, turn=1,
                                       scope="context")
                forked = rt.fork_session(att.attachment_id)
                assert forked.new_session_id
                # fork 已 abort 未提交计划；旧 plan/attachment 均不可再提交。
                _expect(ValueError, lambda: rt.revert_commit(
                    forked.new_attachment_id, plan3.plan_id))
                _expect(StaleGeneration, lambda: rt.revert_commit(
                    att.attachment_id, plan3.plan_id))

                # resume 会话切换：目标会话的未提交 plan 一并 abort。
                rt.run("q5")
                plan4 = rt.revert_plan(forked.new_attachment_id, turn=1,
                                       scope="context")
                rt.resume(source_sid)
                att2 = rt.attach("controller")
                _expect(ValueError, lambda: rt.revert_commit(
                    att2.attachment_id, plan4.plan_id))

                # close 收口：未提交 plan 被 abort（释放 fence）且本地表清空。
                rt.revert_plan(att2.attachment_id, turn=1, scope="context")
                rt.close()
                assert not rt._branch_plans
                assert rt.context.active_session_fence is None
            finally:
                rt.close()
    finally:
        providers_mod.build_adapter = orig
        os.environ.pop("BWF_KEY", None)
        import shutil
        shutil.rmtree(work, ignore_errors=True)
    print("✅ API：plan 替代 abort / fork 收口 / 会话切换后旧 plan 不可提交")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_fork_plan_fence_invalidates_title_token_and_skips_after_plan,
        test_title_thread_fenced_between_fork_plan_and_commit_no_stale,
        test_fork_plan_reservation_busy_abort_and_fence_lost,
        test_revert_plan_reservation_blocks_title_until_abort,
        test_revert_commit_releases_fence_and_content_still_stale,
        test_revert_branch_context_inherits_generation,
        test_undo_empty_stack_no_fence_and_generation,
        test_cli_revert_cancel_aborts_reservation,
        test_runtime_plan_replacement_fork_abort_and_session_switch,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"分支写栅栏测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败 ❌")
        sys.exit(1)
    print(f"分支写栅栏测试全部通过 ✅（{len(tests)} 项）")
