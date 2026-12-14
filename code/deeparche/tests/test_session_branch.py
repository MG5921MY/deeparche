"""会话时间线分支（PLAN-000399）：唯一 SessionBranchService 的领域/命令/API。

覆盖面：
- fork：头 fork / event 前缀 fork；只复制对话，不操作工作区文件；
- revert：user turn start cut-before；target 顺序（激活→存在→可见→user）；
- assistant/tool/control 不是独立 target（target_not_user_turn）；
- undo：空栈 no-op `performed=False`；
- 分支元数据写入 session.json（独立于 subagent parent/root 字段）；
- fork 成本是物理复制（head 完整 / event prefix），不再 branch_only；
- `/sessions fork|revert` 零兼容语法；旧 `/fork` `/revert` 不再存在；
- pending 空会话保持 `unavailable` / `revert_failed`，不误报 target 错误。
"""

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
setup_stdout()

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402
from deeparche.orch.event_journal import EventJournal, load_events  # noqa: E402
from deeparche.orch.transcript import DisplayProjector, turn_dicts  # noqa: E402


def _visible(events):
    return [r for r in DisplayProjector.project(events) if r.visible]


def _user(events, idx: int):
    users = [r for r in _visible(events)
             if r.kind == "turn" and r.role == "user"]
    return users[idx]


def _seed(ctx, pairs: int = 2) -> list[dict]:
    for i in range(pairs):
        ctx.context.add_user(f"u{i}")
        ctx.context.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]))
    ctx.context.flush_event_journal()
    ctx.messages_log[:] = turn_dicts(DisplayProjector.project(ctx.context.events))
    return [dict(ev) if isinstance(ev, dict) else ev
            for ev in ctx.context.event_journal.iter_events()]


def _ctx(work: str, *, with_snapshot: bool = True):
    from deeparche.tests.test_commands_side_effects import make_ctx
    ctx = make_ctx(work, confirm_result=True, with_snapshot=with_snapshot)
    return ctx


def _emit(ctx) -> list[str]:
    out: list[str] = []
    ctx.emit = lambda text, level="info": out.append(text)
    return out


def _write_sidecar_state(sessions_dir, sid: str, name: str = "todo",
                         payload: dict | None = None) -> Path:
    """写一个会话级旁路产物（`<sid>.state/<name>.json`）——sidecar 复制夹具。"""
    state_dir = Path(sessions_dir) / f"{sid}.state"
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / f"{name}.json"
    target.write_text(json.dumps({"data": payload or {}}), encoding="utf-8")
    return target


def _priced_turn(ctx, tracker, label: str, usage: Usage, at: float):
    """加一轮带 step_usages/step_pricing 的 turn，并绑定 tracker 成本坐标。"""
    from deeparche.llm.pricing import PricingSnapshot

    ctx.context.add_user(label)
    snap = PricingSnapshot.capture(
        tracker.pricing, usage, at=at, provider="p", model="m",
        source="configured").to_dict()
    ev = ctx.context.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text=f"a-{label}")]),
        usage=usage, step_usages=[usage], step_pricing=[snap])
    tracker.add(usage, at=at, elapsed=1.0, context_sample=True,
                last_call=usage, steps=[usage])
    assert tracker.bind_last_turn(ev.event_id)
    ctx.context.flush_event_journal()
    ctx.messages_log[:] = turn_dicts(
        DisplayProjector.project(ctx.context.events))
    return ev


def _add_keepalive(tracker, *, cost: float = 0.25) -> None:
    from deeparche.llm.pricing import PricingSnapshot

    usage = Usage(input_tokens=10, output_tokens=0, calls=1)
    snap = PricingSnapshot.capture(
        tracker.pricing, usage, at=1002.0, provider="p", model="m",
        source="configured").to_dict()
    tracker.add_keepalive(
        usage, cost=cost, pricing_snapshot=snap)


def test_fork_head_prefix_metadata_and_no_workspace_ops():
    """`/sessions fork`：全量事件前缀 + session.json 分支块 + 不碰工作区文件。"""
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.session_store import fork_sidecars  # noqa: F401

    work = tempfile.mkdtemp(prefix="branch_head_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        before = _seed(ctx, 3)
        old_sid = ctx.current_session_id
        old_loop = ctx.loop
        keep = Path(work) / "keep.txt"
        keep.write_text("workspace-untouched", encoding="utf-8")
        result = cmd_sessions_fork(ctx, [])
        assert result.ok, result
        new_sid = ctx.current_session_id
        assert new_sid and new_sid != old_sid
        assert ctx.loop is old_loop, "fork 不得替换 loop"
        assert keep.read_text(encoding="utf-8") == "workspace-untouched"
        assert any("已分叉新会话" in x for x in out), out
        assert any("完整复制" in x for x in out), out
        assert not any("事件前缀裁切" in x for x in out), out

        new_events = [dict(ev) if isinstance(ev, dict) else ev
                      for ev in ctx.context.event_journal.iter_events()]
        assert [e["event_id"] for e in new_events] == [
            e["event_id"] for e in before], "头 fork 必须完整复制事件前缀"
        assert ctx.context.event_journal.session_id == new_sid
        # 旧会话事件/索引仍存在（fork 是复制，不是移动）。
        old_events, _torn = load_events(ctx.session_mgr.sessions_dir, old_sid)
        assert [e["event_id"] for e in old_events] == [
            e["event_id"] for e in before]

        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == new_sid)
        assert meta.fork_parent_session_id == old_sid, meta
        assert meta.fork_root_session_id == old_sid, meta
        assert meta.forked_from_event_id == "", \
            "头 fork 的 from_event_id 为空（不是把当前头当 cut-before）"
        assert meta.forked_at_seq == max(int(e["seq"]) for e in before) + 1
        # 新消息只写新 journal；旧 journal 事件不变。
        old_count = len(old_events)
        ctx.context.add_user("fork-after")
        ctx.context.flush_event_journal()
        new_events2, _torn2 = load_events(
            ctx.session_mgr.sessions_dir, new_sid)
        assert len(new_events2) == len(before) + 1, len(new_events2)
        old_events2, _torn3 = load_events(
            ctx.session_mgr.sessions_dir, old_sid)
        assert len(old_events2) == old_count, len(old_events2)
        # 分支元数据不得复用 subagent parent/root 身份字段。
        assert meta.parent_session_id == "", meta
        assert meta.root_session_id == "", meta
        assert meta.agent_kind == "primary", meta
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ /sessions fork：事件前缀复制 + fork 元数据 + 工作区零操作")


def test_fork_event_prefix_and_target_resolution_order():
    """event fork cut-before；存在→可见→安全；tool/residual/control 拒绝。"""
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.session_branch import (
        BranchTargetError,
    )

    work = tempfile.mkdtemp(prefix="branch_event_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        _seed(ctx, 2)
        events = [dict(ev) if isinstance(ev, dict) else ev
                  for ev in ctx.context.event_journal.iter_events()]
        user2 = _user(events, 1)
        # 目标 user2 本身被排除：新分支只到 user2 之前的边界。
        result = cmd_sessions_fork(ctx, ["event", user2.event_id])
        assert result.ok, (result, "\n".join(out))
        new_events = [dict(ev) if isinstance(ev, dict) else ev
                      for ev in ctx.context.event_journal.iter_events()]
        seqs = [int(e["seq"]) for e in new_events]
        user2_seq = next(int(e["seq"]) for e in events
                         if e["event_id"] == user2.event_id)
        assert max(seqs) < user2_seq, seqs
        assert user2.event_id not in {e["event_id"] for e in new_events}
        assert not any(str(e["event_id"]).startswith("evt-")
                       and int(e["seq"]) >= user2_seq
                       for e in new_events)
        # 新 Context 不包含 u1/a1 之后的内容。
        rendered = turn_dicts(DisplayProjector.project(ctx.context.events))
        assert all("u1" not in (m.get("content") or "") for m in rendered), rendered

        # assistant 不是独立回滚坐标：fork event 必须 fail-visible。
        ctx2 = _ctx(tempfile.mkdtemp(prefix="branch_asst_"))
        try:
            _emit(ctx2)
            _seed(ctx2, 1)
            evs = [dict(e) if isinstance(e, dict) else e
                   for e in ctx2.context.event_journal.iter_events()]
            asst = [r for r in _visible(evs)
                    if r.kind == "turn" and r.role == "assistant"][0]
            res = cmd_sessions_fork(ctx2, ["event", asst.event_id])
            assert (res.status, res.code) == (
                "user_error", "target_not_user_turn"), res
            assert res.code != "target_not_safe", "不得再走旧安全切点分支"
        finally:
            import shutil as _sh
            _sh.rmtree(ctx2.work_dir if hasattr(ctx2, "work_dir") else ".",
                       ignore_errors=True)

        # 不存在 → target_not_found
        ctx3 = _ctx(tempfile.mkdtemp(prefix="branch_err_"))
        try:
            _emit(ctx3)
            _seed(ctx3, 1)
            res = cmd_sessions_fork(ctx3, ["event", "evt-does-not-exist"])
            assert (res.status, res.code, res.exit_code) == (
                "user_error", "target_not_found", 2), res

            # tool result / residual assistant / control / epoch → not_safe
            ctx3.context.add_user("tool-turn")
            ctx3.context.add_assistant(Turn(
                role="assistant", parts=[Part(
                    type="tool_call", tool_call_id="c1", tool_name="file_write",
                    tool_arguments={"path": "x", "content": "y"})]))
            ctx3.context.add_tool_result("c1", "file_write", "ok")
            ctx3.context.flush_event_journal()
            evs3 = [dict(e) if isinstance(e, dict) else e
                    for e in ctx3.context.event_journal.iter_events()]
            tool = [r for r in _visible(evs3) if r.role == "tool"][-1]
            def _residual(rec):
                turn = (rec.payload or {}).get("turn") or {}
                return any((p or {}).get("type") == "tool_call"
                           for p in (turn.get("parts") or []))

            residual = [r for r in _visible(evs3)
                        if r.kind == "turn" and r.role == "assistant"
                        and _residual(r)][-1]
            for rid in (tool.event_id, residual.event_id):
                res = cmd_sessions_fork(ctx3, ["event", rid])
                assert (res.status, res.code) == (
                    "user_error", "target_not_user_turn"), (rid, res)
            epoch = next(e for e in evs3 if e["kind"] == "epoch")
            ctrl = ctx3.context.append_control("sys_command", {"name": "/help"})
            res = cmd_sessions_fork(ctx3, ["event", ctrl.event_id])
            assert (res.status, res.code) == (
                "user_error", "target_not_user_turn"), res
            res = cmd_sessions_fork(ctx3, ["event", epoch["event_id"]])
            assert (res.status, res.code) == (
                "user_error", "target_not_user_turn"), res

            # 隐藏（分支切点之后）→ target_not_visible
            from deeparche.product.orch.session_branch import (
                SessionBranchService,
            )
            svc = SessionBranchService(ctx3)
            u0 = _user(evs3, 0)
            plan = svc.plan_revert_event(ctx3.current_session_id,
                                         u0.event_id, "context")
            svc.commit_revert(plan)
            res = cmd_sessions_fork(ctx3, ["event", u0.event_id])
            assert (res.status, res.code) == (
                "user_error", "target_not_visible"), (res, res.code)
        finally:
            import shutil as _sh
            _sh.rmtree(ctx3.work_dir if hasattr(ctx3, "work_dir") else ".",
                       ignore_errors=True)
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event fork cut-before + target exists/visible/safe + control 拒绝")


def test_revert_event_cut_before_and_undo_roundtrip():
    """revert event：目标及后隐藏；undo 恢复；空栈 no-op；plan stale 拒绝。"""
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.product.orch.session_branch import (
        BranchPlanStale,
        SessionBranchService,
    )

    work = tempfile.mkdtemp(prefix="branch_rev_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        _seed(ctx, 2)
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        u1 = _user(events, 1)
        # 旧顺序（目标在 scope 前）fail-visible，且不改状态
        old = cmd_sessions_revert(ctx, f"event {u1.event_id} context")
        assert not old.ok, old
        assert any("scope 必须显式" in x for x in out), out
        res = cmd_sessions_revert(ctx, f"context event {u1.event_id}")
        assert res.ok, (res, "\n".join(out))
        assert u1.event_id not in {r.event_id for r in _visible(
            ctx.context.events)}
        stack = ctx.session.checkpoint.get("revert_stack") or []
        assert len(stack) == 1 and stack[0]["scope"] == "context-only"
        assert ctx.context.turns, "首轮之前的空视图外，u1 前的记录仍可见"
        out.clear()
        res = cmd_sessions_revert(ctx, "undo")
        assert res.ok, (res, out)
        assert u1.event_id in {r.event_id for r in _visible(ctx.context.events)}
        assert not (ctx.session.checkpoint.get("revert_stack") or [])

        # 空栈：performed=False / no-op（不写 branch/不压栈）
        svc = SessionBranchService(ctx)
        empty = svc.undo_revert(ctx.current_session_id, 1)
        assert empty.performed is False and empty.undo_depth == 0

        # plan stale：plan 后新增事件 → commit 拒绝（不执行半回退）
        evs2 = [dict(e) if isinstance(e, dict) else e
                for e in ctx.context.event_journal.iter_events()]
        u2 = _user(evs2, 1)
        svc2 = SessionBranchService(ctx)
        plan = svc2.plan_revert_event(ctx.current_session_id,
                                      u2.event_id, "context")
        ctx.context.add_user("stale")
        ctx.context.flush_event_journal()
        try:
            svc2.commit_revert(plan)
        except BranchPlanStale as exc:
            assert exc.code == "stale_view_epoch"
        else:
            raise AssertionError("plan 后新增事件必须 stale")
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ revert event cut-before + undo roundtrip + 空栈 no-op + stale plan")


def test_revert_files_scope_and_undo_restore_files():
    """files-only / both 走 SnapshotRepo + revert_stack；undo 恢复文件。"""
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.product.orch.revert import record_turn_snapshot

    work = tempfile.mkdtemp(prefix="branch_files_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        repo = ctx.components.checkpoint
        ctx.session.checkpoint = {"baseline": repo.baseline()}
        ctx.context.add_user("改文件")
        ctx.context.add_assistant(Turn(
            role="assistant", parts=[Part(
                type="tool_call", tool_call_id="c1",
                tool_name="file_write",
                tool_arguments={"path": "f.txt", "content": "v1"})]))
        ctx.context.add_tool_result("c1", "file_write", "ok")
        ctx.context.flush_event_journal()
        ctx.messages_log[:] = turn_dicts(
            DisplayProjector.project(ctx.context.events))
        f = Path(work) / "f.txt"
        f.write_text("v1", encoding="utf-8")
        record_turn_snapshot(ctx.session.checkpoint, ctx.components,
                             ctx.context.events[-1].seq)
        f.write_text("v2", encoding="utf-8")
        res = cmd_sessions_revert(ctx, "files turn 1")
        assert res.ok, (res, "\n".join(out))
        assert not f.exists(), "snapshot 中不存在的文件应被删除"
        assert ctx.context.turns, "files-only 不得改对话"
        stack = ctx.session.checkpoint.get("revert_stack") or []
        assert len(stack) == 1 and stack[0]["hash"]
        out.clear()
        res = cmd_sessions_revert(ctx, "undo")
        assert res.ok, (res, out)
        assert f.read_text(encoding="utf-8") == "v2", "undo 应恢复文件"
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ files-only 走 SnapshotRepo + revert_stack；undo 恢复文件")


def test_fork_failure_rolls_back_new_session():
    """fork 提交失败：旧会话/旧 journal 不变，新会话产物回滚。"""
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_fail_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        old_sid = ctx.current_session_id
        if not callable(getattr(ctx.session_mgr, "delete", None)):
            ctx.session_mgr.delete = ctx.session_mgr._store.delete
        before = {m.session_id for m in ctx.session_mgr.list_sessions()}
        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_head(old_sid)

        def _boom(**_kwargs):
            raise RuntimeError("inject install failure")

        svc._install_forked_context = _boom
        try:
            svc.commit_fork(plan)
        except RuntimeError as exc:
            assert "inject install failure" in str(exc)
        else:
            raise AssertionError("注入失败必须抛出")
        assert ctx.current_session_id == old_sid
        after = {m.session_id for m in ctx.session_mgr.list_sessions()}
        assert after == before, (before, after)
        # 旧 journal 仍可写（未被误关闭）。
        ctx.context.add_user("after-failure")
        ctx.context.flush_event_journal()
        assert any(e.kind == "turn" for e in ctx.context.events)
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ fork 失败回滚：旧会话不变 / 新会话产物不残留 / 旧 journal 可写")


def test_fork_clones_cost_metadata_usage_ledger_and_resume_cost_data():
    """fork 完整复制父成本/name/created_at/usage_ledger（不再 branch_only）。"""
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_cost_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        events = _seed(ctx, 2)
        # ledger 绑定真实事件：head fork 必须完整复制，不得以 {} 覆盖。
        ledger_eid = events[-1]["event_id"]
        ctx.context.import_usage({
            ledger_eid: {"total": Usage(
                input_tokens=321, output_tokens=32).to_dict()}})
        ctx.cost_tracker = CostTracker()
        ctx.cost_tracker.add(Usage(input_tokens=1000, output_tokens=100))
        save_session(ctx, name="父会话")
        parent_meta = next(m for m in ctx.session_mgr.list_sessions()
                           if m.session_id == ctx.current_session_id)
        parent_usage = ctx.context.export_usage()
        assert int(ctx.cost_tracker.to_dict()["total"]["input_tokens"]) == 1000
        old_sid = ctx.current_session_id
        res = cmd_sessions_fork(ctx, [])
        assert res.ok, res
        assert int(ctx.cost_tracker.to_dict()["total"]["input_tokens"]) == 1000, \
            "fork 不得清零父 tracker——新会话 own 成本 = fork 时父累计"
        new_sid = ctx.current_session_id
        loaded = ctx.session_mgr.load_window(new_sid)
        assert loaded is not None
        assert int((loaded.get("cost_data") or {}).get(
            "total", {}).get("input_tokens") or 0) == 1000, loaded["cost_data"]
        assert (loaded.get("checkpoint") or {}).get("usage_ledger") == \
            parent_usage, "head fork 必须完整复制 usage_ledger"
        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == new_sid)
        assert meta.name == "父会话", meta
        assert abs(float(meta.created_at) - float(parent_meta.created_at)) < 1e-6
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.cost_policy == "own"
        assert info.fork_parent_session_id == old_sid
        # 父索引成本不变。
        parent_loaded = ctx.session_mgr.load_window(old_sid)
        assert int((parent_loaded.get("cost_data") or {}).get(
            "total", {}).get("input_tokens") or 0) == 1000
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ fork 完整复制成本/name/created_at/usage_ledger（own 成本）")


def test_fork_event_prefix_cost_usage_checkpoint_and_metadata():
    """event fork = 物理 prefix：成本/usage/checkpoint 只保留 boundary 之前。"""
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.actions.session import cmd_sessions_fork

    work = tempfile.mkdtemp(prefix="branch_event_cost_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        ctx.context.add_user("u0")
        a0 = ctx.context.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text="a0")]),
            usage=Usage(input_tokens=100, output_tokens=10))
        ctx.context.add_user("u1")
        a1 = ctx.context.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text="a1")]),
            usage=Usage(input_tokens=200, output_tokens=20))
        ctx.context.flush_event_journal()
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        seq = {e["event_id"]: int(e["seq"]) for e in events}
        ctx.cost_tracker = CostTracker()
        ctx.cost_tracker.add(Usage(input_tokens=300, output_tokens=30))
        ctx.session.checkpoint["points"] = [
            {"label": "early", "hash": "h1", "seq": seq[a0.event_id],
             "event_id": a0.event_id},
            {"label": "late", "hash": "h2", "seq": seq[a1.event_id],
             "event_id": a1.event_id},
        ]
        ctx.session.checkpoint["turns"] = [
            {"seq": seq[a0.event_id], "hash": "h1", "files": []},
            {"seq": seq[a1.event_id], "hash": "h2", "files": []},
        ]
        save_session(ctx, name="父会话")
        parent_meta = next(m for m in ctx.session_mgr.list_sessions()
                           if m.session_id == ctx.current_session_id)
        old_sid = ctx.current_session_id
        users = [e for e in events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        res = cmd_sessions_fork(ctx, ["event", users[1]["event_id"]])
        assert res.ok, res
        assert any("事件前缀裁切至 seq" in x for x in out), out
        assert not any("完整复制" in x for x in out), out
        new_sid = ctx.current_session_id
        loaded = ctx.session_mgr.load_window(new_sid)
        assert loaded is not None
        total = (loaded.get("cost_data") or {}).get("total") or {}
        assert int(total.get("input_tokens") or 0) == 100, loaded["cost_data"]
        assert [p["label"] for p in loaded["checkpoint"]["points"]] == ["early"]
        assert [int(t["seq"]) for t in loaded["checkpoint"]["turns"]] == [
            seq[a0.event_id]]
        ledger = loaded["checkpoint"].get("usage_ledger") or {}
        assert set(ledger) == {a0.event_id}, ledger
        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == new_sid)
        assert meta.name == "父会话"
        assert abs(float(meta.created_at) - float(parent_meta.created_at)) < 1e-6
        parent = ctx.session_mgr.load_window(old_sid)
        assert int(((parent.get("cost_data") or {}).get(
            "total") or {}).get("input_tokens") or 0) == 300
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event fork：prefix 成本/usage_ledger/checkpoint/name/created_at")


def test_fork_event_empty_prefix_cost_zero_after_continue_and_reload():
    """空 prefix event fork：成本=0、无父 keepalive；继续/重载不从父累计。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_empty_cost_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1000.0)
        _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1001.0)
        _add_keepalive(tracker)
        save_session(ctx, name="父会话")
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        users = [e for e in events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        old_sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        result = svc.commit_fork(
            svc.plan_fork_event(old_sid, users[0]["event_id"]))
        new_sid = ctx.current_session_id
        assert result.inherited_cost == {}, result.inherited_cost
        assert result.branch_cost == {}, result.branch_cost

        loaded = ctx.session_mgr.load_window(new_sid)
        cost = loaded["cost_data"]
        assert int(cost["total"]["input_tokens"]) == 0, cost["total"]
        assert int(cost["total"]["output_tokens"]) == 0, cost["total"]
        assert list(cost.get("per_turn") or []) == []
        assert not (cost.get("structured") or {}).get("turn_costs")
        assert int(cost["keepalive"]["pings"]) == 0, cost["keepalive"]
        assert float(cost["keepalive"]["cost"]) == 0.0
        assert int(cost["last_ctx_input"]) == 0
        assert (cost.get("pricing") or {}).get("priced") is True, \
            "空 prefix 仍保留 pricing，不重建成本体系"
        assert ctx.cost_tracker.structured_turns == []
        assert ctx.cost_tracker.total_cost == 0.0
        assert ctx.cost_tracker.keepalive_pings == 0
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.inherited_cost == {} and info.branch_cost == {}, info

        # 继续一轮：累计只从新轮起算（父 300/30 + keepalive 不得回灌）。
        _priced_turn(ctx, ctx.cost_tracker, "u-new", Usage(
            input_tokens=100, output_tokens=10, calls=1), 1003.0)
        assert int(ctx.cost_tracker.total.input_tokens) == 100
        assert len(ctx.cost_tracker.structured_turns) == 1
        reloaded = ctx.session_mgr.load_window(new_sid)["cost_data"]
        assert int(reloaded["total"]["input_tokens"]) == 100
        assert len((reloaded.get("structured") or {}).get(
            "turn_costs") or []) == 1
        assert int(reloaded["keepalive"]["pings"]) == 0
        info2 = SessionBranchService(ctx).branch_info(new_sid)
        assert info2.inherited_cost == {}, info2.inherited_cost
        assert abs(info2.branch_cost.get("USD", 0.0)
                   - ctx.cost_tracker.total_cost) < 1e-12, info2.branch_cost

        parent = ctx.session_mgr.load_window(old_sid)["cost_data"]
        assert int(parent["total"]["input_tokens"]) == 1_000_000
        assert int(parent["keepalive"]["pings"]) == 1
        assert float(parent["keepalive"]["cost"]) == 0.25
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ 空 prefix event fork：零成本/无父 keepalive；继续/重载不泄漏")


def test_fork_event_user_only_prefix_cost_zero():
    """event prefix 只有 user（无 terminal assistant）：成本仍为 0。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_user_prefix_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        tracker.add(Usage(input_tokens=1_000_000, output_tokens=0, calls=1),
                    at=1000.0)
        _add_keepalive(tracker)
        ctx.context.add_user("u0-only")
        ctx.context.flush_event_journal()
        ctx.context.add_user("u1")
        ctx.context.flush_event_journal()
        save_session(ctx, name="父会话")
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        users = [e for e in events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        old_sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        result = svc.commit_fork(
            svc.plan_fork_event(old_sid, users[1]["event_id"]))
        new_sid = ctx.current_session_id
        assert result.inherited_cost == {}, result.inherited_cost
        assert result.branch_cost == {}, result.branch_cost
        loaded = ctx.session_mgr.load_window(new_sid)["cost_data"]
        assert int(loaded["total"]["input_tokens"]) == 0
        assert int(loaded["total"]["output_tokens"]) == 0
        assert not (loaded.get("structured") or {}).get("turn_costs")
        assert int(loaded["keepalive"]["pings"]) == 0
        assert int(loaded["last_ctx_input"]) == 0
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.inherited_cost == {} and info.branch_cost == {}, info
        parent = ctx.session_mgr.load_window(old_sid)["cost_data"]
        assert int(parent["total"]["input_tokens"]) == 1_000_000, \
            "父缓存成本不得被 fork 修改"
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event prefix 仅 user：零成本；父缓存不影响空前缀快照")


def test_fork_event_prefix_excludes_parent_keepalive():
    """event 非空 prefix：成本只含 prefix turn，不复制父 keepalive。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_event_ka_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1000.0)
        _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1001.0)
        _add_keepalive(tracker)
        save_session(ctx, name="父会话")
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        users = [e for e in events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        old_sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        result = svc.commit_fork(
            svc.plan_fork_event(old_sid, users[1]["event_id"]))
        new_sid = ctx.current_session_id
        assert result.inherited_cost == {"USD": 1.0}, result.inherited_cost
        assert result.branch_cost == {"USD": 1.0}, result.branch_cost
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.inherited_cost == {"USD": 1.0}, info.inherited_cost
        assert info.branch_cost == {"USD": 1.0}, info.branch_cost
        loaded = ctx.session_mgr.load_window(new_sid)["cost_data"]
        assert int(loaded["total"]["input_tokens"]) == 1_000_000
        assert int(loaded["total"]["output_tokens"]) == 0
        assert int(loaded["keepalive"]["pings"]) == 0, loaded["keepalive"]
        assert float(loaded["keepalive"]["cost"]) == 0.0
        assert int(loaded["last_ctx_input"]) == 0
        parent = ctx.session_mgr.load_window(old_sid)["cost_data"]
        assert int(parent["keepalive"]["pings"]) == 1, "父 keepalive 不得丢"
        assert float(parent["keepalive"]["cost"]) == 0.25
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event 非空 prefix：不带父 keepalive；父会话 keepalive 不变")


def test_fork_head_cost_and_keepalive_match_branch_info():
    """head fork：ForkResult/BranchInfo 总量一致，且含完整会话级 keepalive。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_head_cost_ka_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1000.0)
        _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1001.0)
        _add_keepalive(tracker)
        save_session(ctx, name="父会话")
        old_sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        result = svc.commit_fork(svc.plan_fork_head(old_sid))
        new_sid = ctx.current_session_id
        assert result.inherited_cost == {"USD": 3.25}, result.inherited_cost
        assert result.branch_cost == {"USD": 3.25}, result.branch_cost
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.inherited_cost == result.inherited_cost, (
            info.inherited_cost, result.inherited_cost)
        assert info.branch_cost == result.branch_cost, (
            info.branch_cost, result.branch_cost)
        loaded = ctx.session_mgr.load_window(new_sid)["cost_data"]
        assert int(loaded["keepalive"]["pings"]) == 1
        assert float(loaded["keepalive"]["cost"]) == 0.25
        parent = ctx.session_mgr.load_window(old_sid)["cost_data"]
        assert int(parent["total"]["input_tokens"]) == 1_000_000
        assert int(parent["keepalive"]["pings"]) == 1
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ head fork：ForkResult/BranchInfo 一致且含完整 keepalive")


def test_fork_event_prefix_cost_survives_continue_and_reload():
    """event 非空 prefix：继续一轮后重载仍含 prefix 成本（不丢/不越界）。"""
    from types import SimpleNamespace

    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.api.runtime import CostRuntime
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_event_reload_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1000.0)
        _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1001.0)
        _add_keepalive(tracker)
        save_session(ctx, name="父会话")
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        users = [e for e in events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        old_sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        result = svc.commit_fork(
            svc.plan_fork_event(old_sid, users[1]["event_id"]))
        new_sid = ctx.current_session_id
        assert result.inherited_cost == {"USD": 1.0}, result.inherited_cost
        assert result.branch_cost == {"USD": 1.0}, result.branch_cost

        # 继续一轮：live tracker = prefix + 新轮（target u1/a1 不进入）。
        _priced_turn(ctx, tracker, "u-new", Usage(
            input_tokens=100, output_tokens=10, calls=1), 1003.0)
        save_session(ctx)
        assert int(tracker.total.input_tokens) == 1_000_100
        assert int(tracker.total.output_tokens) == 10
        assert len(tracker.structured_turns) == 2

        # 重载：保留 prefix 成本与新轮，且不含 target 之后成本。
        loaded = ctx.session_mgr.load_window(new_sid)
        cost = loaded["cost_data"]
        assert int(cost["total"]["input_tokens"]) == 1_000_100, cost["total"]
        assert int(cost["total"]["output_tokens"]) == 10, cost["total"]
        assert int(cost["total"]["calls"]) == 2, cost["total"]
        assert len((cost.get("structured") or {}).get("turn_costs") or []) == 2
        assert len(cost.get("per_turn") or []) == 2
        assert int(cost["keepalive"]["pings"]) == 0, cost["keepalive"]
        # last_ctx_input 是新会话 own 轮次采样（100），不是父会话 1M。
        assert int(cost["last_ctx_input"]) == 100, cost["last_ctx_input"]
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.inherited_cost == {"USD": 1.0}, info.inherited_cost
        assert abs(info.branch_cost.get("USD", 0.0) - 1.00012) < 1e-9, \
            info.branch_cost

        # 展示/成本报告的完整事件源同样不得按 lineage from_seq 丢 prefix。
        raw = CostRuntime._full_events(SimpleNamespace(context=ctx.context))
        seqs = {int(e.get("seq") or 0) for e in raw}
        retained = {int(e["seq"]) for e in events
                    if int(e["seq"]) <= result.cursor}
        assert retained <= seqs, (retained, seqs)

        # 重载后的历史成本行不得因 fork 出现 UNVERIFIED。
        from deeparche.product.orch.actions.helpers import _cost_rows
        ctx.cost_tracker = CostTracker.from_dict(
            cost, pricing=tracker.pricing)
        msgs = turn_dicts(DisplayProjector.project(loaded["events"]))
        rows = _cost_rows(ctx, msgs)
        assert rows and len(rows) == 2, rows
        assert all("UNVERIFIED" not in value for value in rows.values()), rows

        parent = ctx.session_mgr.load_window(old_sid)["cost_data"]
        assert int(parent["total"]["input_tokens"]) == 1_000_000
        assert int(parent["total"]["output_tokens"]) == 1_000_000
        assert int(parent["keepalive"]["pings"]) == 1
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event 非空 prefix：继续一轮后重载保留 prefix 成本（无 target 后成本）")


def test_fork_head_deep_clone_reload_and_parent_unchanged():
    """head fork：events/messages/cost/usage/checkpoint/name/sidecar 深拷贝；
    继续对话后重载逐轮成本完整、无 UNVERIFIED；父会话深层不变。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import install_default_sidecars

    work = tempfile.mkdtemp(prefix="branch_head_deep_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        a0 = _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1000.0)
        a1 = _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1001.0)
        _add_keepalive(tracker)
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        seq = {e["event_id"]: int(e["seq"]) for e in events}
        ctx.session.checkpoint["points"] = [
            {"label": "early", "hash": "h1", "seq": seq[a0.event_id],
             "event_id": a0.event_id},
            {"label": "late", "hash": "h2", "seq": seq[a1.event_id],
             "event_id": a1.event_id},
        ]
        ctx.session.checkpoint["turns"] = [
            {"seq": seq[a0.event_id], "hash": "h1", "files": []},
            {"seq": seq[a1.event_id], "hash": "h2", "files": []},
        ]
        save_session(ctx, name="父会话")
        old_sid = ctx.current_session_id
        install_default_sidecars()
        sessions_dir = ctx.session_mgr.sessions_dir
        _write_sidecar_state(
            sessions_dir, old_sid, payload={"tasks": {"a": 1}})
        parent_events = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["events"])
        parent_cost = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["cost_data"])
        parent_checkpoint = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["checkpoint"])
        parent_messages = copy.deepcopy(ctx.messages_log)
        parent_meta = next(m for m in ctx.session_mgr.list_sessions()
                           if m.session_id == old_sid)
        old_state = Path(sessions_dir) / f"{old_sid}.state" / "todo.json"
        old_state_bytes = old_state.read_bytes()

        res = cmd_sessions_fork(ctx, [])
        assert res.ok, (res, "\n".join(out))
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        loaded = ctx.session_mgr.load_window(new_sid)
        assert loaded is not None

        # events/messages：完整物理复制（逐事件、逐消息深相等）。
        assert loaded["events"] == parent_events
        child_messages = turn_dicts(
            DisplayProjector.project(loaded["events"]))
        assert child_messages == parent_messages
        assert ctx.messages_log == parent_messages
        # cost/checkpoint：完整复制（usage_ledger 原样保留 step/elapsed）。
        assert loaded["cost_data"] == parent_cost, loaded["cost_data"]
        assert loaded["checkpoint"] == parent_checkpoint, (
            loaded["checkpoint"], parent_checkpoint)
        # name/created_at 复制。
        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == new_sid)
        assert meta.name == parent_meta.name == "父会话"
        assert abs(float(meta.created_at)
                   - float(parent_meta.created_at)) < 1e-6
        # sidecar 复制（字节一致；父状态保留）。
        new_state = Path(sessions_dir) / f"{new_sid}.state" / "todo.json"
        assert new_state.is_file()
        assert new_state.read_bytes() == old_state_bytes
        assert old_state.read_bytes() == old_state_bytes

        # head keepalive 完整；ForkResult/BranchInfo 口径一致。
        result = SessionBranchService(ctx).branch_info(new_sid)
        assert result.cost_policy == "own"
        assert result.inherited_cost == {"USD": 3.25}, result.inherited_cost
        assert result.branch_cost == {"USD": 3.25}, result.branch_cost
        assert int(loaded["cost_data"]["keepalive"]["pings"]) == 1
        assert float(loaded["cost_data"]["keepalive"]["cost"]) == 0.25

        # 父会话深层不变。
        parent_after = ctx.session_mgr.load_window(old_sid)
        assert parent_after["events"] == parent_events
        assert parent_after["cost_data"] == parent_cost
        assert parent_after["checkpoint"] == parent_checkpoint
        assert old_state.read_bytes() == old_state_bytes

        # 继续一轮：live tracker = 完整复制 + 新轮。
        _priced_turn(ctx, ctx.cost_tracker, "u-new", Usage(
            input_tokens=100, output_tokens=10, calls=1), 1003.0)
        assert int(ctx.cost_tracker.total.input_tokens) == 1_000_100
        assert int(ctx.cost_tracker.total.output_tokens) == 1_000_010
        assert len(ctx.cost_tracker.structured_turns) == 3
        save_session(ctx)

        # 重载：prefix + 新轮成本逐轮保留（keepalive 仍完整），无 UNVERIFIED。
        reloaded = ctx.session_mgr.load_window(new_sid)
        cost = reloaded["cost_data"]
        assert int(cost["total"]["input_tokens"]) == 1_000_100
        assert int(cost["total"]["output_tokens"]) == 1_000_010
        assert int(cost["total"]["calls"]) == 3
        assert len(cost["per_turn"]) == 3, cost["per_turn"]
        assert len((cost.get("structured") or {}).get(
            "turn_costs") or []) == 3
        assert int(cost["keepalive"]["pings"]) == 1
        assert int(cost["last_ctx_input"]) == 100
        from deeparche.product.orch.actions.helpers import _cost_rows
        ctx.cost_tracker = CostTracker.from_dict(
            cost, pricing=tracker.pricing)
        rows = _cost_rows(ctx, turn_dicts(
            DisplayProjector.project(reloaded["events"])))
        assert len(rows) == 3, rows
        assert all("UNVERIFIED" not in value for value in rows.values()), rows
        parent = ctx.session_mgr.load_window(old_sid)["cost_data"]
        assert int(parent["total"]["input_tokens"]) == 1_000_000
        assert int(parent["total"]["output_tokens"]) == 1_000_000
        assert int(parent["keepalive"]["pings"]) == 1
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ head fork 深拷贝 + 重载逐轮成本 + 父会话不变")


def test_fork_event_prefix_exact_snapshot_and_sidecar():
    """event fork：prefix 事件/成本/checkpoint/usage 精确裁切；
    target 后不存在；sidecar 按会话当前状态复制。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import install_default_sidecars

    work = tempfile.mkdtemp(prefix="branch_event_exact_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx.cost_tracker = tracker
        a0 = _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1000.0)
        a1 = _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1001.0)
        _add_keepalive(tracker)
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        seq = {e["event_id"]: int(e["seq"]) for e in events}
        ctx.session.checkpoint["points"] = [
            {"label": "early", "hash": "h1", "seq": seq[a0.event_id],
             "event_id": a0.event_id},
            {"label": "late", "hash": "h2", "seq": seq[a1.event_id],
             "event_id": a1.event_id},
        ]
        ctx.session.checkpoint["turns"] = [
            {"seq": seq[a0.event_id], "hash": "h1", "files": []},
            {"seq": seq[a1.event_id], "hash": "h2", "files": []},
        ]
        save_session(ctx, name="父会话")
        old_sid = ctx.current_session_id
        install_default_sidecars()
        sessions_dir = ctx.session_mgr.sessions_dir
        _write_sidecar_state(
            sessions_dir, old_sid, payload={"tasks": {"a": 1}})
        parent_events = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["events"])
        parent_cost = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["cost_data"])
        parent_checkpoint = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["checkpoint"])
        old_state = Path(sessions_dir) / f"{old_sid}.state" / "todo.json"
        users = [e for e in parent_events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        old_state_bytes = old_state.read_bytes()

        svc = SessionBranchService(ctx)
        result = svc.commit_fork(
            svc.plan_fork_event(old_sid, users[1]["event_id"]))
        new_sid = ctx.current_session_id
        loaded = ctx.session_mgr.load_window(new_sid)
        boundary = int(result.cursor)
        retained = [e for e in parent_events if int(e["seq"]) <= boundary]
        assert loaded["events"] == retained
        assert max(int(e["seq"]) for e in loaded["events"]) == boundary
        assert users[1]["event_id"] not in {
            e["event_id"] for e in loaded["events"]}
        assert int(users[1]["seq"]) > boundary

        cost = loaded["cost_data"]
        assert int(cost["total"]["input_tokens"]) == 1_000_000
        assert int(cost["total"]["output_tokens"]) == 0
        assert int(cost["total"]["calls"]) == 1
        assert len(cost["per_turn"]) == 1
        assert len((cost.get("structured") or {}).get("turn_costs") or []) == 1
        assert int(cost["keepalive"]["pings"]) == 0
        assert float(cost["keepalive"]["cost"]) == 0.0
        assert int(cost["last_ctx_input"]) == 0

        cp = loaded["checkpoint"]
        assert [p["label"] for p in cp["points"]] == ["early"]
        assert [int(t["seq"]) for t in cp["turns"]] == [seq[a0.event_id]]
        assert cp.get("revert_stack") == []
        expected_ledger = {
            a0.event_id: parent_checkpoint["usage_ledger"][a0.event_id]}
        assert cp["usage_ledger"] == expected_ledger, cp["usage_ledger"]
        for key, value in parent_checkpoint.items():
            if key in ("points", "turns", "revert_stack", "usage_ledger"):
                continue
            assert cp.get(key) == value, key

        new_state = Path(sessions_dir) / f"{new_sid}.state" / "todo.json"
        assert new_state.is_file(), "event fork 仍复制会话级 sidecar"
        assert new_state.read_bytes() == old_state.read_bytes()

        assert result.inherited_cost == {"USD": 1.0}, result.inherited_cost
        assert result.branch_cost == {"USD": 1.0}, result.branch_cost
        info = SessionBranchService(ctx).branch_info(new_sid)
        assert info.inherited_cost == result.inherited_cost
        assert info.branch_cost == result.branch_cost

        parent_after = ctx.session_mgr.load_window(old_sid)
        assert parent_after["events"] == parent_events
        assert parent_after["cost_data"] == parent_cost
        assert parent_after["checkpoint"] == parent_checkpoint
        assert old_state.read_bytes() == old_state_bytes
        assert a1.event_id in {
            e["event_id"] for e in parent_after["events"]}
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event fork 物理 prefix 精确裁切 + sidecar 当前状态复制")


def _write_task_child(store, sid: str, parent: str, status: str,
                      text: str) -> None:
    """在 store 下建一个可加载的 task 子会话（协议夹具）。"""
    from deeparche.core.context import ContextManager
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    journal = EventJournal(store.sessions_dir, sid)
    child_ctx = ContextManager("childsys")
    child_ctx.attach_event_journal(journal)
    child_ctx.ensure_epoch("childsys", [])
    child_ctx.add_user(text)
    child_ctx.add_assistant(Turn(
        role="assistant", parts=[Part(type="text", text=f"{text}-done")]))
    child_ctx.flush_event_journal()
    store.save_index(
        sid, name=text, system_prompt="childsys",
        system_spec=prompt_spec_dict("childsys"), cost_data={},
        checkpoint={"agent_type": "subagent", "parent": parent,
                    "root": parent, "lineage": [parent],
                    "status": status, "usage_ledger": {}},
        message_count=2, count_is_estimate=False)
    child_ctx.detach_event_journal()
    journal.close()


def test_fork_skips_inflight_task_children():
    """head fork：终止 task 子会话复制/remap；active/status in-flight 不复制。"""
    from deeparche.product.orch.actions.session import cmd_sessions_fork

    work = tempfile.mkdtemp(prefix="branch_task_inflight_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        old_sid = ctx.current_session_id
        ctx.context.add_user("use tasks")
        ctx.context.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="task",
            tool_arguments={"prompt": "x"})]))
        ctx.context.add_tool_result(
            "c1", "task", "<subagent_result status=\"ok\">done</subagent_result>")
        ctx.context.flush_event_journal()
        store = ctx.session_mgr._store
        for child, status in (
                ("child-ok", "ok"),
                ("child-live", "ok"),
                ("child-running", "running")):
            _write_task_child(store, child, old_sid, status, child)
            ctx.context.append_control("sys_subagent_result", {
                "session_id": child, "subagent_id": child, "status": status,
                "depth": 1, "usage": None, "cost": None}, critical=True)
        ctx.context.flush_event_journal()

        class _ActiveMgr:
            @staticmethod
            def list_active():
                return [{"subagent_id": "child-live"}]

        ctx.subagent_mgr = _ActiveMgr()
        before = {m.session_id for m in ctx.session_mgr.list_sessions()}
        res = cmd_sessions_fork(ctx, [])
        assert res.ok, res
        new_sid = ctx.current_session_id
        after = {m.session_id for m in ctx.session_mgr.list_sessions()}
        assert len(after - before) == 2, (before, after)

        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        payloads = [e["payload"] for e in events
                    if e["kind"] == "sys_subagent_result"]
        assert len(payloads) == 3, payloads
        assert str(payloads[0]["session_id"]) != "child-ok"
        assert payloads[0]["subagent_id"] == payloads[0]["session_id"]
        for payload, untouched in zip(
                payloads[1:], ("child-live", "child-running")):
            assert str(payload["session_id"]) == untouched
            assert str(payload["subagent_id"]) == untouched

        copied_sid = str(payloads[0]["session_id"])
        assert copied_sid.startswith(f"sub-{new_sid[:8]}-")
        copied = ctx.session_mgr.load_window(copied_sid)
        assert copied is not None
        cp = copied.get("checkpoint") or {}
        assert cp.get("parent") == new_sid
        assert cp.get("lineage") == [new_sid]
        # 旧子会话不变（in-flight 不继续）。
        for old_child, status in (("child-ok", "ok"),
                                  ("child-live", "ok"),
                                  ("child-running", "running")):
            loaded = ctx.session_mgr.load_window(old_child)
            assert (loaded.get("checkpoint") or {}).get("parent") == old_sid
            assert (loaded.get("checkpoint") or {}).get("status") == status
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ in-flight task 不复制；终止 task 复制/remap；旧子会话不变")


def test_fork_sidecar_failure_rolls_back_without_half_product():
    """sidecar strict 复制失败：host 回滚、旧 journal 可写、新产物不残留。"""
    import deeparche.product.orch.session_store as store_mod
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_sidecar_fail_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        old_sid = ctx.current_session_id
        before = {m.session_id for m in ctx.session_mgr.list_sessions()}
        old_events = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["events"])
        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_head(old_sid)
        orig = store_mod.fork_sidecars

        def _boom(*_args, **_kwargs):
            raise RuntimeError("inject sidecar copy failure")

        store_mod.fork_sidecars = _boom
        try:
            try:
                svc.commit_fork(plan)
            except RuntimeError as exc:
                assert "inject sidecar copy failure" in str(exc)
            else:
                raise AssertionError("sidecar 失败必须抛出")
        finally:
            store_mod.fork_sidecars = orig
        assert ctx.current_session_id == old_sid
        assert ctx.loop.context is ctx.context, "旧 loop/context 必须恢复"
        after = {m.session_id for m in ctx.session_mgr.list_sessions()}
        assert after == before, (before, after)
        assert ctx.session_mgr.load_window(old_sid)["events"] == old_events
        ctx.context.add_user("after-sidecar-failure")
        ctx.context.flush_event_journal()
        assert any(e.kind == "turn" for e in ctx.context.events)
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ sidecar 复制失败回滚：旧会话可写 / 无半成品")


def test_fork_event_rejects_half_closed_tool_call():
    """event fork prefix 存在未配对 tool_call ⇒ prefix_not_settled。"""
    from deeparche.product.orch.actions.session import cmd_sessions_fork

    work = tempfile.mkdtemp(prefix="branch_settled_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        ctx.context.add_user("u0")
        writer = ctx.context._writer
        writer.append("turn", {"turn": Turn(
            role="assistant", parts=[Part(
                type="tool_call", tool_call_id="c1", tool_name="x",
                tool_arguments={})]).to_dict()})
        u1 = writer.append("turn", {"turn": Turn(
            role="user", parts=[Part(type="text", text="u1")]).to_dict()})
        ctx.context.flush_event_journal()
        old_sid = ctx.current_session_id
        res = cmd_sessions_fork(ctx, ["event", u1.event_id])
        assert (res.status, res.code) == (
            "user_error", "prefix_not_settled"), res
        assert any("未配对工具调用" in x for x in out), out
        assert ctx.current_session_id == old_sid
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event fork 拒绝半闭合 tool_call（prefix_not_settled）")


def test_fork_copies_and_remaps_terminated_task_child():
    """终止 task 子会话复制到新 parent + 事件引用 remap；旧子会话不变。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    work = tempfile.mkdtemp(prefix="branch_task_child_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        old_sid = ctx.current_session_id
        child = "sub-s1-1"
        ctx.context.add_user("use task")
        ctx.context.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="task",
            tool_arguments={"prompt": "x"})]))
        ctx.context.add_tool_result(
            "c1", "task",
            f'<subagent_result status="ok" depth="1" '
            f'session="{child}">done</subagent_result>')
        ctx.context.flush_event_journal()
        store = ctx.session_mgr._store
        journal = EventJournal(store.sessions_dir, child)
        child_ctx = ContextManager("childsys")
        child_ctx.attach_event_journal(journal)
        child_ctx.ensure_epoch("childsys", [])
        child_ctx.add_user("child task")
        child_ctx.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="child done")]))
        child_ctx.flush_event_journal()
        store.save_index(
            child, name="child task", system_prompt="childsys",
            system_spec=prompt_spec_dict("childsys"), cost_data={},
            checkpoint={"agent_type": "subagent", "parent": old_sid,
                        "root": old_sid, "lineage": [old_sid],
                        "status": "ok", "usage_ledger": {}},
            message_count=2, count_is_estimate=False)
        child_ctx.detach_event_journal()
        journal.close()
        ctx.context.append_control("sys_subagent_result", {
            "session_id": child, "subagent_id": child, "status": "ok",
            "depth": 1, "usage": None, "cost": None}, critical=True)
        ctx.context.flush_event_journal()
        res = cmd_sessions_fork(ctx, [])
        assert res.ok, res
        new_sid = ctx.current_session_id
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        payload = next(e["payload"] for e in events
                       if e["kind"] == "sys_subagent_result")
        new_child = str(payload["session_id"])
        assert new_child != child and payload["subagent_id"] == new_child
        tool_text = next(p["tool_result"] for e in events
                         if e["kind"] == "turn"
                         for p in ((e["payload"].get("turn") or {})
                                   .get("parts") or [])
                         if p.get("type") == "tool_result")
        assert f'session="{new_child}"' in tool_text
        copied = ctx.session_mgr.load_window(new_child)
        assert copied is not None
        cp = copied.get("checkpoint") or {}
        assert cp.get("parent") == new_sid
        assert cp.get("lineage") == [new_sid]
        old = ctx.session_mgr.load_window(child)
        assert (old.get("checkpoint") or {}).get("parent") == old_sid
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ 终止 task 子会话复制/remap；旧子会话不变")


def test_pending_session_keeps_legacy_errors_and_old_commands_absent():
    """pending 空会话：fork=unavailable / revert=revert_failed（不是 target 错误）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.product.api.commands import register_commands
    from deeparche.product.orch.actions.base import CommandContext

    ctx = CommandContext(
        loop=AgentLoop(None, ContextManager("SYS"), ToolRegistry()),
        context=ContextManager("SYS"), session=type("S", (), {
            "checkpoint": {}, "session_id": "pending",
            "system_message": "SYS"})(),
        components=None, master_tools=ToolRegistry(), tools=ToolRegistry(),
        cost_tracker=None, session_mgr=None, current_session_id="pending",
        messages_log=[], pending_session=True)
    out = _emit(ctx)
    from deeparche.product.orch.actions.session import cmd_sessions
    res = cmd_sessions(ctx, "fork")
    assert (res.status, res.code) == ("user_error", "unavailable"), res
    out.clear()
    res = cmd_sessions(ctx, "revert both turn 1")
    assert (res.status, res.code) == ("user_error", "revert_failed"), (res, out)
    assert any("当前仅 0 轮" in x for x in out), out
    out.clear()
    res = cmd_sessions(ctx, "revert context event evt-x")
    assert (res.status, res.code) == ("user_error", "revert_failed"), res
    assert "target_not" not in (res.code or "")
    # 注册表零兼容：旧命令不存在，/sessions 是唯一命名空间。
    reg = ToolRegistry()
    register_commands(reg)
    assert reg.find_command("/fork") is None
    assert reg.find_command("/revert") is None
    assert reg.find_command("/sessions") is not None
    print("✅ pending 空会话保持 unavailable/revert_failed；旧命令已删除")


def test_api_revert_plan_commit_undo_and_info():
    """ProductRuntime API：plan→commit→undo→branch_info→fork 共用领域实现。"""
    import os

    from deeparche.tests.test_product_api import (
        _isolated_user_config, _make_workdir, FakeAdapter,
    )
    import deeparche.orch.providers as providers_mod

    orig = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            from deeparche.product.api import ProductRuntime
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(_make_workdir()),
                                sandbox_mode="passthrough", load_env=False)
            try:
                att = rt.attach("controller")
                rt.run("第一问")
                rt.run("第二问")
                records = [r for r in DisplayProjector.project(rt.context.events)
                           if r.visible]
                users = [r for r in records
                         if r.kind == "turn" and r.role == "user"]
                assistants = [r for r in records
                              if r.kind == "turn" and r.role == "assistant"]
                candidates = rt.command_candidates(
                    att.attachment_id, "/sessions revert context event ")
                values = [c["value"] for c in candidates["candidates"]]
                assert set(values) == {r.event_id for r in users}, values
                assert not ({r.event_id for r in assistants} & set(values))
                assert all("user" in c["label"]
                           for c in candidates["candidates"])
                plan = rt.revert_plan(att.attachment_id,
                                      event_id=users[-1].event_id,
                                      scope="context")
                assert plan.view_epoch == 0
                assert plan.target_user_event_id == users[-1].event_id
                assert plan.target_event_id != plan.target_user_event_id
                result = rt.revert_commit(att.attachment_id, plan.plan_id)
                assert result.view_epoch == 1
                info = rt.branch_info(att.attachment_id)
                assert info.revert_depth == 1 and not info.is_fork
                assert info.target_user_event_id == users[-1].event_id
                undone = rt.revert_undo(att.attachment_id, "all")
                assert undone.performed and undone.undo_depth == 0
                empty = rt.revert_undo(att.attachment_id, "all")
                assert empty.performed is False
                # observer 不得写；busy 拒绝；stale plan 拒绝。
                from deeparche.product.api.display import PermissionDenied
                from deeparche.orch.session_lock import SessionBusy
                from deeparche.product.api.display import StaleGeneration
                obs = rt.attach("observer")
                for call in (
                        lambda: rt.fork_session(obs.attachment_id),
                        lambda: rt.revert_plan(obs.attachment_id,
                                               turn=1, scope="context")):
                    try:
                        call()
                    except PermissionDenied:
                        pass
                    else:
                        raise AssertionError("observer attachment 必须拒绝写")
                records = [r for r in DisplayProjector.project(rt.context.events)
                           if r.visible]
                users = [r for r in records
                         if r.kind == "turn" and r.role == "user"]
                plan2 = rt.revert_plan(att.attachment_id,
                                       event_id=users[-1].event_id,
                                       scope="context")
                saved_inflight = rt.input_queue._inflight
                rt.input_queue._inflight = type("I", (), {
                    "item_id": "sim-busy"})()
                try:
                    try:
                        rt.revert_commit(att.attachment_id, plan2.plan_id)
                    except SessionBusy:
                        pass
                    else:
                        raise AssertionError("busy 会话必须拒绝 plan/commit")
                finally:
                    rt.input_queue._inflight = saved_inflight
                rt.run("第三问")
                try:
                    rt.revert_commit(att.attachment_id, plan2.plan_id)
                except StaleGeneration as exc:
                    assert "stale_view_epoch" in str(exc)
                else:
                    raise AssertionError("plan 后新增回合必须 stale")
                forked = rt.fork_session(att.attachment_id)
                assert forked.new_session_id != info.session_id
                assert forked.new_attachment_id
                finfo = rt.branch_info(forked.new_attachment_id)
                assert finfo.is_fork and finfo.cost_policy == "own"
            finally:
                rt.close()
    finally:
        providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)
    print("✅ ProductRuntime API：plan/commit/undo/branch_info/fork 同源")


def test_api_event_fork_targets_include_inherited_prefix_user_turns():
    """API 端到端：forked 会话 event_targets/候选包含继承 prefix user turn；
    target 不进入；候选可用于再次 fork（物理克隆语义）。"""
    from deeparche.tests.test_product_api import (
        _isolated_user_config, _make_workdir, FakeAdapter,
    )
    import deeparche.orch.providers as providers_mod

    orig = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            from deeparche.product.api import ProductRuntime
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(_make_workdir()),
                                sandbox_mode="passthrough", load_env=False)
            try:
                att = rt.attach("controller")
                rt.run("第一问")
                rt.run("第二问")
                records = [r for r in DisplayProjector.project(rt.context.events)
                           if r.visible]
                users = [r for r in records
                         if r.kind == "turn" and r.role == "user"]
                assert len(users) >= 2, users
                forked = rt.fork_session(
                    att.attachment_id, event_id=users[1].event_id)
                assert forked.new_attachment_id
                rows = rt.event_targets(limit=0)["rows"]
                values = [row[0] for row in rows]
                assert values == [users[0].event_id], values
                assert users[1].event_id not in values
                for text in ("/sessions fork event ",
                             "/sessions revert both event "):
                    candidates = rt.command_candidates(
                        forked.new_attachment_id, text)
                    cvals = [c["value"] for c in candidates["candidates"]]
                    assert cvals == [users[0].event_id], (text, cvals)
                # 候选可用：再次 fork event 到继承前缀首轮 ⇒ 空前缀会话，
                # 不把父会话 target 或后续 user turn 带入。
                forked2 = rt.fork_session(
                    forked.new_attachment_id, event_id=users[0].event_id)
                assert forked2.new_session_id != forked.new_session_id
                assert rt.event_targets(limit=0)["rows"] == []
            finally:
                rt.close()
    finally:
        providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)
    print("✅ API forked 会话 event_targets/候选含继承 prefix user turn")


def test_user_only_event_target_and_sys_branch_selected_fields():
    """event target 只接受 user；sys_branch 同时写 boundary 与 selected user。"""
    from deeparche.core.event_window import BranchMarker
    from deeparche.product.orch.session_branch import (
        BranchTargetNotUserTurn,
        SessionBranchService,
    )

    def _seq(events, event_id):
        return next(int(e["seq"]) for e in events
                    if e["event_id"] == event_id)

    for scope in ("context", "both", "files"):
        work = tempfile.mkdtemp(prefix=f"branch_user_{scope}_")
        try:
            ctx = _ctx(work)
            _emit(ctx)
            _seed(ctx, 2)
            events = [dict(e) if isinstance(e, dict) else e
                      for e in ctx.context.event_journal.iter_events()]
            records = [r for r in _visible(events)
                       if r.kind == "turn"]
            users = [r for r in records if r.role == "user"]
            target = users[-1]
            idx = next(i for i, r in enumerate(records)
                       if r.event_id == target.event_id)
            boundary = records[idx - 1]
            svc = SessionBranchService(ctx)
            try:
                svc.resolve_event(ctx.current_session_id, boundary.event_id)
            except BranchTargetNotUserTurn as exc:
                assert exc.code == "target_not_user_turn"
            else:
                raise AssertionError(
                    "assistant target 必须 target_not_user_turn")
            plan = svc.plan_revert_event(
                ctx.current_session_id, target.event_id, scope)
            assert plan.cut.target_event_id == boundary.event_id
            assert plan.cut.target_seq == _seq(events, boundary.event_id)
            assert plan.cut.target_user_event_id == target.event_id
            assert plan.cut.target_user_seq == _seq(events, target.event_id)
            assert plan.cut.boundary_event_id == boundary.event_id
            if scope in ("context", "both"):
                result = svc.commit_revert(plan)
                assert result.messages_discarded > 0
                visible_ids = {r.event_id for r in _visible(ctx.context.events)}
                assert target.event_id not in visible_ids
                assert boundary.event_id in visible_ids
                ctx.context.flush_event_journal()
                branches = [e for e in ctx.context.event_journal.iter_events()
                            if e.get("kind") == "sys_branch"]
                payload = branches[-1]["payload"]
                marker = BranchMarker.from_dict(payload)
                assert marker.target_event_id == boundary.event_id
                assert marker.target_seq == _seq(events, boundary.event_id)
                assert marker.target_user_event_id == target.event_id
                assert marker.target_user_seq == _seq(events, target.event_id)
        finally:
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)

    # turn target：同一 user-only 语义 + selected user 持久化。
    work = tempfile.mkdtemp(prefix="branch_user_turn_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        records = [r for r in _visible(events) if r.kind == "turn"]
        users = [r for r in records if r.role == "user"]
        target = users[-1]
        idx = next(i for i, r in enumerate(records)
                   if r.event_id == target.event_id)
        boundary = records[idx - 1]
        svc = SessionBranchService(ctx)
        plan = svc.plan_revert_turn(ctx.current_session_id, 1, "context")
        assert plan.cut.target_user_event_id == target.event_id
        assert plan.cut.target_user_seq == _seq(events, target.event_id)
        assert plan.cut.target_event_id == boundary.event_id
        svc.commit_revert(plan)
        groups = [e for e in ctx.context.event_journal.iter_events()
                  if e.get("kind") == "sys_branch"]
        payload = groups[-1]["payload"]
        assert payload["target_user_event_id"] == users[-1].event_id
        assert payload["target_user_seq"] == _seq(events, users[-1].event_id)
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ user-only event/turn target + sys_branch boundary/selected 双字段")


def test_checkpoint_keeps_savepoint_semantics():
    """checkpoint 保持保存点：独立目标、文件格式不变、不伪造 selected user。"""
    from deeparche.product.orch.actions.revert import cmd_sessions_revert

    work = tempfile.mkdtemp(prefix="branch_cp_")
    try:
        ctx = _ctx(work)
        out = _emit(ctx)
        _seed(ctx, 1)
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        visible = [r for r in _visible(events) if r.kind == "turn"]
        head = visible[-1]
        points = [{"label": "checkpoint-1", "hash": "H",
                   "seq": int(events[-1]["seq"]),
                   "event_id": head.event_id}]
        ctx.session.checkpoint["points"] = [dict(points[0])]
        _seed(ctx, 1)
        res = cmd_sessions_revert(ctx, "context checkpoint checkpoint-1")
        assert res.ok, (res, out)
        events2 = [dict(e) if isinstance(e, dict) else e
                   for e in ctx.context.event_journal.iter_events()]
        branches = [e for e in events2 if e.get("kind") == "sys_branch"]
        payload = branches[-1]["payload"]
        assert payload["target_user_event_id"] is None
        assert int(payload["target_user_seq"]) == 0
        visible_users = [r for r in _visible(ctx.context.events)
                         if r.kind == "turn" and r.role == "user"]
        assert len(visible_users) == 1, "checkpoint 仍按保存点边界回退"
        assert ctx.session.checkpoint.get("points") == points, \
            "checkpoint 文件格式/内容不得被 user-only 改造改写"
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ checkpoint 保存点语义不变（不伪造 selected user）")


def test_old_branch_without_user_fields_still_projects():
    """旧 sys_branch 缺 target_user_* 仍按 target_event_id 投影（不伪造）。"""
    from deeparche.core.event_window import BranchMarker

    work = tempfile.mkdtemp(prefix="branch_legacy_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        events = [dict(e) if isinstance(e, dict) else e
                  for e in ctx.context.event_journal.iter_events()]
        records = [r for r in _visible(events) if r.kind == "turn"]
        users = [r for r in records if r.role == "user"]
        target = users[-1]
        idx = next(i for i, r in enumerate(records)
                   if r.event_id == target.event_id)
        boundary = records[idx - 1]
        seq_by_id = {e["event_id"]: int(e["seq"]) for e in events}
        legacy_payload = {
            "branch_id": "branch-legacy",
            "target_event_id": boundary.event_id,
            "target_seq": seq_by_id[boundary.event_id],
            "source_window_id": None,
            "branch_head_event_id": None,
            "reason": "revert",
        }
        ctx.context.append_control("sys_branch", dict(legacy_payload),
                                   critical=True)
        marker = BranchMarker.from_dict(legacy_payload)
        assert marker.target_user_event_id is None
        assert marker.target_user_seq == 0
        visible_ids = {r.event_id for r in _visible(ctx.context.events)}
        assert target.event_id not in visible_ids
        assert boundary.event_id in visible_ids
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ 旧 branch（无 target_user_*）按 target_event_id 正常投影")


if __name__ == "__main__":
    tests = [
        test_fork_head_prefix_metadata_and_no_workspace_ops,
        test_fork_event_prefix_and_target_resolution_order,
        test_revert_event_cut_before_and_undo_roundtrip,
        test_revert_files_scope_and_undo_restore_files,
        test_fork_clones_cost_metadata_usage_ledger_and_resume_cost_data,
        test_fork_event_prefix_cost_usage_checkpoint_and_metadata,
        test_fork_event_empty_prefix_cost_zero_after_continue_and_reload,
        test_fork_event_user_only_prefix_cost_zero,
        test_fork_event_prefix_excludes_parent_keepalive,
        test_fork_head_cost_and_keepalive_match_branch_info,
        test_fork_event_prefix_cost_survives_continue_and_reload,
        test_fork_head_deep_clone_reload_and_parent_unchanged,
        test_fork_event_prefix_exact_snapshot_and_sidecar,
        test_fork_skips_inflight_task_children,
        test_fork_sidecar_failure_rolls_back_without_half_product,
        test_fork_event_rejects_half_closed_tool_call,
        test_fork_copies_and_remaps_terminated_task_child,
        test_fork_failure_rolls_back_new_session,
        test_pending_session_keeps_legacy_errors_and_old_commands_absent,
        test_api_revert_plan_commit_undo_and_info,
        test_api_event_fork_targets_include_inherited_prefix_user_turns,
        test_user_only_event_target_and_sys_branch_selected_fields,
        test_checkpoint_keeps_savepoint_semantics,
        test_old_branch_without_user_fields_still_projects,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"❌ {fn.__name__} 失败: {exc}")
            failed += 1
    print(f"\n会话时间线分支测试: {len(tests) - failed}/{len(tests)} 通过")
    raise SystemExit(1 if failed else 0)
