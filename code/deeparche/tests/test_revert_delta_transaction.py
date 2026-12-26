"""PLAN-000500 / OUT-000843：turn delta + transaction-lite 守卫（T1-T6）。

覆盖（与 OUT 的验收矩阵一一对应）：
- T1 跨层 start/end：SessionRuntime 主会话 / run_agent_once；子代理接线
  source-guard（行为主路径由 SessionRuntime/engine 用例覆盖）；
- T2 fork 完整能力：turns/points/revert_stack 复制、fork 后 revert/undo、
  in-flight journal 不继承；
- T3 journal：变更前持久化、prepared 补偿、committed 不误恢复、未决阻止
  下一次 revert、save 失败不产生 F5b（branch 已落盘但栈无记录）；
- T4 gap/空 hash/旧 schema：无 fallback、旧 stack fail-visible；
- T5 完整树只记录不默认 checkout、默认 delta；
- T6 用户/并发/极端：事件外部修改不触碰、中文/空格路径、无 start 中断、
  快照禁用/无 git。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # noqa: E402

setup_stdout()


def _write(work: str, rel: str, content: str) -> None:
    path = os.path.join(work, rel)
    os.makedirs(os.path.dirname(path) or work, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def _read(work: str, rel: str) -> str:
    with open(os.path.join(work, rel), encoding="utf-8") as fh:
        return fh.read()


def _seed_tool_turn(ctx, path: str, content: str) -> int:
    """给 ctx 加一轮（user + tool_call + tool_result），返回最后事件 seq。"""
    from deeparche.core.types import Part, Turn
    from deeparche.orch.transcript import DisplayProjector, turn_dicts

    ctx.context.add_user("任务")
    ctx.context.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="write",
        tool_arguments={"path": path, "content": content})]))
    ctx.context.add_tool_result("c1", "write", "ok")
    ctx.context.flush_event_journal()
    ctx.messages_log[:] = turn_dicts(
        DisplayProjector.project(ctx.context.events))
    return int(ctx.context.events[-1].seq)


def _record_turn(work: str, ctx, path: str, content: str):
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot)

    seq = _seed_tool_turn(ctx, path, content)
    begin_turn_snapshot(ctx.session.checkpoint, ctx.components, seq)
    _write(work, path, content)
    record_turn_snapshot(ctx.session.checkpoint, ctx.components, seq)
    return seq


def _turn_entry(checkpoint: dict) -> dict:
    turns = checkpoint.get("turns") or []
    assert turns, "应有轮次快照"
    return turns[-1]


# ============================================================
# T1 跨层 start/end
# ============================================================

def test_runtime_turn_start_end_and_delta_files():
    """SessionRuntime：turn 开始 capture start、结束 capture end；files 来自 diff。"""
    from deeparche.tests.test_runtime import MemoryStore, make_components
    from deeparche.product.orch.checkpoint import SnapshotRepo
    from deeparche.product.orch.revert import (
        snapshot_begin, snapshot_recorder)

    class WriteLLM:
        def stream(self, messages, tools=None, capabilities=None):
            from deeparche.core.types import StreamEvent, Usage
            seen = any(m.get("role") == "tool" for m in messages)
            if not seen:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "w1", "name": "write_file",
                    "arguments": {"path": "created.txt", "content": "x"}})
            else:
                yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="done", usage=Usage(
                input_tokens=10, output_tokens=1))

    work = scratch_path("rt_turn_snap_")
    store = MemoryStore()

    def write_file(path: str, content: str) -> str:
        _write(work, path, content)
        return "ok"

    comp = make_components(work)
    comp.llm = WriteLLM()
    comp.loop.llm = comp.llm
    comp.tools.register(name="write_file", description="write",
                        parameters={"type": "object", "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"}}})(write_file)
    repo = SnapshotRepo(work, data_dir=os.path.join(work, ".snap"))
    repo.baseline()
    comp.checkpoint = repo
    begins: list[int] = []
    ends: list[int] = []

    def _begin(cp, seq):
        begins.append(int(seq))
        snapshot_begin(comp)(cp, seq)

    def _end(cp, seq):
        ends.append(int(seq))
        snapshot_recorder(comp)(cp, seq)

    from deeparche.orch.runtime import run_agent_once
    result = run_agent_once("写文件", components=comp, session_mgr=store,
                            snapshot=_end, snapshot_begin=_begin)
    assert result.final_content
    assert len(begins) == 1 and len(ends) == 1, (begins, ends)
    assert begins[0] <= ends[0]
    sid = comp.session.session_id
    saved = store.load_window(sid)
    cp = (saved or {}).get("checkpoint") or {}
    turn = _turn_entry(cp)
    assert turn["status"] == "complete", turn
    assert turn["start"] and turn["end"], turn
    assert "created.txt" in turn["files"], turn["files"]
    assert turn["start"] != turn["end"], "start/end 必须是两次 capture"
    print("✅ T1 SessionRuntime：start/end 各一次 + turn delta files")


def test_subagent_and_one_line_snapshot_wiring_source_guard():
    """T1：子代理/一行式入口必须接线 snapshot_begin（源码级守卫）。"""
    import inspect
    import deeparche.orch.subagent as subagent_mod
    import deeparche.orch.runtime as runtime_mod
    import deeparche.product.orch.assembly as assembly_mod

    drive = inspect.getsource(subagent_mod.SubAgentDriver._drive)
    assert "self._deps.snapshot_begin(" in drive
    assert drive.index("self._deps.snapshot_begin(") < drive.index(
        "sub_loop.run_stream("), "start 必须在文件变更（run_stream）之前"
    assert "snapshot_begin" in inspect.getsource(subagent_mod.SubAgentDeps)
    asm = inspect.getsource(assembly_mod)
    assert "snapshot_begin=snapshot_begin(components)" in asm
    once = inspect.getsource(runtime_mod.run_agent_once)
    assert "snapshot_begin=snapshot_begin" in once
    rt = inspect.getsource(runtime_mod.SessionRuntime)
    assert "self.snapshot_begin" in rt and "snapshot_begin=self.snapshot_begin" in rt
    print("✅ T1 子代理 / run_agent_once / SessionRuntime：snapshot_begin 全接线")


# ============================================================
# T2 fork 完整能力
# ============================================================

def test_subagent_turn_start_end_behavior():
    """T1 行为：子代理 turn 同样 start/end 快照（persist 后 turns 完整）。"""
    import dataclasses
    from deeparche.core.types import StreamEvent
    from deeparche.orch.subagent import SubAgentConfig
    from deeparche.tests.test_subagent_persistence import _make_manager
    from deeparche.product.orch.checkpoint import SnapshotRepo
    from deeparche.product.orch.revert import snapshot_begin, snapshot_recorder

    work = Path(scratch_path("sub_snap_"))
    _write(str(work), ".gitignore", "sessions/\n")
    repo = SnapshotRepo(str(work), data_dir=str(work / ".snap"))
    repo.baseline()

    def write_file(path: str, content: str) -> str:
        _write(str(work), path, content)
        return "ok"

    class WriteLLM:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "w1", "name": "write_file",
                    "arguments": {"path": "sub.txt", "content": "x"}})
                yield StreamEvent(type="done")
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="done", content="done")

    mgr, sm = _make_manager(
        work, "parent-id",
        {"all": SubAgentConfig(name="all", description="all",
                               persistent=True)},
        llm=WriteLLM())
    mgr._deps.parent_registry.register(
        name="write_file", description="write",
        parameters={"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}}})(
                write_file)
    comp = SimpleNamespace(checkpoint=repo)
    mgr._deps = dataclasses.replace(
        mgr._deps,
        snapshot_begin=snapshot_begin(comp),
        snapshot_recorder=snapshot_recorder(comp))
    result = mgr.run_subagent("写 sub.txt", "all")
    assert result.session_id, result
    loaded = sm.load_window(result.session_id) or {}
    cp = loaded.get("checkpoint") or {}
    turns = cp.get("turns") or []
    assert turns, "子代理 turn 必须记录快照"
    assert turns[-1]["status"] == "complete", turns[-1]
    assert "sub.txt" in turns[-1]["files"], turns[-1]["files"]
    print("✅ T1 子代理：turn start/end + turn delta files（持久化）")


def test_fork_preserves_turns_points_stack_and_revert_capability():
    """fork 复制 cut 内 turns/points/revert_stack；fork 后仍可 revert/undo。"""
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.tests.test_session_branch import _ctx, _emit

    work = scratch_path("fork_cap_")
    ctx = _ctx(work)
    out = _emit(ctx)
    repo = ctx.components.checkpoint
    ctx.session.checkpoint = {"baseline": repo.baseline()}
    _record_turn(work, ctx, "f.txt", "v1")
    ctx.session.checkpoint["points"] = [{
        "label": "cp1", "hash": repo.checkpoint("cp1"),
        "seq": int(ctx.context.events[-1].seq),
        "event_id": ctx.context.events[-1].event_id,
    }]
    # 当前 schema 的栈条目（cut 内）必须随 fork 复制——不得因 journal 隔离清空。
    ctx.session.checkpoint["revert_stack"] = [{
        "schema": 2, "scope": "both", "target_event_id": None,
        "target_seq": 0, "branch_head_event_id": None,
        "branch_head_seq": 0, "files": [], "hash": None, "messages": 0,
        "skipped": []}]
    # 父会话 in-flight journal：fork 前恢复/清理，不继承。
    ctx.session.checkpoint["revert_journal"] = {
        "op_id": "probe", "kind": "revert", "scope": "both",
        "state": "prepared", "op_pre_hash": "", "files": [],
        "entries": [], "target_event_id": None, "target_seq": 0,
        "branch_head_event_id": None, "branch_head_seq": 0,
        "created_seq": int(ctx.context.events[-1].seq),
        "created_at": "2026-12-25T00:00:00Z", "error": ""}
    _write(work, "f.txt", "v2")
    res = cmd_sessions_fork(ctx, [])
    assert res.ok, (res, out)
    child_cp = ctx.session.checkpoint
    assert child_cp.get("revert_journal") is None, "不得继承 in-flight journal"
    assert (child_cp.get("turns") or []), "fork 不得清空 turns"
    assert (child_cp.get("points") or []), "fork 不得清空 points"
    assert len(child_cp.get("revert_stack") or []) == 1, "fork 不得清空 stack"
    turn = _turn_entry(child_cp)
    assert turn["status"] == "complete" and turn["start"] and turn["end"]
    # fork 后仍可回退文件 + undo。
    res = cmd_sessions_revert(ctx, "files turn 1")
    assert res.ok, (res, out)
    assert not os.path.exists(os.path.join(work, "f.txt")), "fork 后应能回退文件"
    res = cmd_sessions_revert(ctx, "undo 1")
    assert res.ok, (res, out)
    assert _read(work, "f.txt") == "v2", "fork 后 undo 应恢复文件"
    print("✅ T2 fork：turns/points/stack 复制 + revert/undo 能力保留")


# ============================================================
# T3 journal
# ============================================================

def _repo_and_cp(work: str):
    from deeparche.product.orch.checkpoint import SnapshotRepo
    repo = SnapshotRepo(work, data_dir=os.path.join(work, ".snap"))
    repo.baseline()
    return repo, {"baseline": repo.baseline()}


def test_journal_prepared_recovery_compensates_and_committed_not_replayed():
    """T3：prepared → 补偿 op_pre_hash；committed → 只清 journal。"""
    from deeparche.product.orch.revert import (
        REVERT_JOURNAL_FIELD, new_revert_journal, recover_checkpoint_journal)

    work = scratch_path("txn_recover_")
    repo, cp = _repo_and_cp(work)
    comp = SimpleNamespace(checkpoint=repo)
    _write(work, "a.txt", "v1")
    pre = repo.checkpoint("pre")
    _write(work, "a.txt", "v2")
    journal = new_revert_journal(kind="revert", scope="both")
    journal["op_pre_hash"] = pre
    journal["files"] = ["a.txt"]
    cp[REVERT_JOURNAL_FIELD] = journal
    result = recover_checkpoint_journal(cp, comp, ())
    assert result["needs_save"] and not result["error"], result
    assert _read(work, "a.txt") == "v1", "prepared 应补偿回事务前状态"
    assert REVERT_JOURNAL_FIELD not in cp
    # committed：不得回滚工作区（只清 journal）。
    _write(work, "a.txt", "v3")
    cp[REVERT_JOURNAL_FIELD] = {**journal, "state": "committed"}
    result = recover_checkpoint_journal(cp, comp, ())
    assert result["needs_save"] and REVERT_JOURNAL_FIELD not in cp
    assert _read(work, "a.txt") == "v3", "committed 不得误恢复"
    print("✅ T3 journal：prepared 补偿 / committed 不误恢复")


def test_resume_open_journal_recovery_wiring_source_guard():
    """T3：resume/open 必须接 recover_journal（先恢复/标记再继续）。"""
    import inspect
    from deeparche.product.api import runtime as api_runtime
    from deeparche.product.orch import revert as revert_mod

    resume = inspect.getsource(api_runtime.SessionLifecycle.resume)
    assert "on_loaded=self._on_loaded_session_restore" in resume
    hook = inspect.getsource(api_runtime.SessionLifecycle._on_loaded_session_restore)
    assert "recover_session_revert_state(" in hook, \
        "resume/open 必须走统一恢复入口"
    helper = inspect.getsource(revert_mod.recover_session_revert_state)
    assert "recover_checkpoint_journal(" in helper
    assert "recover_turn_pending(" in helper
    assert "_journal_recovery" in resume, "恢复结果必须落盘"
    print("✅ T3 resume/open：统一恢复入口接线 + 结果持久化")


def test_resume_open_recovers_prepared_journal_and_pending_gap():
    """T3/G3：真实 ProductRuntime.resume 先恢复 journal + 封口 pending gap。

    服务面测试环境默认 `[snapshot].enabled=false`（无 repo）——用无文件事务
    验证 open 钩子的恢复/清 journal/落盘路径；文件补偿由 engine 用例覆盖。
    """
    import deeparche.orch.providers as providers_mod
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.revert import new_revert_journal
    from deeparche.tests.test_product_api import (
        FakeAdapter, _isolated_user_config, _make_workdir)

    work = str(_make_workdir())
    orig = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=work,
                                sandbox_mode="passthrough", load_env=False)
            try:
                rt.run("hello", on_approval=lambda info: "approve")
                sid = rt.session_id
                cp = rt.session.checkpoint
                cp["revert_journal"] = new_revert_journal(
                    kind="revert", scope="context-only")
                _loaded = rt.session_mgr.load_window(sid) or {}
                _last_seq = int(
                    (_loaded.get("events") or [{}])[-1].get("seq") or 0)
                cp["turn_snapshot_pending"] = {
                    "start": "", "seq": _last_seq + 1,
                    "error": "模拟中断"}
                _save_ctx = SimpleNamespace(
                    pending_session=False, current_session_id=sid,
                    session=rt.session, context=rt.context,
                    session_mgr=rt.session_mgr,
                    messages_log=rt.messages_log,
                    cost_tracker=rt.cost_tracker)
                save_session(_save_ctx)
            finally:
                rt.close()
            rt2 = ProductRuntime(provider="fake", api_key="k", work_dir=work,
                                 sandbox_mode="passthrough", load_env=False)
            try:
                rt2.resume(sid)
                assert "revert_journal" not in rt2.session.checkpoint
                turns = rt2.session.checkpoint.get("turns") or []
                assert turns and turns[-1]["status"] == "gap", turns
                saved = rt2.session_mgr.load_window(sid) or {}
                saved_cp = saved.get("checkpoint") or {}
                assert "revert_journal" not in saved_cp
                assert (saved_cp.get("turns") or [])[-1]["status"] == "gap"
            finally:
                rt2.close()
    finally:
        providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)
    print("✅ G3 resume/open：journal 清理 + pending 封口 gap（已落盘）")


def test_resume_open_saves_pending_only_gap():
    """G3 真缺陷：只有 turn_snapshot_pending（无 journal）也必须落盘 gap。

    与带 journal 的用例分离：这里 revert_journal 不存在，确保 needs_save
    来自 pending_dirty 而不是 journal recovery。
    """
    import deeparche.orch.providers as providers_mod
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.actions.base import save_session
    from deeparche.tests.test_product_api import (
        FakeAdapter, _isolated_user_config, _make_workdir)

    work = str(_make_workdir())
    orig = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=work,
                                sandbox_mode="passthrough", load_env=False)
            try:
                rt.run("hello", on_approval=lambda info: "approve")
                sid = rt.session_id
                cp = rt.session.checkpoint
                _loaded = rt.session_mgr.load_window(sid) or {}
                _last_seq = int(
                    (_loaded.get("events") or [{}])[-1].get("seq") or 0)
                assert "revert_journal" not in cp
                cp["turn_snapshot_pending"] = {
                    "start": "S", "seq": _last_seq + 1,
                    "error": "模拟中断（仅 pending）"}
                _save_ctx = SimpleNamespace(
                    pending_session=False, current_session_id=sid,
                    session=rt.session, context=rt.context,
                    session_mgr=rt.session_mgr,
                    messages_log=rt.messages_log,
                    cost_tracker=rt.cost_tracker)
                save_session(_save_ctx)
            finally:
                rt.close()
            rt2 = ProductRuntime(provider="fake", api_key="k", work_dir=work,
                                 sandbox_mode="passthrough", load_env=False)
            try:
                rt2.resume(sid)
                cp2 = rt2.session.checkpoint
                assert "turn_snapshot_pending" not in cp2
                assert (cp2.get("turns") or [])[-1]["status"] == "gap"
                saved = rt2.session_mgr.load_window(sid) or {}
                saved_cp = saved.get("checkpoint") or {}
                assert "turn_snapshot_pending" not in saved_cp, \
                    "pending-only 恢复未落盘（下次 open 会重复处理）"
                assert (saved_cp.get("turns") or [])[-1]["status"] == "gap"
            finally:
                rt2.close()
    finally:
        providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)
    print("✅ G3 pending-only：resume 后磁盘 gap + pending 清除")


def test_journal_persisted_before_any_file_change():
    """T3：任何文件恢复之前，journal=prepared 已 save。"""
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.tests.test_session_branch import _ctx, _emit

    work = scratch_path("txn_order_")
    ctx = _ctx(work)
    _emit(ctx)
    repo = ctx.components.checkpoint
    ctx.session.checkpoint = {"baseline": repo.baseline()}
    _record_turn(work, ctx, "a.txt", "v1")
    _write(work, "a.txt", "v2")
    svc = SessionBranchService(ctx)
    plan = svc.plan_revert_turn(svc.session_ref, 1, "files")
    log: list[tuple] = []
    orig_revert = repo.revert
    orig_persist = svc._persist_session

    def revert(hash, files):
        log.append(("revert", bool(ctx.session.checkpoint.get("revert_journal"))))
        return orig_revert(hash, files)

    def persist():
        journal = ctx.session.checkpoint.get("revert_journal") or {}
        log.append(("save", journal.get("state")))
        return orig_persist()

    repo.revert = revert                      # type: ignore[method-assign]
    svc._persist_session = persist            # type: ignore[method-assign]
    res = svc.commit_revert(plan)
    assert res.files_restored == ["a.txt"], res
    kinds = [item[0] for item in log]
    assert kinds.index("save") < kinds.index("revert"), log
    assert log[0] == ("save", "prepared"), log
    assert ("revert", True) in log, log
    print("✅ T3 journal：prepared 先落盘，后改文件")


def test_journal_unresolved_blocks_next_revert_and_durable_branch_completes():
    """T3：未决 journal 阻止下一次 revert；context 已提交则补栈（F5b）。"""
    from deeparche.core.context import KIND_BRANCH
    from deeparche.product.orch.revert import (
        REVERT_JOURNAL_FIELD, new_revert_journal, recover_checkpoint_journal)
    from deeparche.product.orch.session_branch import (
        BranchRevertFailed, SessionBranchService)
    from deeparche.tests.test_session_branch import _ctx, _emit

    work = scratch_path("txn_guard_")
    ctx = _ctx(work)
    _emit(ctx)
    repo = ctx.components.checkpoint
    ctx.session.checkpoint = {"baseline": repo.baseline()}
    _record_turn(work, ctx, "a.txt", "v1")
    cp = ctx.session.checkpoint
    # 1) recovery_required → 下一次 plan/commit 必须可见失败。
    cp[REVERT_JOURNAL_FIELD] = {
        **new_revert_journal(kind="revert", scope="both"),
        "state": "recovery_required", "error": "probe recovery required"}
    svc = SessionBranchService(ctx)
    try:
        svc.plan_revert_turn(svc.session_ref, 1, "context")
    except BranchRevertFailed as exc:
        assert "probe recovery required" in str(exc), exc
    else:
        raise AssertionError("未决 journal 未阻止下一次 revert")
    # 2) context 已提交（sys_branch 在 created_seq 之后）→ 补栈并清 journal。
    del cp[REVERT_JOURNAL_FIELD]
    created = int(ctx.context.events[-1].seq)
    entry = {"schema": 2, "scope": "both", "target_event_id": None,
             "target_seq": 0, "branch_head_event_id": None,
             "branch_head_seq": 0, "files": [], "hash": None,
             "messages": 1, "skipped": []}
    journal = new_revert_journal(kind="revert", scope="both",
                                 target_event_id=None, created_seq=created)
    journal["entries"] = [entry]
    cp[REVERT_JOURNAL_FIELD] = journal
    ctx.context.apply_branch_revert(
        None, target_seq=0, source_window_id=None,
        branch_head_event_id=None, reason="revert")
    events = [ev for ev in ctx.context.events
              if ev.kind == KIND_BRANCH and int(ev.seq) > created]
    assert events, "夹具应有新 sys_branch"
    result = recover_checkpoint_journal(
        cp, ctx.components,
        [ev for ev in ctx.context.events if int(ev.seq) > created])
    assert result["completed"] and not result["error"], result
    assert cp.get("revert_stack"), "context 已提交应补写栈条目"
    assert REVERT_JOURNAL_FIELD not in cp
    print("✅ T3 journal：未决阻止新回退；durable branch 补栈（F5b）")


def test_commit_save_failure_keeps_consistent_stack_and_journal():
    """T3：save 失败 → journal 保留/恢复，不出现 branch 已落盘但栈无记录。"""
    from unittest import mock
    import deeparche.product.orch.actions.base as actions_base
    from deeparche.product.orch.session_branch import (
        BranchRevertFailed, SessionBranchService)
    from deeparche.tests.test_session_branch import _ctx, _emit

    work = scratch_path("txn_savefail_")
    ctx = _ctx(work)
    _emit(ctx)
    repo = ctx.components.checkpoint
    ctx.session.checkpoint = {"baseline": repo.baseline()}
    _record_turn(work, ctx, "a.txt", "v1")
    _write(work, "a.txt", "v2")
    svc = SessionBranchService(ctx)
    plan = svc.plan_revert_turn(svc.session_ref, 1, "both")
    orig = actions_base.save_session
    calls = {"n": 0}

    def flaky(host, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:          # _finish_txn 的 committed 保存
            raise OSError("injected save failure")
        return orig(host, *a, **k)

    with mock.patch.object(actions_base, "save_session", flaky):
        try:
            svc.commit_revert(plan)
        except BranchRevertFailed:
            pass
        else:
            raise AssertionError("save 失败必须可见")
    # 恢复后：branch 已提交 ⇒ 栈必须已有条目（F5b 不留空洞）。
    stack = ctx.session.checkpoint.get("revert_stack") or []
    assert stack, "恢复后栈必须有记录（branch 已落盘）"
    assert "revert_journal" not in ctx.session.checkpoint
    saved = ctx.session_mgr.load_window(ctx.current_session_id) or {}
    saved_cp = saved.get("checkpoint") or {}
    assert saved_cp.get("revert_stack"), "栈记录必须已持久化"
    print("✅ T3 save 失败：恢复补齐栈；无 F5b 半状态")


# ============================================================
# T4 gap / 旧 schema（其余引擎用例在 test_revert.py）
# ============================================================

def test_old_stack_undo_fail_visible():
    """T4：旧 stack（无 schema）不做 legacy undo。"""
    from deeparche.product.orch.revert import undo

    cp = {"revert_stack": [{
        "target_event_id": "t", "target_seq": 1,
        "branch_head_event_id": "h", "branch_head_seq": 2,
        "files": ["a"], "hash": "H", "scope": "both"}]}
    try:
        undo(cp, SimpleNamespace(checkpoint=None), 1)
    except ValueError as exc:
        assert "schema" in str(exc), exc
    else:
        raise AssertionError("旧 stack 未被拒绝")
    assert len(cp["revert_stack"]) == 1, "拒绝时不得弹栈"
    print("✅ T4 旧 stack：fail-visible（不迁移/不 legacy undo）")


# ============================================================
# T5 完整树只记录，默认 delta
# ============================================================

def test_full_tree_recorded_but_revert_is_delta_only():
    """T5：start/end 完整树记录；revert 只动 turn files，不 checkout 全树。"""
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot, revert_turns)
    from deeparche.tests.test_revert import (
        FakeComponents, head_event, make_repo, make_session)

    work = scratch_path("full_tree_")
    repo = make_repo(work)
    base = repo.baseline()
    ctx, events = make_session(1)
    h1 = head_event(events, 1)
    cp = {"baseline": base}
    comp = FakeComponents(repo)
    begin_turn_snapshot(cp, comp, h1.seq)
    _write(work, "agent.txt", "a1")
    record_turn_snapshot(cp, comp, h1.seq)
    turn = _turn_entry(cp)
    assert turn["start"] and turn["end"] and turn["start"] != turn["end"]
    # 用户/他人修改不在 turn files —— delta 不得触碰。
    _write(work, "agent.txt", "a2")
    _write(work, "user.txt", "u1")
    steps, files, _final = revert_turns(events, cp, comp, 1)
    assert files == ["agent.txt"], files
    assert not os.path.exists(os.path.join(work, "agent.txt"))
    assert _read(work, "user.txt") == "u1", "不得 checkout 完整树（用户修改保留）"
    # 完整树对象仍在（记录不删除/不 GC）。
    code, _out, _err = repo._git("cat-file", "-t", turn["start"])
    assert code == 0, "start 完整树必须可查"
    print("✅ T5 完整树记录 + 默认 delta（不触碰用户修改）")


# ============================================================
# T6 用户/并发/极端
# ============================================================

def test_turn_delta_chinese_space_paths_and_other_session_file():
    """T6：中文/空格路径 delta；其他会话文件不被误改。"""
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot, revert_turns)
    from deeparche.tests.test_revert import (
        FakeComponents, head_event, make_repo, make_session)

    work = scratch_path("paths_")
    repo = make_repo(work)
    base = repo.baseline()
    ctx, events = make_session(1)
    h1 = head_event(events, 1)
    cp = {"baseline": base}
    comp = FakeComponents(repo)
    begin_turn_snapshot(cp, comp, h1.seq)
    _write(work, "中文 文件.txt", "内容")
    record_turn_snapshot(cp, comp, h1.seq)
    _write(work, "其他.txt", "other")
    steps, files, _final = revert_turns(events, cp, comp, 1)
    assert files == ["中文 文件.txt"], files
    assert not os.path.exists(os.path.join(work, "中文 文件.txt"))
    assert _read(work, "其他.txt") == "other", "非本 turn 文件不得触碰"
    print("✅ T6 中文/空格路径 delta + 其他文件不受影响")


def test_interrupted_turn_without_end_is_gap_and_not_merged():
    """T6：begin 后进程中断（无 end）→ gap；下一轮不合并。"""
    from deeparche.product.orch.revert import (
        TURN_STATUS_GAP, begin_turn_snapshot, record_turn_snapshot,
        segment_gap, segment_files)
    from deeparche.tests.test_revert import FakeComponents, make_repo

    work = scratch_path("interrupt_")
    repo = make_repo(work)
    cp = {"baseline": repo.baseline()}
    comp = FakeComponents(repo)
    begin_turn_snapshot(cp, comp, 1)
    _write(work, "half.txt", "half")
    # 模拟中断：不调用 record；下一轮 begin 先封口上一轮为 gap。
    begin_turn_snapshot(cp, comp, 5)
    _write(work, "next.txt", "next")
    record_turn_snapshot(cp, comp, 5)
    turns = cp["turns"]
    assert [t["status"] for t in turns] == [TURN_STATUS_GAP, "complete"], turns
    assert segment_files(cp, 0, 5) == ["next.txt"], "gap 轮文件不得并入"
    assert "gap" in segment_gap(cp, 0, 5)
    print("✅ T6 中断轮：gap 封口；不跨 gap 合并文件")


def test_snapshot_unavailable_records_gap_but_context_still_reverts():
    """T6：快照禁用/失败 → 轮次 gap（文件不可用）；context 回退照常。"""
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot, revert_turns)
    from deeparche.tests.test_revert import (
        FakeComponents, head_event, make_session)

    class _EmptyRepo:
        def checkpoint(self, label):
            return ""

        def diff_files(self, a, b):
            return []

    ctx, events = make_session(1)
    h1 = head_event(events, 1)
    cp = {}
    comp = FakeComponents(_EmptyRepo())
    begin_turn_snapshot(cp, comp, h1.seq)
    record_turn_snapshot(cp, comp, h1.seq)
    assert cp["turns"][0]["status"] == "gap", cp["turns"]
    steps, files, final = revert_turns(
        events, cp, comp, 1, scope="context-only")
    assert files == [] and steps[0].hash is None
    assert final is None
    assert len(cp["revert_stack"]) == 1
    print("✅ T6 快照不可用：gap 记录 + context-only 仍可回退")


def test_turn_coordinate_user_event_turn1_files_revert_and_event_fork():
    """F1/F2：turn 快照坐标 = 本轮 user 事件 seq；turn 1 回退不含上一轮；
    event fork 保留 cut 内 turn 快照且 fork 后仍可 revert/undo。"""
    import json as _json
    from deeparche.tests._config_fixture import write_config
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.revert import (
        resolve_turn_targets, segment_files,
    )
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.product.orch.actions.session import cmd_sessions_fork

    class _WriteTurnLLM:
        def __init__(self):
            self.queue: list[tuple[str, str]] = []
            self.n = 0

        def set_turn(self, writes):
            self.queue = list(writes)

        def stream(self, messages, tools=None, capabilities=None):
            from deeparche.core.types import StreamEvent, Usage
            if not self.queue:
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(
                    type="done", content="ok",
                    usage=Usage(input_tokens=5, output_tokens=1))
                return
            path, content = self.queue.pop(0)
            self.n += 1
            yield StreamEvent(type="tool_call", tool_call={
                "id": f"call_{self.n}", "type": "function",
                "name": "write",
                "arguments": _json.dumps(
                    {"path": path, "content": content},
                    ensure_ascii=False)})
            yield StreamEvent(
                type="done",
                usage=Usage(input_tokens=5, output_tokens=1))

    toml = """\
[approval]
tool_confirmation = true

[snapshot]
enabled = true

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "k"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"

[model_calls.title]
enabled = false

[model_calls.summarize]
enabled = false
"""
    work = str(scratch_path("coord_fix_"))
    write_config(work, "deeparche.toml", toml, encoding="utf-8")
    _write(work, "rfix_base.txt", "base0")
    _write(work, "rfix_other.txt", "other")
    llm = _WriteTurnLLM()
    with scoped_user_config(prefix="coord_fix_home_"):
        rt = ProductRuntime(
            provider="fake", model="fake-model", api_key="k",
            work_dir=work, llm=llm, sandbox_mode="passthrough",
            load_env=False)
        try:
            llm.set_turn([
                ("rfix_a.txt", "a1"),
                ("rfix_base.txt", "base1"),
            ])
            rt.run("turn1", on_approval=lambda _info: "approve")
            llm.set_turn([
                ("rfix_a.txt", "a2"),
                ("rfix_b.txt", "b2"),
                ("rfix_base.txt", "base2"),
            ])
            rt.run("turn2", on_approval=lambda _info: "approve")
            sid = rt.session_id
            loaded = rt.session_mgr.load_window(sid) or {}
            cp = loaded.get("checkpoint") or {}
            events = loaded.get("events") or []
            user_events = [
                ev for ev in events
                if ev.get("kind") == "turn"
                and ((ev.get("payload") or {}).get("turn") or {})
                .get("role") == "user"]
            users = [int(ev["seq"]) for ev in user_events]
            turns = cp.get("turns") or []
            assert len(turns) == 2 and len(users) == 2, (turns, users)
            assert [int(t["seq"]) for t in turns] == users, (
                "turn 快照坐标必须是本轮 user 事件 seq（非回合末控制事件 seq）",
                turns, users)
            # F1 区间：turn 1 = 丢弃最后一个 user 起的内容，只命中 turn2 快照。
            tgt = resolve_turn_targets(events, 1)[0]
            t_seq = int(tgt["target_seq"])
            h_seq = int(tgt["branch_head_seq"])
            assert t_seq < int(turns[1]["seq"]) <= h_seq, tgt
            assert not (t_seq < int(turns[0]["seq"])), tgt
            only2 = set(segment_files(cp, t_seq, h_seq))
            assert only2 == {"rfix_a.txt", "rfix_b.txt", "rfix_base.txt"}, only2
            # 真实 CLI 命令：files turn 1 只回退 turn2 的文件改动。
            ctx = rt.command_context(
                confirm=lambda *a, **k: True,
                emit=lambda *a, **k: None)
            res = cmd_sessions_revert(ctx, "files turn 1")
            assert res.ok, res
            assert _read(work, "rfix_a.txt") == "a1"
            assert _read(work, "rfix_base.txt") == "base1"
            assert not os.path.exists(os.path.join(work, "rfix_b.txt"))
            assert _read(work, "rfix_other.txt") == "other"
            assert ctx.session.checkpoint.get("revert_stack")
            res = cmd_sessions_revert(ctx, "undo")
            assert res.ok, res
            assert _read(work, "rfix_a.txt") == "a2"
            assert _read(work, "rfix_b.txt") == "b2"
            assert _read(work, "rfix_base.txt") == "base2"
            assert _read(work, "rfix_other.txt") == "other"
            # F2：event fork 在 user2 前裁切——cut 内 turn1 快照必须保留。
            res = cmd_sessions_fork(
                ctx, ["event", str(user_events[1]["event_id"])])
            assert res.ok, res
            fork_sid = ctx.current_session_id
            assert fork_sid and fork_sid != sid
            fork_cp = ctx.session.checkpoint
            fork_turns = fork_cp.get("turns") or []
            assert len(fork_turns) == 1, fork_turns
            assert fork_turns[0]["status"] == "complete", fork_turns
            assert int(fork_turns[0]["seq"]) == users[0], fork_turns
            assert set(fork_turns[0]["files"]) == {
                "rfix_a.txt", "rfix_base.txt"}, fork_turns[0]["files"]
            # fork 能力不降级：仍可 revert/undo。
            res = cmd_sessions_revert(ctx, "files turn 1")
            assert res.ok, res
            assert not os.path.exists(os.path.join(work, "rfix_a.txt"))
            assert _read(work, "rfix_base.txt") == "base0"
            res = cmd_sessions_revert(ctx, "undo")
            assert res.ok, res
            assert _read(work, "rfix_a.txt") == "a2"
            assert _read(work, "rfix_base.txt") == "base2"
        finally:
            rt.close()
    print("✅ F1/F2 坐标：turn1 仅回退 turn2；event fork 保留 cut 内 turn "
          "且不降级")


def test_cli_cmd_resume_recovers_journal_and_pending_persisted():
    """F3：CLI `/sessions resume`（cmd_resume）与 ProductRuntime 同源执行
    pending 封口 + journal 恢复/补偿并落盘；失败 fail-visible。"""
    from deeparche.product.orch.revert import new_revert_journal
    from deeparche.product.orch.actions.agent import cmd_resume
    from deeparche.tests.test_commands_side_effects import (
        make_ctx, _seed_store_session,
    )

    work = str(scratch_path("cli_resume_fix_"))
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work, confirm_result=True, with_snapshot=True)
        ctx.work_dir = work
        # FakeCost 不带 cost_recorded；与 CLI 成本恢复无关，置 None 跳过该支路。
        ctx.cost_tracker = None
        out: list[str] = []
        ctx.emit = lambda text, level="info": out.append(str(text))
        store = ctx.session_mgr._store
        repo = ctx.components.checkpoint
        # baseline 包含 a.txt=qa1 + unrelated；op_pre_hash 即该状态。
        _write(work, "unrelated.txt", "keep")
        _write(work, "a.txt", "qa1")
        pre = repo.baseline()
        assert pre, repo.last_baseline
        _write(work, "a.txt", "qa2")
        _write(work, "b.txt", "qb2")
        # 模拟已拍过 turn2 快照（b 曾入快照 ⇒ 补偿回 pre 时允许删除）。
        assert repo.checkpoint("turn-end")
        base_turns = [
            {"seq": 2, "start": pre, "end": pre,
             "files": ["a.txt"], "status": "complete"},
            {"seq": 4, "start": pre, "end": pre,
             "files": ["a.txt"], "status": "complete"},
        ]

        # ① prepared journal → 补偿 op_pre_hash 文件并清 journal（落盘）。
        j1 = new_revert_journal(kind="revert", scope="both")
        j1["state"] = "prepared"
        j1["op_pre_hash"] = pre
        j1["files"] = ["a.txt", "b.txt"]
        _seed_store_session(store, "resume-prep", {
            "baseline": pre, "turns": list(base_turns), "revert_journal": j1,
        })
        res = cmd_resume(ctx, "resume-prep")
        assert res.ok, (res, out)
        assert _read(work, "a.txt") == "qa1", "prepared 必须补偿 op_pre_hash"
        assert not os.path.exists(os.path.join(work, "b.txt"))
        assert _read(work, "unrelated.txt") == "keep"
        saved = (store.load_window("resume-prep") or {}).get("checkpoint") or {}
        assert saved.get("revert_journal") is None, "恢复结果必须落盘"
        assert len(saved.get("turns") or []) == 2, saved.get("turns")

        # ② committed journal → 不重放文件；仅清 journal（落盘）。
        _write(work, "a.txt", "qa2")
        _write(work, "b.txt", "qb2")
        j2 = new_revert_journal(kind="revert", scope="both")
        j2["state"] = "committed"
        j2["op_pre_hash"] = pre
        j2["files"] = ["a.txt", "b.txt"]
        _seed_store_session(store, "resume-committed", {
            "baseline": pre, "turns": list(base_turns), "revert_journal": j2,
        })
        res = cmd_resume(ctx, "resume-committed")
        assert res.ok, (res, out)
        assert _read(work, "a.txt") == "qa2", "committed 不得重放补偿"
        assert _read(work, "b.txt") == "qb2"
        saved = (store.load_window("resume-committed")
                 or {}).get("checkpoint") or {}
        assert saved.get("revert_journal") is None, "committed 恢复须落盘"

        # ③ pending-only → 封口 gap + 清 pending（落盘）。
        seed_loaded = store.load_window("resume-prep") or {}
        last_ev = max(int(ev.get("seq") or 0)
                      for ev in (seed_loaded.get("events") or [{}]))
        _seed_store_session(store, "resume-pending", {
            "baseline": pre,
            "turns": [{"seq": max(1, last_ev - 1), "start": pre, "end": pre,
                       "files": ["a.txt"], "status": "complete"}],
            "turn_snapshot_pending": {
                "start": pre, "seq": last_ev + 1, "error": ""},
        })
        res = cmd_resume(ctx, "resume-pending")
        assert res.ok, (res, out)
        saved = (store.load_window("resume-pending")
                 or {}).get("checkpoint") or {}
        assert saved.get("turn_snapshot_pending") is None, "pending 必须清除落盘"
        saved_turns = saved.get("turns") or []
        assert len(saved_turns) == 2 and saved_turns[-1].get("status") == "gap", \
            saved_turns

        # ④ recovery_required → fail-visible（不继续恢复、不覆盖 journal）。
        _write(work, "a.txt", "qa2")
        _write(work, "b.txt", "qb2")
        j4 = new_revert_journal(kind="revert", scope="both")
        j4["state"] = "recovery_required"
        j4["error"] = "模拟恢复失败"
        _seed_store_session(store, "resume-broken", {
            "baseline": pre, "turns": list(base_turns), "revert_journal": j4,
        })
        out.clear()
        res = cmd_resume(ctx, "resume-broken")
        assert not res.ok, res
        assert res.status == "internal_error", res
        assert any("回退事务恢复失败" in t for t in out), out
        assert _read(work, "a.txt") == "qa2", "恢复失败不得改文件"
        persisted = (store.load_window("resume-broken")
                     or {}).get("checkpoint") or {}
        jp = persisted.get("revert_journal") or {}
        assert jp.get("state") == "recovery_required", jp
    finally:
        os.chdir(old)
    print("✅ F3 CLI resume：prepared/committed/pending 恢复落盘；"
          "失败 fail-visible")


if __name__ == "__main__":
    tests = [
        test_runtime_turn_start_end_and_delta_files,
        test_subagent_and_one_line_snapshot_wiring_source_guard,
        test_subagent_turn_start_end_behavior,
        test_fork_preserves_turns_points_stack_and_revert_capability,
        test_journal_prepared_recovery_compensates_and_committed_not_replayed,
        test_resume_open_journal_recovery_wiring_source_guard,
        test_journal_persisted_before_any_file_change,
        test_resume_open_recovers_prepared_journal_and_pending_gap,
        test_resume_open_saves_pending_only_gap,
        test_journal_unresolved_blocks_next_revert_and_durable_branch_completes,
        test_commit_save_failure_keeps_consistent_stack_and_journal,
        test_old_stack_undo_fail_visible,
        test_full_tree_recorded_but_revert_is_delta_only,
        test_turn_delta_chinese_space_paths_and_other_session_file,
        test_interrupted_turn_without_end_is_gap_and_not_merged,
        test_snapshot_unavailable_records_gap_but_context_still_reverts,
        test_turn_coordinate_user_event_turn1_files_revert_and_event_fork,
        test_cli_cmd_resume_recovers_journal_and_pending_persisted,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:                     # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n回退 delta/事务测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n回退 delta/事务测试全部通过 ✅（{len(tests)} 项）")
