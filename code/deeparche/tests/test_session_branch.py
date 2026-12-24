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


def _ctx(work: str, *, with_snapshot: bool = True, store=None):
    from deeparche.tests.test_commands_side_effects import make_ctx
    ctx = make_ctx(work, confirm_result=True, with_snapshot=with_snapshot,
                   store=store)
    return ctx


def _emit(ctx) -> list[str]:
    out: list[str] = []
    ctx.emit = lambda text, level="info": out.append(text)
    return out


def _write_sidecar_state(sessions_dir, sid: str, name: str = "todo",
                         payload: dict | None = None) -> Path:
    """写一个会话级旁路产物（`<sid>/.state/<name>.json`）——sidecar 复制
    夹具。"""
    state_dir = Path(sessions_dir) / sid / ".state"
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
        msg_count = len(ctx.messages_log)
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
        # 新会话 ID 与中文括号之间有一个空格；ID 本身不变
        fork_line = next(x for x in out if "已分叉新会话" in x)
        assert fork_line.startswith(
            f"  已分叉新会话: {new_sid} （完整复制 "
            f"{msg_count} 条消息，原会话保留）"), fork_line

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
                    type="tool_call", tool_call_id="c1", tool_name="write",
                    tool_arguments={"path": "x", "content": "y"})]))
            ctx3.context.add_tool_result("c1", "write", "ok")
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
                tool_name="write",
                tool_arguments={"path": "f.txt", "content": "v1"})]))
        ctx.context.add_tool_result("c1", "write", "ok")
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
        old_state = Path(sessions_dir) / old_sid / ".state" / "todo.json"
        old_state_bytes = old_state.read_bytes()

        res = cmd_sessions_fork(ctx, [])
        assert res.ok, (res, "\n".join(out))
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        loaded = ctx.session_mgr.load_window(new_sid)
        assert loaded is not None

        # events/messages：事件完整物理复制；runtime messages_log 按目标
        # 正常 load_window 展示投影派生（F1：不再比较旧 full-prefix context）。
        assert loaded["events"] == parent_events
        child_messages = turn_dicts(
            DisplayProjector.project(loaded["events"]))
        assert child_messages == parent_messages
        from deeparche.product.orch.transcript_view import (
            messages_from_transcript,
        )
        expected_runtime_messages = messages_from_transcript(
            loaded["transcript"])
        assert ctx.messages_log == expected_runtime_messages
        assert [(m.get("role"), m.get("content"))
                for m in ctx.messages_log] == [
            (m.get("role"), m.get("content")) for m in parent_messages]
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
        new_state = Path(sessions_dir) / new_sid / ".state" / "todo.json"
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
        from deeparche.orch.session import FileSessionStore
        from deeparche.product.orch.paths import sessions_dir as _sdir
        ctx = _ctx(work, store=FileSessionStore(_sdir(work)))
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
        from deeparche.product.orch.input_attachment import (
            InputAttachmentService,
        )
        att_svc = InputAttachmentService(work)
        att = att_svc.attach(old_sid, "event-note.txt",
                             "text/plain", b"event-att-")
        src_att_path = Path(work) / att.workspace_relative_path
        src_att_meta_path = src_att_path.parent / ".input-attachment.json"
        src_att_meta_before = json.loads(
            src_att_meta_path.read_text(encoding="utf-8"))
        att_rel_in = src_att_path.relative_to(
            Path(sessions_dir) / old_sid).as_posix()
        parent_events = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["events"])
        parent_cost = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["cost_data"])
        parent_checkpoint = copy.deepcopy(
            ctx.session_mgr.load_window(old_sid)["checkpoint"])
        old_state = Path(sessions_dir) / old_sid / ".state" / "todo.json"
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

        new_state = Path(sessions_dir) / new_sid / ".state" / "todo.json"
        assert new_state.is_file(), "event fork 仍复制会话级 sidecar"
        assert new_state.read_bytes() == old_state.read_bytes()

        # F3：logical event fork 同样把 attachment metadata rebase 到新 sid。
        dst_att_path = Path(sessions_dir) / new_sid / att_rel_in
        assert dst_att_path.read_bytes() == b"event-att-"
        dst_att_meta = json.loads(
            (dst_att_path.parent / ".input-attachment.json")
            .read_text(encoding="utf-8"))
        assert dst_att_meta["session_id"] == new_sid, dst_att_meta
        assert (Path(work) / dst_att_meta["relative_path"]).resolve() == (
            dst_att_path.resolve()), dst_att_meta
        assert src_att_meta_path.is_file()
        assert json.loads(src_att_meta_path.read_text(encoding="utf-8")) == (
            src_att_meta_before), "源附件 metadata 不得被改写"
        bound = att_svc.start_turn(new_sid, "hi", [att.attachment_id])
        assert bound.attachments and bound.attachments[0].status == "bound"
        src_bound = att_svc.start_turn(old_sid, "old", [att.attachment_id])
        assert (src_bound.attachments
                and src_bound.attachments[0].status == "bound")
        assert src_att_path.read_bytes() == b"event-att-"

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


def test_fork_attachment_copy_failure_cleans_all_new_products():
    """附件已复制后 sidecar 失败：回滚附件 + 删新会话全部产物；旧会话完好。"""
    import deeparche.product.orch.session_store as store_mod
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_att_fail_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        old_sid = ctx.current_session_id
        sessions = Path(ctx.session_mgr.sessions_dir)
        old_state = _write_sidecar_state(
            sessions, old_sid, payload={"tasks": {"a": 1}})
        old_state_bytes = old_state.read_bytes()
        old_upload = (sessions / old_sid / "attachments" / "uploads"
                      / "att-old" / "data.bin")
        old_upload.parent.mkdir(parents=True, exist_ok=True)
        old_upload.write_bytes(b"old-attachment")
        before = {m.session_id for m in ctx.session_mgr.list_sessions()}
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
        after = {m.session_id for m in ctx.session_mgr.list_sessions()}
        assert after == before, (before, after)
        dirs = {p.name for p in sessions.iterdir() if p.is_dir()}
        assert dirs == {old_sid}, f"失败后新会话产物不得残留：{dirs}"
        assert old_state.read_bytes() == old_state_bytes
        assert old_upload.read_bytes() == b"old-attachment"
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ 附件复制后 sidecar 失败：附件回滚 + 新会话产物全清 + 旧会话完好")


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
        child_state = store.sessions_dir / child / ".state" / "todo.json"
        child_state.parent.mkdir(parents=True, exist_ok=True)
        child_state.write_text('{"data":{"tasks":{"c":1}}}', encoding="utf-8")
        child_upload = (store.sessions_dir / child / "attachments" / "uploads"
                        / "att-c" / "data.bin")
        child_upload.parent.mkdir(parents=True, exist_ok=True)
        child_upload.write_bytes(b"child-attachment")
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
        new_child_dir = store.sessions_dir / new_child
        assert (new_child_dir / ".state" / "todo.json").read_text(
            encoding="utf-8") == child_state.read_text(encoding="utf-8")
        assert (new_child_dir / "attachments" / "uploads" / "att-c"
                / "data.bin").read_bytes() == b"child-attachment"
        assert child_upload.is_file() and child_state.is_file()
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ 终止 task 子会话复制/remap（含 .state + uploads）；旧子会话不变")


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
                rows = rt.event_targets(limit=100)["rows"]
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
                assert rt.event_targets(limit=100)["rows"] == []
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


def test_fork_with_product_sqlite_store():
    """Phase 2：产品默认 SQLite 后端上的 head fork（事件/元数据/sidecar/uploads/目录发现）。"""
    import shutil

    from deeparche.orch.session_lock import SessionLease
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.input_attachment import InputAttachmentService
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = tempfile.mkdtemp(prefix="branch_sqlite_")
    other = tempfile.mkdtemp(prefix="branch_sqlite_other_")
    try:
        store = make_session_store(sessions_dir(work))
        ctx = _ctx(work, store=store)
        out = _emit(ctx)
        before = _seed(ctx, 2)
        old_sid = ctx.current_session_id
        save_session(ctx, name="SQLite 父会话")
        state = _write_sidecar_state(store.sessions_dir, old_sid,
                                     payload={"tasks": {"a": 1}})
        old_bytes = state.read_bytes()
        att_svc = InputAttachmentService(work)
        att = att_svc.attach(
            old_sid, "note.txt", "text/plain", b"fork-payload")
        att_src = Path(work) / att.workspace_relative_path
        att_rel = att_src.relative_to(sessions_dir(work) / old_sid).as_posix()
        src_att_lock = (sessions_dir(work) / old_sid / "attachments"
                        / "uploads" / ".input-attachment.lock")
        assert src_att_lock.is_file(), "夹具应生成附件锁"
        old_att_meta = json.loads(
            (att_src.parent / ".input-attachment.json")
            .read_text(encoding="utf-8"))
        lease = SessionLease.acquire(store.sessions_dir, "other-lock")
        try:
            lock_dir = store.sessions_dir / ".locks" / "other-lock"
            owner = lock_dir / "writer.json"
            lock_before = (owner.read_bytes(),
                           {p.name: p.stat().st_size
                            for p in lock_dir.iterdir() if p.is_file()})
            result = cmd_sessions_fork(ctx, [])
            lock_owner_after = owner.read_bytes()
            lock_files_after = {p.name: p.stat().st_size
                                for p in lock_dir.iterdir() if p.is_file()}
        finally:
            lease.release()
        assert result.ok, (result, out)
        new_sid = ctx.current_session_id
        assert new_sid and new_sid != old_sid
        assert lock_owner_after == lock_before[0], "fork 不得触碰既有 .locks"
        assert lock_files_after == lock_before[1]

        loaded = store.load_window(new_sid)
        assert loaded is not None
        try:
            assert [e["event_id"] for e in loaded["events"]] == [
                e["event_id"] for e in before], "SQLite fork 必须完整复制事件前缀"
        finally:
            loaded["event_archive"].close()
        meta = next(m for m in store.list_sessions()
                    if m.session_id == new_sid)
        assert meta.fork_parent_session_id == old_sid, meta
        assert meta.fork_root_session_id == old_sid, meta

        parent = store.load_window(old_sid)
        assert parent is not None
        try:
            assert [e["event_id"] for e in parent["events"]] == [
                e["event_id"] for e in before], "fork 是复制，父会话不变"
        finally:
            parent["event_archive"].close()

        fork_state = sessions_dir(work) / new_sid / ".state" / "todo.json"
        assert fork_state.is_file(), "sidecar 必须随 fork 复制"
        assert fork_state.read_bytes() == old_bytes
        fork_att = sessions_dir(work) / new_sid / att_rel
        assert fork_att.is_file(), "attachments/uploads 必须随 fork 复制"
        assert fork_att.read_bytes() == b"fork-payload"
        assert att_src.read_bytes() == b"fork-payload", "fork 是复制，父状态保留"
        assert not (sessions_dir(work) / new_sid / "attachments"
                    / "uploads" / ".input-attachment.lock").exists(), (
            "fork 不得复制附件锁文件")
        assert src_att_lock.is_file(), "源附件锁必须保留"
        # F3：物理 fork 的 attachment metadata 归属新会话，旧源不变。
        fork_meta = json.loads(
            (fork_att.parent / ".input-attachment.json")
            .read_text(encoding="utf-8"))
        assert fork_meta["session_id"] == new_sid, fork_meta
        assert (Path(work) / fork_meta["relative_path"]).resolve() == (
            fork_att.resolve()), fork_meta
        assert json.loads(
            (att_src.parent / ".input-attachment.json")
            .read_text(encoding="utf-8")) == old_att_meta
        bound = att_svc.start_turn(new_sid, "hi", [att.attachment_id])
        assert bound.attachments and bound.attachments[0].status == "bound"
        old_bound = att_svc.start_turn(old_sid, "old", [att.attachment_id])
        assert (old_bound.attachments
                and old_bound.attachments[0].status == "bound")

        # 目录自包含：手工移动会话目录到另一工作区后无需刷新即可发现/加载。
        # SQLite 需要先关闭活动可写 journal（Windows 文件句柄）。
        active = getattr(ctx.context, "event_journal", None)
        if active is not None:
            active.close()
        shutil.move(str(store.sessions_dir / new_sid),
                    str(Path(other) / new_sid))
        moved_store = make_session_store(other)
        assert [m.session_id for m in moved_store.list_sessions()] == [new_sid]
        moved_entries = {e.rel for e in moved_store.session_entries(new_sid)}
        assert f"{new_sid}/.state/todo.json" in moved_entries, moved_entries
        assert f"{new_sid}/{att_rel}" in moved_entries, moved_entries
        moved = moved_store.load_window(new_sid)
        assert moved is not None
        try:
            assert [e["event_id"] for e in moved["events"]] == [
                e["event_id"] for e in before]
        finally:
            moved["event_archive"].close()
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(other, ignore_errors=True)
    print("✅ SQLite 默认后端：head fork 完整复制 + .state/uploads + 目录移动自包含")


def test_fork_head_physical_runtime_normal_load_and_no_full_scan():
    """head 物理 fork：target runtime 按正常 load_window 语义；源不调全量 iter。"""
    from deeparche.core.tool_timing import project_tool_timings
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import make_session_store
    from deeparche.product.orch.transcript_view import messages_from_transcript

    class _GuardJournal:
        def __init__(self, inner):
            self._inner = inner
            self.kind_calls = 0

        def iter_events(self, *args, **kwargs):
            raise AssertionError(
                "head 物理 fork 不得对源调用全量 iter_events")

        def iter_events_by_kinds(self, *args, **kwargs):
            self.kind_calls += 1
            return self._inner.iter_events_by_kinds(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    work = tempfile.mkdtemp(prefix="branch_head_normal_")
    store = make_session_store(sessions_dir(work))
    try:
        ctx = _ctx(work, store=store)
        _emit(ctx)
        ctx.cost_tracker = CostTracker()
        ctx.cost_tracker.add(Usage(input_tokens=250, output_tokens=25))
        events = _seed(ctx, 3)
        ctx.context.import_usage({
            events[-1]["event_id"]: {
                "total": Usage(input_tokens=77, output_tokens=7).to_dict(),
            },
        })
        save_session(ctx, name="父会话")
        old_sid = ctx.current_session_id
        source_meta = next(m for m in store.list_sessions()
                           if m.session_id == old_sid)
        source_loaded = store.load_window(old_sid)
        source_events = copy.deepcopy(source_loaded["events"])
        if source_loaded.get("event_archive") is not None:
            source_loaded["event_archive"].close()
        parent_usage = copy.deepcopy(ctx.context.export_usage())
        parent_tracker = copy.deepcopy(ctx.cost_tracker.to_dict())

        real_journal = ctx.context.event_journal
        guard = _GuardJournal(real_journal)
        ctx.context.detach_event_journal()
        ctx.context.attach_event_journal(guard, sync=False)
        try:
            svc = SessionBranchService(ctx)
            plan = svc.plan_fork_head(old_sid)
            result = svc.commit_fork(plan)
        finally:
            if ctx.current_session_id == old_sid:
                ctx.context.detach_event_journal()
                real_journal.close()
        assert guard.kind_calls >= 1, "task refs 应走 kind 索引查询"
        new_sid = ctx.current_session_id
        assert new_sid != old_sid and result.new_session_id == new_sid
        assert ctx.loop is not None and ctx.context.event_journal is not None
        assert ctx.context.event_journal.session_id == new_sid
        assert ctx.messages_log is not None

        loaded = store.load_window(new_sid)
        assert loaded is not None
        try:
            assert loaded["events"] == source_events
            meta = next(m for m in store.list_sessions()
                        if m.session_id == new_sid)
            assert meta.message_count == source_meta.message_count, (
                meta.message_count, source_meta.message_count)
            assert (meta.count_is_estimate
                    == source_meta.count_is_estimate)
            assert meta.fork_parent_session_id == old_sid
            assert meta.fork_root_session_id == old_sid
            assert meta.forked_from_event_id == ""
            assert meta.forked_at_seq == plan.cut.target_seq
            assert meta.name == "父会话"
            # runtime 按正常 load_window 语义（非旧 full-prefix context）
            assert [ev.event_id for ev in ctx.context.events] == [
                e["event_id"] for e in loaded["events"]]
            timings = {
                t.call_id: t.duration_ms for t in project_tool_timings(
                    list(loaded["events"]))
            }
            assert ctx.messages_log == messages_from_transcript(
                loaded["transcript"], tool_timings=timings)
            assert ctx.session.checkpoint == loaded["checkpoint"]
            assert ctx.context.export_usage() == parent_usage
            assert ctx.cost_tracker.to_dict() == loaded["cost_data"]
            assert loaded["cost_data"] == parent_tracker
            # 目标可继续写事件并重载
            ctx.context.add_user("after-head-fork")
            ctx.context.flush_event_journal()
            reloaded = store.load_window(new_sid)
            assert reloaded is not None
            try:
                assert any(
                    e["kind"] == "turn"
                    and (e["payload"].get("turn") or {}).get("role") == "user"
                    and any(p.get("text") == "after-head-fork"
                            for p in (e["payload"].get("turn") or {})
                            .get("parts") or [])
                    for e in reloaded["events"])
            finally:
                if reloaded.get("event_archive") is not None:
                    reloaded["event_archive"].close()
            # 源会话不变
            parent_after = store.load_window(old_sid)
            try:
                assert parent_after["events"] == source_events
            finally:
                if parent_after.get("event_archive") is not None:
                    parent_after["event_archive"].close()
        finally:
            if loaded.get("event_archive") is not None:
                loaded["event_archive"].close()
    finally:
        try:
            active = ctx.context.event_journal
            if active is not None:
                ctx.context.detach_event_journal()
                active.close()
        except Exception:                               # noqa: BLE001
            pass
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ head 物理 fork：runtime 正常 load_window 派生 + 无全量 iter_events")


def test_fork_head_physical_failure_injection_cleans_all():
    """失败注入（entries/DB/child clone/finalize/context）：清理全部新产物。"""
    from unittest import mock

    import deeparche.product.orch.session_store as store_mod
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_head_fail_all_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 2)
        old_sid = ctx.current_session_id
        child = "sub-fail-child-1"
        _write_task_child(ctx.session_mgr._store, child, old_sid, "ok",
                          "child work")
        ctx.context.append_control("sys_subagent_result", {
            "session_id": child, "subagent_id": child, "status": "ok",
            "depth": 1, "usage": None, "cost": None}, critical=True)
        save_session(ctx, name="源")
        ctx.context.flush_event_journal()
        store = ctx.session_mgr
        fstore = store._store
        sdir = Path(store.sessions_dir)
        old_bytes = {e.rel: e.path.read_bytes()
                     for e in fstore.session_entries(old_sid)}
        child_bytes = {e.rel: e.path.read_bytes()
                       for e in fstore.session_entries(child)}
        before_sessions = {m.session_id for m in store.list_sessions()}

        def _assert_clean(label):
            assert ctx.current_session_id == old_sid, label
            assert {m.session_id for m in store.list_sessions()} == (
                before_sessions), label
            assert {e.rel: e.path.read_bytes()
                    for e in fstore.session_entries(old_sid)} == old_bytes, (
                label, "源会话产物被修改")
            assert {e.rel: e.path.read_bytes()
                    for e in fstore.session_entries(child)} == child_bytes, (
                label, "源 task 子会话产物被修改")
            assert not [p for p in sdir.iterdir()
                        if p.name.startswith(".staging-")], (
                label, "隐藏 staging 残留")
            allowed = {old_sid, child, ".locks"}
            assert {p.name for p in sdir.iterdir()} <= allowed, (
                label, {p.name for p in sdir.iterdir()})

        # 1) entries 复制失败
        with mock.patch.object(
                store_mod, "fork_session_state",
                side_effect=RuntimeError("inject entries")):
            try:
                svc = SessionBranchService(ctx)
                svc.commit_fork(svc.plan_fork_head(old_sid))
            except RuntimeError as exc:
                assert "inject entries" in str(exc), exc
            else:
                raise AssertionError("entries 注入失败未传播")
        _assert_clean("entries")
        # 2) clone 子会话失败（父 staging 已建）
        orig_clone = store.clone_session_storage
        calls = {"n": 0}

        def _flaky_clone(src, dst, *, through_seq=None):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("inject child clone")
            return orig_clone(src, dst, through_seq=through_seq)

        with mock.patch.object(store, "clone_session_storage",
                               side_effect=_flaky_clone):
            try:
                svc = SessionBranchService(ctx)
                svc.commit_fork(svc.plan_fork_head(old_sid))
            except RuntimeError as exc:
                assert "inject child clone" in str(exc), exc
            else:
                raise AssertionError("child clone 注入失败未传播")
        _assert_clean("child-clone")
        # 3) target 精确改写失败（平台 staging typed mutation 阶段）
        with mock.patch.object(
                store, "rewrite_staged_session",
                side_effect=RuntimeError("inject db rewrite")):
            try:
                svc = SessionBranchService(ctx)
                svc.commit_fork(svc.plan_fork_head(old_sid))
            except RuntimeError as exc:
                assert "inject db rewrite" in str(exc), exc
            else:
                raise AssertionError("db rewrite 注入失败未传播")
        _assert_clean("db-rewrite")
        # 4) 最终发布失败（子会话先发布成功也需一并清理）
        orig_finalize = store.finalize_cloned_session
        fin_calls = {"n": 0}

        def _flaky_finalize(staging_id, target_id):
            fin_calls["n"] += 1
            if fin_calls["n"] >= 2:
                raise RuntimeError("inject finalize")
            return orig_finalize(staging_id, target_id)

        with mock.patch.object(store, "finalize_cloned_session",
                               side_effect=_flaky_finalize):
            try:
                svc = SessionBranchService(ctx)
                svc.commit_fork(svc.plan_fork_head(old_sid))
            except RuntimeError as exc:
                assert "inject finalize" in str(exc), exc
            else:
                raise AssertionError("finalize 注入失败未传播")
        _assert_clean("finalize")
        # 5) 目标正常加载失败（finalize 之后）
        with mock.patch.object(
                store, "load_window",
                side_effect=RuntimeError("inject load target")):
            try:
                svc = SessionBranchService(ctx)
                svc.commit_fork(svc.plan_fork_head(old_sid))
            except RuntimeError as exc:
                assert "inject load target" in str(exc), exc
            else:
                raise AssertionError("load target 注入失败未传播")
        _assert_clean("load-target")
        # 旧 journal 仍可写
        ctx.context.add_user("after-failures")
        ctx.context.flush_event_journal()
        assert any(
            getattr(e, "kind", "") == "turn"
            and any(
                p.get("text") == "after-failures"
                for p in ((getattr(e, "payload", {}) or {})
                          .get("turn") or {}).get("parts") or [])
            for e in ctx.context.events)
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ head 物理 fork 注入失败：全部新产物清理 + 源不变")


def _cut_sig(cut):
    return (cut.to_dict(), tuple(dict(step) for step in cut.steps))


def _oracle_resolve(old, event_id):
    from deeparche.product.orch.session_branch import (
        BranchTargetNotUserTurn, BranchTargetNotVisible,
        BranchTargetNotFound)
    eid = str(event_id or "")
    if not eid:
        return ("err", BranchTargetNotFound)
    if old.seq_of(eid) is None:
        return ("err", BranchTargetNotFound)
    node = old.node(eid)
    if node is None:
        if not old.is_visible_event(eid):
            return ("err", BranchTargetNotVisible)
        return ("err", BranchTargetNotUserTurn)
    if not old.is_visible_node(node):
        return ("err", BranchTargetNotVisible)
    if (node.kind != "turn" or node.control or node.residual
            or node.role != "user"):
        return ("err", BranchTargetNotUserTurn)
    return ("ok", {
        "event_id": node.event_id, "seq": node.seq, "kind": node.kind,
        "role": node.role, "visible": True, "residual": node.residual,
        "safe_cut": True, "control": node.control})


def _expected_event_cut_plan(old, ctx, event_id):
    from deeparche.product.orch.session_branch import BranchTargetError
    kind, payload = _oracle_resolve(old, event_id)
    if kind == "err":
        return None, payload
    head = old.head()
    boundary = old.previous_visible(str(event_id))
    head_id = head.event_id if head is not None else None
    head_seq = head.seq if head is not None else 0
    boundary_id = boundary.event_id if boundary is not None else None
    boundary_seq = boundary.seq if boundary is not None else 0
    window = getattr(ctx.context, "context_window", None)
    source_id = str(window.window_id) if window is not None else None
    step = {
        "target_event_id": boundary_id, "target_seq": boundary_seq,
        "branch_head_event_id": head_id,
        "branch_head_seq": head_seq,
        "user_event_id": payload["event_id"],
        "user_seq": int(payload["seq"]),
    }
    cut = {
        "point": payload,
        "branch_head_event_id": head_id,
        "branch_head_seq": int(head_seq),
        "source_window_id": source_id,
        "target_seq": int(boundary_seq),
        "target_event_id": boundary_id,
        "target_user_event_id": payload["event_id"],
        "target_user_seq": int(payload["seq"]),
        "boundary_event_id": boundary_id,
        "boundary_seq": int(boundary_seq),
        "mode": "event", "count": 1,
        "target_desc": f"用户轮次 {payload['event_id']}",
        "restore_hash": None, "files": [],
        "messages": old.visible_after(boundary_seq),
    }
    return (cut, (step,)), None


def _assert_phase_matches_oracle(ctx, label: str) -> None:
    from deeparche.product.orch.revert import TimelineIndex
    from deeparche.product.orch.session_branch import (
        BranchTargetError, SessionBranchService)

    ctx.context.flush_event_journal()
    events = [dict(ev) if isinstance(ev, dict) else ev
              for ev in ctx.context.event_journal.iter_events()]
    old = TimelineIndex.from_events(events)
    svc = SessionBranchService(ctx)
    sid = ctx.current_session_id
    head = old.head()
    head_id = head.event_id if head is not None else None
    head_seq = head.seq if head is not None else 0
    window = getattr(ctx.context, "context_window", None)
    source_id = str(window.window_id) if window is not None else None

    # head plan + cut fields
    hp = svc.plan_fork_head(sid)
    assert hp.operation == "fork" and hp.cut.mode == "head", label
    assert hp.expected_view_epoch == old.view_epoch, label
    assert hp.expected_head_event_id == head_id, label
    assert hp.expected_max_seq == old.max_seq, label
    assert hp.metadata == {"head_event_id": head_id,
                           "head_seq": int(head_seq)}, label
    assert _cut_sig(hp.cut) == ({
        "point": None, "branch_head_event_id": head_id,
        "branch_head_seq": int(head_seq), "source_window_id": source_id,
        "target_seq": int(old.max_seq) + 1, "target_event_id": None,
        "target_user_event_id": None, "target_user_seq": 0,
        "boundary_event_id": None, "boundary_seq": 0,
        "mode": "head", "count": 0, "target_desc": "当前会话头",
        "restore_hash": None, "files": [], "messages": 0,
    }, ()), (label, _cut_sig(hp.cut))
    # T3：plan 持有 fence reservation；预览/诊断完成后必须 abort。
    svc.abort_branch_plan(hp)

    # 每个 event 的 resolve / event fork plan 与旧 TimelineIndex oracle 等价
    ids = [str(ev.get("event_id") or "") for ev in events]
    for eid in [*ids, "", "evt-missing-indexed"]:
        kind, expected = _oracle_resolve(old, eid)
        if kind == "ok":
            point = svc.resolve_event(sid, eid)
            assert point.to_dict() == expected, (label, eid, point, expected)
        else:
            try:
                svc.resolve_event(sid, eid)
            except expected:
                pass
            else:
                raise AssertionError(
                    f"{label}: resolve {eid!r} 应抛 {expected.__name__}")
        exp_cut_tuple, exp_err = _expected_event_cut_plan(old, ctx, eid)
        if exp_err is None:
            plan = svc.plan_fork_event(sid, eid)
            assert plan.expected_view_epoch == old.view_epoch, (label, eid)
            assert plan.expected_head_event_id == head_id, (label, eid)
            assert plan.expected_max_seq == old.max_seq, (label, eid)
            assert plan.metadata == {"head_event_id": head_id,
                                     "head_seq": int(head_seq)}, (label, eid)
            assert _cut_sig(plan.cut) == exp_cut_tuple, (
                label, eid, _cut_sig(plan.cut), exp_cut_tuple)
            svc.abort_branch_plan(plan)
        else:
            assert issubclass(exp_err, BranchTargetError)
            try:
                svc.plan_fork_event(sid, eid)
            except exp_err:
                pass
            else:
                raise AssertionError(
                    f"{label}: plan_fork_event {eid!r} 应抛 {exp_err.__name__}")

    # turn/checkpoint 目标解析等价
    for n in range(1, 6):
        try:
            targets = old.turn_targets(n)
        except ValueError as exc:
            try:
                svc.resolve_turn(sid, n)
            except ValueError as got:
                assert str(got) == str(exc), (label, n, str(got), str(exc))
            else:
                raise AssertionError(f"{label}: resolve_turn({n}) 未报错")
            continue
        final = targets[-1]
        user_id = final["user_event_id"]
        node = old.node(user_id)
        want_point = {
            "event_id": node.event_id, "seq": node.seq, "kind": node.kind,
            "role": node.role, "visible": old.is_visible_node(node),
            "residual": node.residual,
            "safe_cut": not node.control and not node.residual,
            "control": node.control}
        assert svc.resolve_turn(sid, n).to_dict() == want_point, (
            label, n, svc.resolve_turn(sid, n).to_dict(), want_point)

    points = []
    if events:
        first = events[0]
        user_ids = [ev["event_id"] for ev in events
                    if ev["kind"] in ("turn", "sys_recovery")
                    and ((ev.get("payload") or {}).get("turn") or {})
                    .get("role") == "user"]
        points = [
            {"label": "cp_first", "hash": "H1",
             "seq": int(first.get("seq") or 0),
             "event_id": str(first.get("event_id") or "")},
            {"label": "cp_missing_target", "hash": "H2",
             "seq": int(events[-1].get("seq") or 0),
             "event_id": "missing-point-target"},
        ]
        if user_ids:
            points.append({
                "label": "cp_user", "hash": "H3",
                "seq": int(old.seq_of(user_ids[0]) or 0),
                "event_id": user_ids[0]})
        if len(events) > 2:
            points.append({
                "label": "cp_seq_only", "hash": "H4",
                "seq": int(events[-2].get("seq") or 0), "event_id": ""})
    checkpoint = ctx.session.checkpoint
    saved_points = list(checkpoint.get("points") or [])
    checkpoint["points"] = list(points)
    try:
        for label_cp in [*(p["label"] for p in points), "cp_nope"]:
            try:
                want = old.checkpoint_target({"points": points}, label_cp)
            except KeyError:
                try:
                    svc.resolve_checkpoint(sid, label_cp)
                except KeyError:
                    pass
                else:
                    raise AssertionError(
                        f"{label}: resolve_checkpoint({label_cp}) 未抛 KeyError")
                continue
            resolved = svc._checkpoint_cut(label_cp)
            point = resolved.point
            node = old.node(want["target_event_id"]) \
                if want["target_event_id"] is not None else None
            if node is None and want["target_event_id"] is None:
                want_point = None
            else:
                assert node is not None
                want_point = {
                    "event_id": node.event_id, "seq": node.seq,
                    "kind": node.kind, "role": node.role,
                    "visible": old.is_visible_node(node),
                    "residual": node.residual,
                    "safe_cut": not node.control and not node.residual,
                    "control": node.control}
            got_point = point.to_dict() if point is not None else None
            assert got_point == want_point, (
                label, label_cp, got_point, want_point)
            assert (resolved.branch_head_event_id,
                    resolved.branch_head_seq) == (
                        want["head_event_id"], int(want["head_seq"]))
            assert (resolved.target_event_id, resolved.target_seq) == (
                want["target_event_id"], int(want["target_seq"]))
            assert resolved.messages == old.visible_after(
                want["target_seq"])
            # public revert preview 字段与 cut 同源
            plan = svc.plan_revert_checkpoint(sid, label_cp, "context")
            preview = svc.public_revert_plan(plan)
            assert preview.messages_discarded == resolved.messages
            assert preview.target_event_id == resolved.target_event_id
            assert preview.target_seq == resolved.target_seq
            assert preview.target_desc == resolved.target_desc
            svc.abort_branch_plan(plan)
    finally:
        checkpoint["points"] = saved_points

    # event revert preview（cut 字段/count/预览口径）
    for eid in ids:
        kind, payload = _oracle_resolve(old, eid)
        if kind != "ok":
            continue
        plan = svc.plan_revert_event(sid, eid, "context")
        preview = svc.public_revert_plan(plan)
        cut = plan.cut
        assert preview.messages_discarded == cut.messages == (
            old.visible_after(int(cut.boundary_seq))), (label, eid)
        assert preview.target_event_id == cut.boundary_event_id
        assert preview.target_seq == int(cut.boundary_seq)
        assert preview.target_user_event_id == eid
        assert preview.target_desc == f"用户轮次 {eid}"
        svc.abort_branch_plan(plan)


def test_fork_plan_indexed_oracle_equivalence_and_visibility_matrix():
    """索引化 fork 计划/边界/可见性与旧 TimelineIndex oracle 逐例等价。"""
    from deeparche.product.orch.revert import (
        IndexedTimeline, TimelineIndex)
    from deeparche.product.orch.session_branch import (
        BranchPlanStale, SessionBranchService)

    work = tempfile.mkdtemp(prefix="branch_idx_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        c = ctx.context

        def _turn(label: str):
            u = c.add_user(label)
            a = c.add_assistant(Turn(role="assistant", parts=[
                Part(type="text", text=f"a-{label}")]))
            return u, a

        ctrl = c.append_control
        u0, a0 = _turn("u0")
        u1, a1 = _turn("u1")
        ctrl("sys_command", {"name": "/x"}, critical=True)
        ctrl("sys_reclaim", {"target_event_ids": [u0.event_id],
                             "note": " [reclaimed]"}, critical=True)
        ctrl("sys_turn_meta", {"target_event_id": u0.event_id,
                               "duration_ms": 5}, critical=True)
        ctrl("sys_reset", {}, critical=True)
        u2, a2 = _turn("u2")
        u3, a3 = _turn("u3")
        u4, a4 = _turn("u4")
        ctrl("sys_notice", {"text": "notice", "kind": "system"},
             critical=True)
        ctrl("sys_recovery", {"turn": {
            "role": "user", "event_id": "rec-u",
            "parts": [{"type": "text", "text": "recovered"}]}},
            critical=True)
        ctrl("sys_branch", {"target_event_id": a2.event_id}, critical=True)
        u5, a5 = _turn("u5")
        _assert_phase_matches_oracle(ctx, "branch")

        # 连续隐藏目标：reset 隐藏 u0/u1，branch 隐藏 u3/u4/recovery
        svc = SessionBranchService(ctx)
        sid = ctx.current_session_id
        for hidden in (u0, u1, u3, u4):
            try:
                svc.resolve_event(sid, hidden.event_id)
            except Exception as exc:  # noqa: BLE001
                assert getattr(exc, "code", None) == "target_not_visible", (
                    hidden.event_id, exc)
            else:
                raise AssertionError(f"隐藏目标未拒绝: {hidden.event_id}")

        # revert 追加：覆盖 cut、隐藏 u7/a7、新增 u8
        u6, a6 = _turn("u6")
        u7, a7 = _turn("u7")
        ctrl("sys_revert", {"target_event_id": a6.event_id}, critical=True)
        u8, a8 = _turn("u8")
        _assert_phase_matches_oracle(ctx, "revert")

        # plan stale（fork head/event）——T3：plan 持有 fence，逐个 abort。
        hp = svc.plan_fork_head(sid)
        svc.abort_branch_plan(hp)
        ep = svc.plan_fork_event(sid, u8.event_id)
        c.add_user("stale-append")
        c.flush_event_journal()
        for plan in (hp, ep):
            try:
                svc._check_plan_fresh(plan)
            except BranchPlanStale as exc:
                assert exc.code == "stale_view_epoch"
            else:
                raise AssertionError("plan 后追加事件必须 stale")
        svc.abort_branch_plan(ep)

        # 空/单事件
        ctx2_work = tempfile.mkdtemp(prefix="branch_idx_single_")
        ctx2 = _ctx(ctx2_work)
        try:
            _emit(ctx2)
            _assert_phase_matches_oracle(ctx2, "single")
            epoch_id = ctx2.context.events[0].event_id
            try:
                SessionBranchService(ctx2).plan_fork_event(
                    ctx2.current_session_id, epoch_id)
            except Exception as exc:  # noqa: BLE001
                assert getattr(exc, "code", None) == "target_not_user_turn", (
                    exc)
            else:
                raise AssertionError("单事件 epoch 不应是可 fork target")
        finally:
            import shutil as _sh
            _sh.rmtree(ctx2_work, ignore_errors=True)

        # 空 journal 视图
        empty_j = ctx.session_mgr.open_journal("__empty_indexed__")
        try:
            old0 = TimelineIndex.from_events([])
            new0 = IndexedTimeline(empty_j)
            assert new0.view_epoch == old0.view_epoch == 0
            assert new0.max_seq == old0.max_seq == 0
            assert new0.head() is None and old0.head() is None
            assert new0.visible_after(0) == old0.visible_after(0) == 0
            for obj in (old0, new0):
                try:
                    obj.turn_targets(1)
                except ValueError as exc:
                    assert "当前仅 0 轮用户输入" in str(exc)
                else:
                    raise AssertionError("空视图 turn_targets 未报错")
        finally:
            empty_j.close()
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ fork plan indexed：oracle 等价 + reset/revert/branch/reclaim/"
          "turn_meta/empty/single/consecutive-hidden/stale")


def test_fork_plan_indexed_no_full_iter_events_and_bounded_cut_count():
    """fork plan/resolve 路径禁止全量 iter_events；cut.messages 走索引计数。"""
    from deeparche.product.orch.revert import TimelineIndex
    from deeparche.product.orch.session_branch import SessionBranchService

    class _GuardJournal:
        def __init__(self, inner):
            self._inner = inner
            self.kind_calls = 0
            self.page_calls = 0
            self.seq_calls = 0
            self.count_calls = 0

        def iter_events(self, *args, **kwargs):
            raise AssertionError("fork plan path 不得调用全量 iter_events")

        def iter_events_by_kinds(self, *args, **kwargs):
            self.kind_calls += 1
            return self._inner.iter_events_by_kinds(*args, **kwargs)

        def page_before(self, *args, **kwargs):
            self.page_calls += 1
            return self._inner.page_before(*args, **kwargs)

        def page_user_turn_targets_before(self, *args, **kwargs):
            self.page_calls += 1
            return self._inner.page_user_turn_targets_before(
                *args, **kwargs)

        def seqs_by_ids(self, *args, **kwargs):
            self.seq_calls += 1
            return self._inner.seqs_by_ids(*args, **kwargs)

        def count_events_by_kinds(self, *args, **kwargs):
            self.count_calls += 1
            return self._inner.count_events_by_kinds(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    work = tempfile.mkdtemp(prefix="branch_idx_spy_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        _seed(ctx, 4)
        ctx.context.flush_event_journal()
        base_events = [dict(ev) if isinstance(ev, dict) else ev
                       for ev in ctx.context.event_journal.iter_events()]
        first_user = _user(base_events, 0)
        ctx.context.append_control(
            "sys_branch", {"target_event_id": first_user.event_id},
            critical=True)
        ctx.context.add_user("post-branch")
        ctx.context.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="post-a")]))
        ctx.context.flush_event_journal()
        events = [dict(ev) if isinstance(ev, dict) else ev
                  for ev in ctx.context.event_journal.iter_events()]
        old = TimelineIndex.from_events(events)
        seq_by_id = {str(ev.get("event_id")): int(ev.get("seq") or 0)
                     for ev in events}
        users = [r for r in _visible(events)
                 if r.kind == "turn" and r.role == "user"]
        assert len(users) >= 2
        target = users[1]
        last_user = users[-1]
        boundary = old.previous_visible(target.event_id)
        want_messages = old.visible_after(boundary.seq)
        want_head = old.head()
        want_svc = SessionBranchService(ctx)
        want_plan = want_svc.plan_fork_event(
            ctx.current_session_id, target.event_id)
        want_head_id = want_plan.expected_head_event_id
        want_max_seq = want_plan.expected_max_seq
        want_epoch = want_plan.expected_view_epoch
        want_cut = want_plan.cut.to_dict()
        want_point = want_plan.cut.point.to_dict()
        # T3：诊断 plan 不提交 ⇒ abort 释放 fence（否则第二个 plan Busy）。
        want_svc.abort_branch_plan(want_plan)
        real = ctx.context.event_journal

        sid = ctx.current_session_id
        checkpoint = ctx.session.checkpoint
        checkpoint["points"] = [{
            "label": "spy-cp", "hash": "H",
            "seq": seq_by_id[users[0].event_id],
            "event_id": users[0].event_id,
        }]
        guard = _GuardJournal(real)
        ctx.context.detach_event_journal()
        ctx.context.attach_event_journal(guard, sync=False)
        try:
            svc = SessionBranchService(ctx)
            hp = svc.plan_fork_head(sid)
            assert hp.cut.mode == "head"
            assert hp.expected_head_event_id == (
                want_head.event_id if want_head else None)
            assert hp.expected_max_seq == old.max_seq
            assert hp.expected_view_epoch == old.view_epoch
            svc.abort_branch_plan(hp)
            before_plan_count = guard.count_calls
            ep = svc.plan_fork_event(sid, target.event_id)
            assert guard.count_calls == before_plan_count, (
                "fork plan 阶段不得预物化 cut.messages 计数")
            assert ep.expected_head_event_id == want_head_id
            assert ep.expected_max_seq == want_max_seq
            assert ep.expected_view_epoch == want_epoch
            assert ep.cut.to_dict() == want_cut
            assert guard.count_calls > before_plan_count, (
                "cut.messages 按需读取应走索引计数")
            assert ep.cut.messages == want_messages
            point = svc.resolve_event(sid, target.event_id)
            assert point.to_dict() == want_point
            turn_point = svc.resolve_turn(sid, 1)
            assert turn_point.event_id == last_user.event_id
            cp_point = svc.resolve_checkpoint(sid, "spy-cp")
            assert cp_point.event_id == users[0].event_id
            # fresh 校验也是索引检查
            assert svc._check_plan_fresh(hp).view_epoch == old.view_epoch
            assert guard.kind_calls > 0 and guard.count_calls > 0, (
                guard.kind_calls, guard.count_calls)
            assert guard.seq_calls > 0, guard.seq_calls
            assert guard.page_calls > 0, guard.page_calls
            svc.abort_branch_plan(ep)
        finally:
            ctx.context.detach_event_journal()
            real.close()
    finally:
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ fork plan indexed：spy 无全量 iter_events；cut count 索引计数")


class _NoFullReadGuard:
    """journal 守卫：禁止全量 iter_events，记录索引/页查询调用。"""

    def __init__(self, inner):
        self._inner = inner
        self.calls = {
            "iter_events": 0, "kinds": [], "seq_ids": 0,
            "page_after": 0, "page_before": 0, "count": 0,
            "get_event": 0,
        }

    def iter_events(self, *args, **kwargs):
        self.calls["iter_events"] += 1
        raise AssertionError("读取路径不得调用全量 iter_events")

    def iter_events_by_kinds(self, kinds, *args, **kwargs):
        self.calls["kinds"].append(tuple(kinds))
        return self._inner.iter_events_by_kinds(kinds, *args, **kwargs)

    def seqs_by_ids(self, *args, **kwargs):
        self.calls["seq_ids"] += 1
        return self._inner.seqs_by_ids(*args, **kwargs)

    def page_after(self, *args, **kwargs):
        self.calls["page_after"] += 1
        return self._inner.page_after(*args, **kwargs)

    def page_before(self, *args, **kwargs):
        self.calls["page_before"] += 1
        return self._inner.page_before(*args, **kwargs)

    def page_user_turn_targets_before(self, *args, **kwargs):
        self.calls["page_before"] += 1
        return self._inner.page_user_turn_targets_before(
            *args, **kwargs)

    def count_events_by_kinds(self, *args, **kwargs):
        self.calls["count"] += 1
        return self._inner.count_events_by_kinds(*args, **kwargs)

    def get_event(self, *args, **kwargs):
        self.calls["get_event"] += 1
        return self._inner.get_event(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _old_segment_files_journal(checkpoint, target_seq, head_seq, events):
    """旧 segment_files journal 分支 oracle（全量前缀页基线）。"""
    from deeparche.product.orch.checkpoint import extract_changed_files
    from deeparche.orch.transcript import DisplayPageBase, DisplayProjector
    from deeparche.product.orch.transcript_view import to_messages

    files = []
    for t in checkpoint.get("turns", []):
        seq = int(t.get("seq") or 0)
        if int(target_seq) < seq <= int(head_seq):
            files.extend(t.get("files") or [])
    if files:
        return list(dict.fromkeys(files))
    seqs = {str(ev.get("event_id") or ""): int(ev.get("seq") or 0)
            for ev in events}

    def _resolve_seq(event_id):
        return seqs.get(str(event_id))

    def _until_head():
        for rec in events:
            if int(rec.get("seq") or 0) > int(head_seq):
                return
            yield rec

    base = DisplayProjector.extend_page_base(
        DisplayPageBase(), _until_head(), resolve_seq=_resolve_seq)
    segment = [ev for ev in events
               if int(target_seq) < int(ev.get("seq") or 0) <= int(head_seq)]
    if not segment:
        return []
    recs = DisplayProjector.project_page(
        segment, base, start_seq=int(segment[0].get("seq") or 0))
    return list(dict.fromkeys(extract_changed_files(to_messages(recs))))


def _old_cost_totals(events):
    from deeparche.llm.pricing import SessionCostReport
    report = SessionCostReport.from_events(list(events), owner="main")
    return {str(unit): float(money.amount)
            for unit, money in report.totals_by_unit.items()}


def _expected_revert_warnings(checkpoint, scope, files, restore_hash,
                              boundary_seq):
    from deeparche.product.orch.revert import restorable_snapshot
    has_hash = bool(restorable_snapshot(
        checkpoint, int(boundary_seq), restore_hash))
    warnings = []
    if scope == "files":
        if not files:
            warnings.append("无文件变更（上下文保持现状）")
        elif not has_hash:
            warnings.append("目标点无可用文件快照，无法回滚文件")
    if scope == "context" and files:
        warnings.append(f"未回滚 {len(files)} 个文件（工作区保持现状）")
    return warnings


def test_revert_branch_read_path_indexed_oracle_and_guards():
    """revert/branch_info 读取路径：索引 oracle 等价 + 无全量 iter_events。"""
    from unittest import mock

    import deeparche.product.orch.session_branch as branch_mod
    from deeparche.llm.pricing import CostTracker, ModelPricing, PricingSnapshot
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.revert import (
        TIMELINE_VISIBILITY_KINDS, TimelineIndex)
    from deeparche.product.orch.session_branch import (
        BranchPlanStale, SessionBranchService)
    from deeparche.product.orch.session_store import make_session_store

    def _point_from_old(old, event_id):
        node = old.node(event_id)
        if node is None:
            return None
        return {
            "event_id": node.event_id, "seq": node.seq, "kind": node.kind,
            "role": node.role, "visible": old.is_visible_node(node),
            "residual": node.residual,
            "safe_cut": not node.control and not node.residual,
            "control": node.control,
        }

    for backend in ("file", "sqlite"):
        work = tempfile.mkdtemp(prefix=f"rev_branch_idx_{backend}_")
        ctx = None
        real = None
        guard = None
        try:
            store = (make_session_store(sessions_dir(work))
                     if backend == "sqlite"
                     else FileSessionStore(sessions_dir(work)))
            ctx = _ctx(work, store=store)
            _emit(ctx)
            tracker = CostTracker(pricing=ModelPricing(
                input_price=1.0, output_price=2.0, symbol="$"))
            ctx.cost_tracker = tracker
            c = ctx.context

            def _priced_tool_turn(label, path, usage, at):
                u = c.add_user(label)
                snap = PricingSnapshot.capture(
                    tracker.pricing, usage, at=at, provider="p", model="m",
                    source="configured").to_dict()
                cid = f"c-{label}"
                a = c.add_assistant(Turn(role="assistant", parts=[
                    Part(type="text", text=f"a-{label}"),
                    Part(type="tool_call", tool_call_id=cid,
                         tool_name="write",
                         tool_arguments={"path": path, "content": "v"}),
                ]), usage=usage, step_usages=[usage], step_pricing=[snap])
                tracker.add(usage, at=at, elapsed=1.0, context_sample=True,
                            last_call=usage, steps=[usage])
                assert tracker.bind_last_turn(a.event_id)
                c.add_tool_result(cid, "write", "ok")
                return u, a

            u0, a0 = _priced_tool_turn(
                "u0", "f0.txt", Usage(
                    input_tokens=1_000_000, output_tokens=0, calls=1),
                1000.0)
            c.append_control("sys_reclaim", {
                "target_event_ids": [u0.event_id],
                "note": " [reclaimed]"}, critical=True)
            c.set_assistant_text("revised a0")
            u1, a1 = _priced_tool_turn(
                "u1", "f1.txt", Usage(
                    input_tokens=0, output_tokens=1_000_000, calls=1),
                1001.0)
            c.append_control("sys_turn_meta", {
                "target_event_id": a1.event_id,
                "duration_ms": 9}, critical=True)
            c.append_control("sys_reset", {}, critical=True)
            u2, a2 = _priced_tool_turn(
                "u2", "f2.txt", Usage(
                    input_tokens=100_000, output_tokens=0, calls=1),
                1002.0)
            c.append_control("sys_branch", {
                "branch_id": "b1",
                "target_event_id": a2.event_id,
                "target_seq": int(a2.seq),
                "source_window_id": None,
                "branch_head_event_id": None,
                "reason": "revert",
                "target_user_event_id": u2.event_id,
                "target_user_seq": int(u2.seq)}, critical=True)
            u3, a3 = _priced_tool_turn(
                "u3", "f3.txt", Usage(
                    input_tokens=50_000, output_tokens=0, calls=1),
                1003.0)
            c.append_control("sys_revert", {
                "target_event_id": a3.event_id,
                "target_seq": int(a3.seq)}, critical=True)
            u4, a4 = _priced_tool_turn(
                "u4", "f4.txt", Usage(
                    input_tokens=20_000, output_tokens=0, calls=1),
                1004.0)
            u5, a5 = _priced_tool_turn(
                "u5", "f5.txt", Usage(
                    input_tokens=10_000, output_tokens=0, calls=1),
                1005.0)
            c.flush_event_journal()
            ctx.messages_log[:] = turn_dicts(
                DisplayProjector.project(c.events))
            events = [dict(ev) if isinstance(ev, dict) else ev
                      for ev in c.event_journal.iter_events()]
            old = TimelineIndex.from_events(events)
            seq_of = {str(ev.get("event_id")): int(ev.get("seq") or 0)
                      for ev in events}
            head = old.head()
            head_id = head.event_id if head is not None else None
            head_seq = head.seq if head is not None else 0
            sid = ctx.current_session_id
            checkpoint = ctx.session.checkpoint
            checkpoint["points"] = [
                {"label": "cp_u2", "hash": "H1",
                 "seq": seq_of[u2.event_id],
                 "event_id": u2.event_id},
                {"label": "cp_u5", "hash": "H2",
                 "seq": seq_of[u5.event_id],
                 "event_id": u5.event_id},
                {"label": "cp_a5", "hash": "H3",
                 "seq": seq_of[a5.event_id],
                 "event_id": a5.event_id},
            ]
            points = list(checkpoint["points"])
            source_id = None

            real = c.event_journal
            guard = _NoFullReadGuard(real)
            c.detach_event_journal()
            c.attach_event_journal(guard, sync=False)
            try:
                svc = SessionBranchService(ctx)

                # branch_info oracle（字段/成本）
                expected_inherited = {}
                expected_branch = _old_cost_totals(events)
                last_branch = next(
                    (ev for ev in reversed(events)
                     if str(ev.get("kind") or "") == "sys_branch"), None)
                raw_user = None
                target_user_seq = 0
                if last_branch is not None:
                    payload = last_branch.get("payload") or {}
                    raw_user = payload.get("target_user_event_id")
                    target_user_seq = int(
                        payload.get("target_user_seq") or 0)
                meta = next(m for m in store.list_sessions()
                            if m.session_id == sid)
                expected_info = {
                    "session_id": sid, "is_fork": False,
                    "fork_parent_session_id": "",
                    "fork_root_session_id": "",
                    "forked_from_event_id": "", "forked_at_seq": 0,
                    "fork_name": "", "cost_policy": "own",
                    "inherited_cost": expected_inherited,
                    "branch_cost": expected_branch,
                    "revert_depth": len(
                        checkpoint.get("revert_stack") or []),
                    "view_epoch": old.view_epoch,
                    "head_event_id": head_id,
                    "head_seq": int(head_seq),
                    "target_user_event_id": (
                        str(raw_user) if raw_user is not None else None),
                    "target_user_seq": target_user_seq,
                }
                assert not getattr(meta, "fork_parent_session_id", "")
                before_kinds = len(guard.calls["kinds"])
                info = svc.branch_info(sid)
                assert info.to_dict() == expected_info, (
                    backend, info.to_dict(), expected_info)
                new_kinds = guard.calls["kinds"][before_kinds:]
                assert ("turn",) in new_kinds, new_kinds
                assert ("sys_branch",) in new_kinds, new_kinds
                assert guard.calls["iter_events"] == 0

                # resolve_event 全量 id oracle 等价
                ids = [str(ev.get("event_id") or "") for ev in events]
                for eid in [*ids, "", "evt-missing-indexed"]:
                    kind, expected = _oracle_resolve(old, eid)
                    if kind == "ok":
                        point = svc.resolve_event(sid, eid)
                        assert point.to_dict() == expected, (backend, eid)
                    else:
                        try:
                            svc.resolve_event(sid, eid)
                        except expected:
                            pass
                        else:
                            raise AssertionError(
                                f"{backend}: resolve_event {eid!r} 应抛 "
                                f"{expected.__name__}")

                visible_users = []
                for ev in events:
                    eid = str(ev.get("event_id") or "")
                    node = old.node(eid)
                    if (node is not None and old.is_visible_node(node)
                            and node.kind == "turn"
                            and node.role == "user"
                            and not node.control and not node.residual):
                        visible_users.append(eid)
                assert len(visible_users) >= 2, (backend, visible_users)
                commit_eid = visible_users[-1]

                with mock.patch.object(
                        branch_mod, "segment_files",
                        wraps=branch_mod.segment_files) as seg_spy:
                    # plan_revert_event oracle（含 views/every field/files）
                    for idx, eid in enumerate(visible_users):
                        scopes = (("context", "files", "both")
                                  if idx == 0 else ("context",))
                        exp_cut_tuple, exp_err = _expected_event_cut_plan(
                            old, ctx, eid)
                        assert exp_err is None
                        exp_cut, exp_steps = exp_cut_tuple
                        boundary_seq = int(exp_cut["boundary_seq"])
                        exp_files = _old_segment_files_journal(
                            checkpoint, boundary_seq, head_seq, events)
                        exp_cut["files"] = exp_files
                        exp_cut["messages"] = old.visible_after(boundary_seq)
                        for scope in scopes:
                            calls_before = seg_spy.call_count
                            kinds_before = len(guard.calls["kinds"])
                            plan = svc.plan_revert_event(
                                sid, eid, scope)
                            assert seg_spy.call_count == calls_before + 1, (
                                "plan_revert_event 必须只计算一次 "
                                "segment_files", backend, scope)
                            assert guard.calls["kinds"][
                                kinds_before:].count(
                                    tuple(TIMELINE_VISIBILITY_KINDS)) == 1, (
                                "plan_revert_event 不得重复投影控制可见性",
                                backend, scope,
                                guard.calls["kinds"][kinds_before:])
                            assert plan.operation == "revert"
                            assert plan.expected_view_epoch == old.view_epoch
                            assert plan.expected_head_event_id == head_id
                            assert plan.expected_max_seq == old.max_seq
                            assert plan.metadata == {
                                "engine_scope": branch_mod.SCOPE_TO_ENGINE[
                                    scope],
                                "boundary_seq": boundary_seq,
                                "head_seq": int(head_seq),
                            }, (backend, eid, scope, plan.metadata)
                            assert _cut_sig(plan.cut) == (
                                exp_cut, exp_steps), (
                                backend, eid, scope, _cut_sig(plan.cut),
                                (exp_cut, exp_steps))
                            assert plan.warnings == (
                                _expected_revert_warnings(
                                    checkpoint, scope, exp_files, None,
                                    boundary_seq)), (backend, scope)
                            preview = svc.public_revert_plan(plan)
                            assert preview.files_to_restore == exp_files
                            assert preview.messages_discarded == (
                                old.visible_after(boundary_seq))
                            assert preview.target_event_id == (
                                exp_cut["target_event_id"])
                            assert preview.target_seq == boundary_seq
                            assert preview.target_user_event_id == eid
                            assert preview.target_user_seq == seq_of[eid]
                            assert svc._check_plan_fresh(
                                plan).view_epoch == old.view_epoch
                            # T3：预览 plan 不提交 ⇒ abort 释放 fence。
                            svc.abort_branch_plan(plan)

                    # plan_revert 直接调用同样只算一次 segment_files
                    cut = svc._event_cut(visible_users[0])
                    calls_before = seg_spy.call_count
                    direct = svc.plan_revert(sid, cut, "context")
                    assert seg_spy.call_count == calls_before + 1
                    assert direct.cut.files == ()
                    svc.abort_branch_plan(direct)

                    # plan_revert_turn oracle
                    first_turn_plan = None
                    for n in range(1, 7):
                        try:
                            targets = old.turn_targets(n)
                        except ValueError as exc:
                            for fn in (
                                lambda: svc.resolve_turn(sid, n),
                                lambda: svc.plan_revert_turn(
                                    sid, n, "both"),
                            ):
                                try:
                                    fn()
                                except ValueError as got:
                                    assert str(got) == str(exc), (
                                        backend, n, str(got), str(exc))
                                else:
                                    raise AssertionError(
                                        f"{backend}: turn {n} 未报错")
                            continue
                        final = targets[-1]
                        user_id = final["user_event_id"]
                        user_seq = int(final["user_seq"] or 0)
                        boundary_seq = int(final["target_seq"] or 0)
                        exp_files = _old_segment_files_journal(
                            checkpoint, boundary_seq, head_seq, events)
                        exp_steps = tuple(dict(t) for t in targets)
                        exp_cut = {
                            "point": _point_from_old(old, user_id),
                            "branch_head_event_id": (
                                targets[0]["branch_head_event_id"]),
                            "branch_head_seq": int(
                                targets[0]["branch_head_seq"] or 0),
                            "source_window_id": source_id,
                            "target_seq": boundary_seq,
                            "target_event_id": final["target_event_id"],
                            "target_user_event_id": user_id,
                            "target_user_seq": user_seq,
                            "boundary_event_id": final["target_event_id"],
                            "boundary_seq": boundary_seq,
                            "mode": "turn", "count": n,
                            "target_desc": (
                                f"{n} 轮（用户轮次 {user_id} 起隐藏）"),
                            "restore_hash": None, "files": exp_files,
                            "messages": old.visible_after(boundary_seq),
                        }
                        calls_before = seg_spy.call_count
                        kinds_before = len(guard.calls["kinds"])
                        plan = svc.plan_revert_turn(sid, n, "context")
                        assert seg_spy.call_count == calls_before + 1, (
                            "plan_revert_turn 不得重复计算 segment_files",
                            backend, n)
                        assert guard.calls["kinds"][kinds_before:].count(
                            tuple(TIMELINE_VISIBILITY_KINDS)) == 1, (
                            "plan_revert_turn 不得重复投影控制可见性",
                            backend, n)
                        assert _cut_sig(plan.cut) == (
                            exp_cut, exp_steps), (
                            backend, n, _cut_sig(plan.cut),
                            (exp_cut, exp_steps))
                        assert plan.metadata == {
                            "engine_scope": "context-only",
                            "boundary_seq": boundary_seq,
                            "head_seq": int(head_seq),
                        }, (backend, n, plan.metadata)
                        assert plan.warnings == _expected_revert_warnings(
                            checkpoint, "context", exp_files, None,
                            boundary_seq)
                        assert svc.resolve_turn(sid, n).to_dict() == (
                            _point_from_old(old, user_id)), (backend, n)
                        svc.abort_branch_plan(plan)
                        if first_turn_plan is None:
                            first_turn_plan = plan
                    assert first_turn_plan is not None

                    # plan_revert_checkpoint oracle
                    for label_cp in ("cp_u2", "cp_u5", "cp_a5"):
                        want = old.checkpoint_target(
                            {"points": points}, label_cp)
                        target_id = want["target_event_id"]
                        boundary_seq = int(want["target_seq"] or 0)
                        exp_files = _old_segment_files_journal(
                            checkpoint, boundary_seq, head_seq, events)
                        exp_cut = {
                            "point": _point_from_old(old, target_id)
                            if target_id is not None else None,
                            "branch_head_event_id": want["head_event_id"],
                            "branch_head_seq": int(want["head_seq"] or 0),
                            "source_window_id": source_id,
                            "target_seq": boundary_seq,
                            "target_event_id": target_id,
                            "target_user_event_id": None,
                            "target_user_seq": 0,
                            "boundary_event_id": target_id,
                            "boundary_seq": boundary_seq,
                            "mode": "checkpoint", "count": 1,
                            "target_desc": f"检查点 {label_cp}",
                            "restore_hash": want["hash"] or None,
                            "files": exp_files,
                            "messages": old.visible_after(boundary_seq),
                        }
                        calls_before = seg_spy.call_count
                        kinds_before = len(guard.calls["kinds"])
                        plan = svc.plan_revert_checkpoint(
                            sid, label_cp, "context")
                        assert seg_spy.call_count == calls_before + 1, (
                            "plan_revert_checkpoint 不得重复计算 "
                            "segment_files", backend, label_cp)
                        assert guard.calls["kinds"][kinds_before:].count(
                            tuple(TIMELINE_VISIBILITY_KINDS)) == 1, (
                            "plan_revert_checkpoint 不得重复投影控制可见性",
                            backend, label_cp)
                        assert _cut_sig(plan.cut) == (
                            exp_cut, (dict(want),)), (
                            backend, label_cp, _cut_sig(plan.cut),
                            (exp_cut, (dict(want),)))
                        assert plan.metadata == {
                            "engine_scope": "context-only",
                            "boundary_seq": boundary_seq,
                            "head_seq": int(head_seq or 0),
                            "label": label_cp,
                        }, (backend, label_cp, plan.metadata)
                        assert plan.warnings == _expected_revert_warnings(
                            checkpoint, "context", exp_files,
                            want["hash"] or None, boundary_seq)
                        exp_point = _point_from_old(old, target_id)
                        got_point = svc.resolve_checkpoint(
                            sid, label_cp).to_dict()
                        assert got_point == exp_point or (
                            target_id is None and exp_point is None), (
                            backend, label_cp, got_point, exp_point)
                        svc.abort_branch_plan(plan)

                    # checkpoint 不存在 fail-visible
                    try:
                        svc.plan_revert_checkpoint(sid, "cp_missing", "context")
                    except KeyError:
                        pass
                    else:
                        raise AssertionError("未知 checkpoint 未报 KeyError")

                    # commit + undo 读取路径同样无全量 iter_events
                    commit_plan = svc.plan_revert_event(
                        sid, commit_eid, "context")
                    result = svc.commit_revert(commit_plan)
                    assert result.no_op is False, backend
                    assert result.undo_depth == 1, backend
                    info_after = svc.branch_info(sid)
                    assert info_after.target_user_event_id == commit_eid, (
                        backend, info_after)
                    assert info_after.target_user_seq == seq_of[commit_eid]
                    assert info_after.revert_depth == 1
                    undo = svc.undo_revert(sid, 1)
                    assert undo.performed is True, backend
                    assert undo.undo_depth == 0
                    assert guard.calls["iter_events"] == 0

                    # stale 校验仍走索引
                    stale_plan = svc.plan_revert_event(
                        sid, u2.event_id, "context")
                    c.add_user("after-plan-stale")
                    c.flush_event_journal()
                    try:
                        svc._check_plan_fresh(stale_plan)
                    except BranchPlanStale as exc:
                        assert exc.code == "stale_view_epoch"
                    else:
                        raise AssertionError("plan 后追加事件必须 stale")
                    svc.abort_branch_plan(stale_plan)
                assert guard.calls["seq_ids"] > 0, backend
                assert guard.calls["page_after"] > 0, backend
            finally:
                if guard is not None and real is not None:
                    c.detach_event_journal()
                    try:
                        real.close()
                    except Exception:                   # noqa: BLE001
                        pass
        finally:
            if ctx is not None:
                try:
                    active = ctx.context.event_journal
                    if active is not None:
                        ctx.context.detach_event_journal()
                        if active is not real:
                            active.close()
                except Exception:                       # noqa: BLE001
                    pass
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)
    print("✅ revert/branch_info 读取路径：索引 oracle 等价 + 无全量 "
          "iter_events + segment_files 单次")


def test_segment_files_journal_fallback_indexed_oracle_and_errors():
    """segment_files journal 回退：控制投影+seq 读取 oracle 等价/失败语义。"""
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.revert import segment_files
    from deeparche.product.orch.session_store import make_session_store

    for backend in ("file", "sqlite"):
        work = tempfile.mkdtemp(prefix=f"seg_files_idx_{backend}_")
        ctx = None
        real = None
        guard = None
        try:
            store = (make_session_store(sessions_dir(work))
                     if backend == "sqlite"
                     else FileSessionStore(sessions_dir(work)))
            ctx = _ctx(work, store=store)
            _emit(ctx)
            c = ctx.context

            def _tool_turn(label, paths):
                u = c.add_user(label)
                parts = [Part(type="text", text=f"a-{label}")]
                for i, path in enumerate(paths):
                    parts.append(Part(
                        type="tool_call", tool_call_id=f"c-{label}-{i}",
                        tool_name="write",
                        tool_arguments={"path": path, "content": "x"}))
                a = c.add_assistant(Turn(role="assistant", parts=parts))
                for i, _path in enumerate(paths):
                    c.add_tool_result(f"c-{label}-{i}", "write", "ok")
                return u, a

            u0, a0 = _tool_turn("u0", ["f0.txt"])
            c.append_control("sys_reclaim", {
                "target_event_ids": [u0.event_id],
                "note": " [reclaimed]"}, critical=True)
            c.set_assistant_text("revised a0")
            u1, a1 = _tool_turn("u1", ["f1.txt"])
            c.append_control("sys_turn_meta", {
                "target_event_id": a1.event_id,
                "duration_ms": 9}, critical=True)
            c.append_control("sys_reset", {}, critical=True)
            u2, a2 = _tool_turn("u2", ["f2.txt"])
            c.append_control("sys_branch", {
                "branch_id": "b1",
                "target_event_id": a2.event_id,
                "target_seq": int(a2.seq),
                "source_window_id": None,
                "branch_head_event_id": None, "reason": "revert",
                "target_user_event_id": u2.event_id,
                "target_user_seq": int(u2.seq)}, critical=True)
            u3, a3 = _tool_turn("u3", ["f3.txt"])
            c.append_control("sys_revert", {
                "target_event_id": a3.event_id,
                "target_seq": int(a3.seq)}, critical=True)
            u4, a4 = _tool_turn("u4", ["f4.txt"])
            c.flush_event_journal()
            ctx.messages_log[:] = turn_dicts(
                DisplayProjector.project(c.events))
            events = [dict(ev) if isinstance(ev, dict) else ev
                      for ev in c.event_journal.iter_events()]
            head_seq = max(int(ev["seq"]) for ev in events)
            target_seqs = [
                0, int(u0.seq), int(a0.seq), int(u1.seq),
                int(a1.seq), int(u2.seq), int(a3.seq), int(u4.seq),
            ]
            head_seqs = sorted({
                int(u1.seq), int(u2.seq), int(u3.seq),
                int(u4.seq), head_seq})

            real = c.event_journal
            guard = _NoFullReadGuard(real)
            c.detach_event_journal()
            c.attach_event_journal(guard, sync=False)
            try:
                for target_seq in target_seqs:
                    for head in head_seqs:
                        before = (
                            len(guard.calls["kinds"]),
                            guard.calls["seq_ids"],
                            guard.calls["page_after"])
                        got = segment_files(
                            {}, target_seq, head, journal=guard)
                        want = _old_segment_files_journal(
                            {}, target_seq, head, events)
                        assert got == want, (
                            backend, target_seq, head, got, want)
                        assert len(guard.calls["kinds"]) > before[0], (
                            backend, target_seq, head)
                        assert guard.calls["seq_ids"] > before[1], (
                            backend, target_seq, head)
                        if head > target_seq:
                            assert guard.calls["page_after"] > before[2], (
                                backend, target_seq, head)
                # 轮次快照优先，不触 journal 扫描
                snapshot_cp = {
                    "turns": [{"seq": int(u2.seq),
                               "files": ["snap2.txt"]}],
                }
                before_counter = (
                    len(guard.calls["kinds"]), guard.calls["seq_ids"],
                    guard.calls["page_after"])
                got = segment_files(
                    snapshot_cp, 0, head_seq, journal=guard)
                assert got == ["snap2.txt"], (backend, got)
                assert before_counter == (
                    len(guard.calls["kinds"]), guard.calls["seq_ids"],
                    guard.calls["page_after"]), (
                    "快照命中不应再读 journal", backend)
                # 缺失目标：旧/新均 fail-visible（ValueError 展示页目标不存在）
                c.append_control("sys_branch", {
                    "target_event_id": "evt-missing-target"}, critical=True)
                c.flush_event_journal()
                bad_head = int(c.events[-1].seq)
                try:
                    _old_segment_files_journal(
                        {}, 0, bad_head, events + [{
                            "event_id": "evt-missing-target",
                            "seq": bad_head, "kind": "sys_branch",
                            "payload": {"target_event_id":
                                        "evt-missing-target"}}])
                    # 控制事件在 bad_head，旧 oracle 若未见该事件则不会报错；
                    # 下面直接用真实 journal 校验新路径 fail-visible。
                except ValueError as exc:
                    assert "展示页目标事件不存在" in str(exc)
                try:
                    segment_files({}, 0, bad_head, journal=guard)
                except ValueError as exc:
                    assert "展示页目标事件不存在" in str(exc), (
                        backend, exc)
                else:
                    raise AssertionError(
                        f"{backend}: segment_files 缺失目标未 fail-visible")
                assert guard.calls["iter_events"] == 0
            finally:
                if guard is not None and real is not None:
                    c.detach_event_journal()
                    try:
                        real.close()
                    except Exception:                   # noqa: BLE001
                        pass
        finally:
            if ctx is not None:
                try:
                    active = ctx.context.event_journal
                    if active is not None:
                        ctx.context.detach_event_journal()
                        if active is not real:
                            active.close()
                except Exception:                       # noqa: BLE001
                    pass
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)
    print("✅ segment_files journal 回退：控制投影+seq 读取 oracle 等价/"
          "无全量 iter_events/缺失目标 fail-visible")


def test_branch_info_indexed_fork_costs_and_guard():
    """branch_info fork 成本/字段 oracle 等价 + 无全量 iter_events 守卫。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.revert import TimelineIndex
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_info_idx_fork_")
    ctx = None
    real = None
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
        parent_sid = ctx.current_session_id
        parent_events = [dict(ev) if isinstance(ev, dict) else ev
                         for ev in ctx.context.event_journal.iter_events()]
        svc = SessionBranchService(ctx)
        head_result = svc.commit_fork(svc.plan_fork_head(parent_sid))
        head_sid = ctx.current_session_id
        assert head_result.inherited_cost == {"USD": 3.25}
        assert head_result.branch_cost == {"USD": 3.25}
        head_events = [dict(ev) if isinstance(ev, dict) else ev
                       for ev in ctx.context.event_journal.iter_events()]
        old_head = TimelineIndex.from_events(head_events)
        head = old_head.head()
        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == head_sid)
        forked_at = int(getattr(meta, "forked_at_seq", 0) or 0)
        assert forked_at == max(int(e["seq"]) for e in head_events) + 1
        exp_branch = _old_cost_totals(head_events)
        exp_inherited = dict(exp_branch)
        exp_inherited["USD"] = exp_inherited.get("USD", 0.0) + 0.25
        exp_branch["USD"] = exp_branch.get("USD", 0.0) + 0.25
        exp_info_head = {
            "session_id": head_sid, "is_fork": True,
            "fork_parent_session_id": parent_sid,
            "fork_root_session_id": parent_sid,
            "forked_from_event_id": "",
            "forked_at_seq": forked_at,
            "fork_name": str(getattr(meta, "fork_name", "") or ""),
            "cost_policy": "own",
            "inherited_cost": exp_inherited,
            "branch_cost": exp_branch,
            "revert_depth": 0,
            "view_epoch": old_head.view_epoch,
            "head_event_id": head.event_id if head is not None else None,
            "head_seq": int(head.seq if head is not None else 0),
            "target_user_event_id": None, "target_user_seq": 0,
        }

        real = ctx.context.event_journal
        guard = _NoFullReadGuard(real)
        ctx.context.detach_event_journal()
        ctx.context.attach_event_journal(guard, sync=False)
        try:
            info = SessionBranchService(ctx).branch_info(head_sid)
            assert info.to_dict() == exp_info_head, (
                info.to_dict(), exp_info_head)
            assert guard.calls["iter_events"] == 0
            assert ("turn",) in guard.calls["kinds"]
            assert ("sys_branch",) in guard.calls["kinds"]
        finally:
            ctx.context.detach_event_journal()
            try:
                real.close()
            except Exception:                           # noqa: BLE001
                pass
            real = None
    finally:
        if ctx is not None:
            try:
                active = ctx.context.event_journal
                if active is not None:
                    ctx.context.detach_event_journal()
                    if active is not real:
                        active.close()
            except Exception:                           # noqa: BLE001
                pass
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    # event fork: inherited = prefix cost，branch = 全事件成本，无 keepalive
    work2 = tempfile.mkdtemp(prefix="branch_info_idx_evfork_")
    ctx2 = None
    real2 = None
    try:
        ctx2 = _ctx(work2)
        _emit(ctx2)
        tracker2 = CostTracker(pricing=ModelPricing(
            input_price=1.0, output_price=2.0, symbol="$"))
        ctx2.cost_tracker = tracker2
        _priced_turn(ctx2, tracker2, "v0", Usage(
            input_tokens=1_000_000, output_tokens=0, calls=1), 1100.0)
        _priced_turn(ctx2, tracker2, "v1", Usage(
            input_tokens=0, output_tokens=1_000_000, calls=1), 1101.0)
        _add_keepalive(tracker2)
        save_session(ctx2, name="事件父会话")
        ev_parent_sid = ctx2.current_session_id
        ev_parent_events = [dict(ev) if isinstance(ev, dict) else ev
                            for ev in
                            ctx2.context.event_journal.iter_events()]
        users = [ev for ev in ev_parent_events
                 if ev["kind"] == "turn"
                 and (ev["payload"].get("turn") or {}).get("role") == "user"]
        target_eid = users[-1]["event_id"]
        ev_svc = SessionBranchService(ctx2)
        ev_result = ev_svc.commit_fork(
            ev_svc.plan_fork_event(ev_parent_sid, target_eid))
        ev_sid = ctx2.current_session_id
        assert ev_result.inherited_cost == {"USD": 1.0}, (
            ev_result.inherited_cost,)
        assert ev_result.branch_cost == {"USD": 1.0}, (
            ev_result.branch_cost,)
        # 继续一轮：fork 后事件 seq >= forked_at，prefix/全量双路索引读取
        _priced_turn(ctx2, tracker2, "v-after", Usage(
            input_tokens=100_000, output_tokens=0, calls=1), 1200.0)
        ev_events = [dict(ev) if isinstance(ev, dict) else ev
                     for ev in ctx2.context.event_journal.iter_events()]
        old_ev = TimelineIndex.from_events(ev_events)
        ev_head = old_ev.head()
        ev_meta = next(m for m in ctx2.session_mgr.list_sessions()
                       if m.session_id == ev_sid)
        ev_forked_at = int(getattr(ev_meta, "forked_at_seq", 0) or 0)
        exp_ev_inherited = _old_cost_totals(
            [e for e in ev_events
             if int(e.get("seq") or 0) < ev_forked_at])
        exp_ev_branch = _old_cost_totals(ev_events)
        assert ev_forked_at <= max(int(e["seq"]) for e in ev_events), (
            "继续一轮后 prefix 查询应覆盖 fork 后事件")
        exp_info_ev = {
            "session_id": ev_sid, "is_fork": True,
            "fork_parent_session_id": ev_parent_sid,
            "fork_root_session_id": ev_parent_sid,
            "forked_from_event_id": target_eid,
            "forked_at_seq": ev_forked_at,
            "fork_name": str(getattr(ev_meta, "fork_name", "") or ""),
            "cost_policy": "own",
            "inherited_cost": exp_ev_inherited,
            "branch_cost": exp_ev_branch,
            "revert_depth": 0,
            "view_epoch": old_ev.view_epoch,
            "head_event_id": (
                ev_head.event_id if ev_head is not None else None),
            "head_seq": int(ev_head.seq if ev_head is not None else 0),
            "target_user_event_id": None, "target_user_seq": 0,
        }
        real2 = ctx2.context.event_journal
        guard = _NoFullReadGuard(real2)
        ctx2.context.detach_event_journal()
        ctx2.context.attach_event_journal(guard, sync=False)
        try:
            info_ev = SessionBranchService(ctx2).branch_info(ev_sid)
            assert info_ev.to_dict() == exp_info_ev, (
                info_ev.to_dict(), exp_info_ev)
            assert guard.calls["iter_events"] == 0
            assert guard.calls["kinds"].count(("turn",)) >= 2, (
                "event fork 应分别索引读取 prefix/全量 turn 成本",
                guard.calls["kinds"])
        finally:
            ctx2.context.detach_event_journal()
            try:
                real2.close()
            except Exception:                           # noqa: BLE001
                pass
            real2 = None
    finally:
        if ctx2 is not None:
            try:
                active = ctx2.context.event_journal
                if active is not None:
                    ctx2.context.detach_event_journal()
                    if active is not real2:
                        active.close()
            except Exception:                           # noqa: BLE001
                pass
        import shutil as _sh
        _sh.rmtree(work2, ignore_errors=True)
    print("✅ branch_info fork：成本/字段 oracle 等价 + 无全量 iter_events")


def _canon_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _context_from_loaded(loaded: dict, seed_context):
    from deeparche.core.context import (
        ContextManager, SystemPromptSpec, restore_persistent_entries,
    )
    system = str(loaded.get("system_prompt") or "")
    spec = SystemPromptSpec.from_dict(loaded.get("system_spec"))
    cp = loaded.get("checkpoint") or {}
    ledger = cp.get("usage_ledger")
    cleanup = getattr(seed_context, "cleanup_settings", None)
    if loaded.get("branch"):
        ctx = ContextManager.from_branch(
            system, list(loaded.get("events") or []),
            next_seq=int(loaded.get("next_seq") or 0),
            usage_ledger=ledger, spec=spec, cleanup=cleanup)
    elif loaded.get("context_window"):
        ctx = ContextManager.from_window(
            system, list(loaded.get("events") or []),
            loaded.get("context_window"), usage_ledger=ledger,
            spec=spec, cleanup=cleanup,
            archive=loaded.get("event_archive"))
    else:
        ctx = ContextManager.from_unbounded(
            system, list(loaded.get("events") or []),
            usage_ledger=ledger, spec=spec, cleanup=cleanup)
    restore_persistent_entries(ctx, cp.get("persistent", []))
    return ctx


def _raw_events(store, sid: str) -> list[dict]:
    journal = store.open_journal(sid, read_only=True)
    try:
        return [dict(ev) if isinstance(ev, dict) else ev.to_dict()
                for ev in journal.iter_events()]
    finally:
        journal.close()


def _close_archive_quiet(payload: dict | None) -> None:
    if not isinstance(payload, dict):
        return
    archive = payload.pop("event_archive", None)
    if archive is not None:
        try:
            archive.close()
        except Exception:                               # noqa: BLE001
            pass


def test_fork_event_physical_prefix_durable_and_runtime_equivalence():
    """event 物理前缀：durable oracle 全字段 + target 正常 load_window_at 语义。"""
    from deeparche.core.tool_timing import project_tool_timings
    from deeparche.llm.pricing import CostTracker, PricingSnapshot
    from deeparche.orch.session import rebuild_cost_data
    from deeparche.orch.transcript import conversation_count
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.input_attachment import (
        InputAttachmentService,
    )
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import make_session_store

    def _cut_cp(cp: dict, boundary: int) -> dict:
        out = copy.deepcopy(cp)
        for key in ("turns", "points"):
            entries = out.get(key)
            if isinstance(entries, list):
                out[key] = [entry for entry in entries
                            if int(entry.get("seq")) <= boundary]
        stack = out.get("revert_stack")
        if isinstance(stack, list):
            out["revert_stack"] = [
                entry for entry in stack
                if int(entry.get("target_seq")) <= boundary
                and int(entry.get("branch_head_seq")) <= boundary]
        return out
    from deeparche.product.orch.transcript_view import (
        messages_from_transcript,
    )

    from deeparche.orch.session import FileSessionStore
    for backend in ("file", "sqlite"):
        work = tempfile.mkdtemp(prefix=f"branch_evt_phys_{backend}_")
        store = (make_session_store(sessions_dir(work))
                 if backend == "sqlite"
                 else FileSessionStore(sessions_dir(work)))
        ctx = _ctx(work, store=store)
        try:
            _emit(ctx)
            tracker = CostTracker()
            ctx.cost_tracker = tracker
            c = ctx.context
            _priced_turn(ctx, tracker, "u0", Usage(
                input_tokens=100, output_tokens=10, calls=1), 1000.0)
            c.add_user("u1")
            u1_usage = Usage(input_tokens=20, output_tokens=2, calls=1)
            snap = PricingSnapshot.capture(
                tracker.pricing, u1_usage, at=1001.0, provider="p",
                model="m", source="configured").to_dict()
            a1 = c.add_assistant(
                Turn(role="assistant", parts=[
                    Part(type="text", text="call"),
                    Part(type="tool_call", tool_call_id="c1",
                         tool_name="t", tool_arguments={"x": 1}),
                ]),
                usage=u1_usage, step_usages=[u1_usage],
                step_pricing=[snap])
            tracker.add(u1_usage, at=1001.0, elapsed=1.0,
                        context_sample=True, last_call=u1_usage,
                        steps=[u1_usage])
            assert tracker.bind_last_turn(a1.event_id)
            c.add_tool_result("c1", "t", "ok")
            _priced_turn(ctx, tracker, "u2", Usage(
                input_tokens=200, output_tokens=20, calls=1), 1002.0)
            save_session(ctx, name="父会话")
            old_sid = ctx.current_session_id
            _write_sidecar_state(
                ctx.session_mgr.sessions_dir, old_sid,
                payload={"tasks": {"a": 1}})
            att_svc = InputAttachmentService(work)
            att = att_svc.attach(old_sid, "evt.txt", "text/plain",
                                 b"event-phys-")
            att_path = Path(work) / att.workspace_relative_path
            att_rel_in = att_path.relative_to(
                ctx.session_mgr.sessions_dir / old_sid).as_posix()
            att_meta_before = json.loads(
                (att_path.parent / ".input-attachment.json")
                .read_text(encoding="utf-8"))

            parent_loaded = ctx.session_mgr.load_window(old_sid)
            parent_events = copy.deepcopy(parent_loaded["events"])
            parent_cost = copy.deepcopy(parent_loaded["cost_data"])
            parent_cp = copy.deepcopy(parent_loaded["checkpoint"])
            parent_meta = next(
                m for m in ctx.session_mgr.list_sessions()
                if m.session_id == old_sid)
            _close_archive_quiet(parent_loaded)
            users = [e for e in parent_events
                     if e["kind"] == "turn"
                     and (e["payload"].get("turn") or {}).get("role")
                     == "user"]
            target_eid = users[1]["event_id"]
            svc = SessionBranchService(ctx)
            plan = svc.plan_fork_event(old_sid, target_eid)
            boundary = int(plan.cut.target_seq)
            expected_events = copy.deepcopy([
                e for e in parent_events
                if int(e["seq"]) <= boundary])
            seq_of = {str(e["event_id"]): int(e["seq"])
                      for e in parent_events}
            expected_ledger = {
                str(eid): copy.deepcopy(rec)
                for eid, rec in (parent_cp.get("usage_ledger") or {}).items()
                if str(eid) in seq_of
                and seq_of[str(eid)] <= boundary
                and isinstance(rec, dict)
            }
            expected_cp = _cut_cp(parent_cp, boundary)
            expected_cp["usage_ledger"] = copy.deepcopy(expected_ledger)
            expected_cp["persistent"] = copy.deepcopy(
                list(c.list_persistent() or ()))
            expected_cost = rebuild_cost_data(
                copy.deepcopy(parent_cost),
                copy.deepcopy(expected_events),
                preserve_cache_on_empty=False, include_keepalive=False)
            visible_prefix = DisplayProjector.project(
                copy.deepcopy(expected_events))
            expected_count = conversation_count(visible_prefix)
            expected_estimate = any(
                r.visible and r.kind == "compaction"
                for r in visible_prefix)

            result = svc.commit_fork(plan)
            new_sid = ctx.current_session_id
            assert new_sid and new_sid != old_sid
            assert result.cursor == boundary
            assert result.forked_from_event_id == target_eid
            assert result.forked_at_seq == boundary + 1
            loaded = ctx.session_mgr.load_window(new_sid)
            assert loaded is not None
            try:
                assert loaded["events"] == expected_events, backend
                assert loaded["cost_data"] == expected_cost, backend
                assert loaded["checkpoint"] == expected_cp, backend
                assert loaded["system_prompt"] == "s"
            finally:
                _close_archive_quiet(loaded)
            meta = next(
                m for m in ctx.session_mgr.list_sessions()
                if m.session_id == new_sid)
            assert meta.name == parent_meta.name
            assert abs(float(meta.created_at)
                       - float(parent_meta.created_at)) < 1e-6
            assert meta.message_count == expected_count, (
                backend, meta.message_count, expected_count)
            assert meta.count_is_estimate == expected_estimate, backend
            assert meta.fork_parent_session_id == old_sid
            assert meta.fork_root_session_id == old_sid
            assert meta.forked_from_event_id == target_eid
            assert meta.forked_at_seq == boundary + 1

            loaded_at = ctx.session_mgr.load_window_at(new_sid, boundary)
            assert loaded_at is not None
            at_events = copy.deepcopy(loaded_at["events"])
            _close_archive_quiet(loaded_at)
            assert [ev.event_id for ev in ctx.context.events] == [
                e["event_id"] for e in at_events], backend
            tool_timings = {
                t.call_id: t.duration_ms
                for t in project_tool_timings(
                    copy.deepcopy(at_events))
            }
            expected_messages = messages_from_transcript(
                DisplayProjector.project(copy.deepcopy(at_events)),
                tool_timings=tool_timings)
            assert ctx.messages_log == expected_messages, backend

            loaded_normal = ctx.session_mgr.load_window(new_sid)
            assert loaded_normal is not None
            try:
                expected_ctx = _context_from_loaded(loaded_normal, c)
            finally:
                _close_archive_quiet(loaded_normal)
            assert _canon_json(
                ctx.context.build_messages(mark_sent=False)) == (
                _canon_json(expected_ctx.build_messages(
                    mark_sent=False))), backend

            # target 可继续写 + 源会话逐字段不变
            ctx.context.add_user("u-after")
            ctx.context.add_assistant(Turn(
                role="assistant",
                parts=[Part(type="text", text="a-after")]))
            ctx.context.flush_event_journal()
            assert [int(ev.seq) for ev in ctx.context.events
                    if ev.kind == "turn"] == sorted(
                int(ev.seq) for ev in ctx.context.events
                if ev.kind == "turn")
            assert min(int(ev.seq) for ev in ctx.context.events
                       if ev.kind == "turn"
                       and any(p.get("text") == "u-after"
                               for p in ((getattr(ev, "payload", {}) or {})
                                         .get("turn") or {})
                               .get("parts") or [])) > boundary
            source_after = ctx.session_mgr.load_window(old_sid)
            assert source_after is not None
            try:
                assert source_after["events"] == parent_events
                assert source_after["cost_data"] == parent_cost
                assert source_after["checkpoint"] == parent_cp
            finally:
                _close_archive_quiet(source_after)
            assert ctx.session_mgr.load_window(new_sid) is not None
            assert (ctx.session_mgr.sessions_dir / new_sid
                    / ".state" / "todo.json").is_file()
            dst_att = (ctx.session_mgr.sessions_dir / new_sid
                       / att_rel_in)
            assert dst_att.read_bytes() == b"event-phys-"
            dst_meta = json.loads(
                (dst_att.parent / ".input-attachment.json")
                .read_text(encoding="utf-8"))
            assert dst_meta["session_id"] == new_sid
            assert json.loads(
                (att_path.parent / ".input-attachment.json")
                .read_text(encoding="utf-8")) == att_meta_before
        finally:
            active = getattr(ctx.context, "event_journal", None)
            if active is not None:
                ctx.context.detach_event_journal()
                try:
                    active.close()
                except Exception:                       # noqa: BLE001
                    pass
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理前缀：durable oracle 全字段 + 正常 load_window_at 语义（File/SQLite）")


def test_fork_event_physical_control_visibility_and_hidden_tool():
    """reset/branch/reclaim/turn_meta 可见性：隐藏的半闭合 tool 不拒绝。"""
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.transcript import conversation_count
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.session_branch import SessionBranchService

    work = tempfile.mkdtemp(prefix="branch_evt_phys_vis_")
    try:
        ctx = _ctx(work)
        _emit(ctx)
        tracker = CostTracker()
        ctx.cost_tracker = tracker
        c = ctx.context
        u0 = c.add_user("u0")
        a0 = c.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="a0")]))
        c.append_control("sys_reclaim", {
            "target_event_ids": [u0.event_id],
            "note": " [reclaimed]"}, critical=True)
        c.append_control("sys_turn_meta", {
            "target_event_id": a0.event_id, "duration_ms": 5},
            critical=True)
        c.add_user("u1")
        hidden_call = c.add_assistant(Turn(
            role="assistant", parts=[
                Part(type="text", text="hidden-call"),
                Part(type="tool_call", tool_call_id="hidden-c1",
                     tool_name="t", tool_arguments={}),
            ]))
        assert hidden_call is not None
        c.append_control("sys_branch", {
            "branch_id": "b-vis-1",
            "target_event_id": a0.event_id,
            "target_seq": int(a0.seq),
            "source_window_id": None,
            "branch_head_event_id": None,
            "reason": "revert",
            "target_user_event_id": None,
            "target_user_seq": 0}, critical=True)
        _priced_turn(ctx, tracker, "u2", Usage(
            input_tokens=50, output_tokens=5, calls=1), 1000.0)
        c.add_user("u3")
        save_session(ctx, name="可见性父会话")
        events = _raw_events(ctx.session_mgr, ctx.current_session_id)
        old_sid = ctx.current_session_id
        users = [e for e in events
                 if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role")
                 == "user"]
        target_eid = users[-1]["event_id"]
        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_event(old_sid, target_eid)
        boundary = int(plan.cut.target_seq)
        expected = copy.deepcopy([
            e for e in events if int(e["seq"]) <= boundary])
        assert any(e["event_id"] == hidden_call.event_id
                   for e in expected)
        assert any(e["kind"] == "sys_branch" for e in expected)
        expected_count = conversation_count(
            DisplayProjector.project(copy.deepcopy(expected)))
        result = svc.commit_fork(plan)
        new_sid = ctx.current_session_id
        assert result.cursor == boundary
        assert _raw_events(ctx.session_mgr, new_sid) == expected
        loaded = ctx.session_mgr.load_window(new_sid)
        assert loaded is not None
        _close_archive_quiet(loaded)
        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == new_sid)
        assert meta.message_count == expected_count
        assert meta.count_is_estimate is False
        loaded_at = ctx.session_mgr.load_window_at(new_sid, boundary)
        at_events = copy.deepcopy(loaded_at["events"])
        _close_archive_quiet(loaded_at)
        assert [ev.event_id for ev in ctx.context.events] == [
            e["event_id"] for e in at_events]
        loaded_normal = ctx.session_mgr.load_window(new_sid)
        try:
            expected_ctx = _context_from_loaded(loaded_normal, c)
        finally:
            _close_archive_quiet(loaded_normal)
        assert _canon_json(ctx.context.build_messages(mark_sent=False)) == (
            _canon_json(expected_ctx.build_messages(mark_sent=False)))
        visible_msgs = ctx.messages_log
        assert not any(
            "hidden-c1" in json.dumps(m, ensure_ascii=False)
            for m in visible_msgs)
    finally:
        active = getattr(ctx.context, "event_journal", None)
        if active is not None:
            ctx.context.detach_event_journal()
            active.close()
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理前缀：reset/branch/reclaim/turn_meta 可见性 + 隐藏半闭合 tool 不误拒")


def test_fork_event_physical_windowed_prefix_and_normal_load():
    """带压缩窗口 prefix：estimate/count/成本全量 oracle + target windowed 加载。"""
    from deeparche.core.tool_timing import project_tool_timings
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.session import FileSessionStore, rebuild_cost_data
    from deeparche.orch.transcript import conversation_count
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import make_session_store
    from deeparche.product.orch.transcript_view import (
        messages_from_transcript,
    )

    for backend in ("file", "sqlite"):
        work = tempfile.mkdtemp(prefix=f"branch_evt_win_{backend}_")
        store = (make_session_store(sessions_dir(work))
                 if backend == "sqlite"
                 else FileSessionStore(sessions_dir(work)))
        ctx = _ctx(work, store=store)
        try:
            _emit(ctx)
            tracker = CostTracker()
            ctx.cost_tracker = tracker
            c = ctx.context
            _priced_turn(ctx, tracker, "u0", Usage(
                input_tokens=10, output_tokens=1, calls=1), 1000.0)
            _priced_turn(ctx, tracker, "u1", Usage(
                input_tokens=20, output_tokens=2, calls=1), 1001.0)
            u1 = [ev for ev in c.events if ev.kind == "turn"
                  and (ev.payload.get("turn") or {}).get("role") == "user"][-1]
            c.apply_compaction({
                "summary": "SUM0", "source": "model", "index": 1,
                "tail_start_id": u1.event_id,
                "pinned_ids": [], "prefix_ids": [],
            })
            _priced_turn(ctx, tracker, "u2", Usage(
                input_tokens=30, output_tokens=3, calls=1), 1002.0)
            _priced_turn(ctx, tracker, "u3", Usage(
                input_tokens=40, output_tokens=4, calls=1), 1003.0)
            save_session(ctx, name="窗口父会话")
            old_sid = ctx.current_session_id
            raw_events = _raw_events(ctx.session_mgr, old_sid)
            parent_cp = copy.deepcopy(
                ctx.session_mgr.load_detail(old_sid)["checkpoint"])
            parent_loaded = ctx.session_mgr.load_window(old_sid)
            parent_cost = copy.deepcopy(parent_loaded["cost_data"])
            _close_archive_quiet(parent_loaded)
            users = [e for e in raw_events
                     if e["kind"] == "turn"
                     and (e["payload"].get("turn") or {}).get("role")
                     == "user"]
            target_eid = users[-1]["event_id"]
            svc = SessionBranchService(ctx)
            plan = svc.plan_fork_event(old_sid, target_eid)
            boundary = int(plan.cut.target_seq)
            expected_events = copy.deepcopy([
                e for e in raw_events if int(e["seq"]) <= boundary])
            assert any(e["kind"] == "sys_compaction"
                       for e in expected_events), backend
            expected_cost = rebuild_cost_data(
                copy.deepcopy(parent_cost),
                copy.deepcopy(expected_events),
                preserve_cache_on_empty=False, include_keepalive=False)
            visible = DisplayProjector.project(copy.deepcopy(expected_events))
            expected_count = conversation_count(visible)
            expected_estimate = any(
                r.visible and r.kind == "compaction" for r in visible)
            assert expected_estimate is True, backend

            result = svc.commit_fork(plan)
            new_sid = ctx.current_session_id
            assert result.cursor == boundary
            raw_target = _raw_events(ctx.session_mgr, new_sid)
            assert raw_target == expected_events, backend
            loaded = ctx.session_mgr.load_window(new_sid)
            assert loaded is not None
            try:
                assert loaded["windowed"] is True, backend
                assert loaded["cost_data"] == expected_cost, backend
                expected_ledger = {
                    eid: rec for eid, rec in
                    (parent_cp.get("usage_ledger") or {}).items()
                    if any(e["event_id"] == eid
                           and int(e["seq"]) <= boundary
                           for e in expected_events)}
                assert loaded["checkpoint"].get("usage_ledger") == (
                    expected_ledger), backend
            finally:
                _close_archive_quiet(loaded)
            meta = next(m for m in ctx.session_mgr.list_sessions()
                        if m.session_id == new_sid)
            assert meta.message_count == expected_count, (
                backend, meta.message_count, expected_count)
            assert meta.count_is_estimate is True, backend

            loaded_at = ctx.session_mgr.load_window_at(new_sid, boundary)
            assert loaded_at is not None
            at_events = copy.deepcopy(loaded_at["events"])
            _close_archive_quiet(loaded_at)
            assert len(at_events) < len(expected_events), backend
            assert [ev.event_id for ev in ctx.context.events] == [
                e["event_id"] for e in at_events], backend
            tool_timings = {
                t.call_id: t.duration_ms
                for t in project_tool_timings(copy.deepcopy(at_events))
            }
            assert ctx.messages_log == messages_from_transcript(
                DisplayProjector.project(copy.deepcopy(at_events)),
                tool_timings=tool_timings), backend
            loaded_normal = ctx.session_mgr.load_window(new_sid)
            try:
                expected_ctx = _context_from_loaded(loaded_normal, c)
            finally:
                _close_archive_quiet(loaded_normal)
            assert _canon_json(
                ctx.context.build_messages(mark_sent=False)) == (
                _canon_json(expected_ctx.build_messages(
                    mark_sent=False))), backend

            ctx.context.add_user("u-after")
            ctx.context.add_assistant(Turn(
                role="assistant",
                parts=[Part(type="text", text="a-after")]))
            ctx.context.flush_event_journal()
            reloaded = ctx.session_mgr.load_window(new_sid)
            assert reloaded is not None
            try:
                assert any(
                    e["kind"] == "turn"
                    and any(p.get("text") == "u-after"
                            for p in ((e["payload"].get("turn") or {})
                                      .get("parts") or []))
                    for e in reloaded["events"])
            finally:
                _close_archive_quiet(reloaded)
        finally:
            active = getattr(ctx.context, "event_journal", None)
            if active is not None:
                ctx.context.detach_event_journal()
                try:
                    active.close()
                except Exception:                       # noqa: BLE001
                    pass
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理前缀（窗口）：estimate/count/成本全量 oracle + windowed target 正常加载")


def test_fork_event_physical_sqlite_no_full_scan_spies():
    """event 物理实现：SQLite 无全量 iter/load_window/export_usage；窄成本输入。"""
    from unittest import mock

    import deeparche.orch.session as orch_session_mod
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import make_session_store

    class _GuardJournal:
        def __init__(self, inner):
            self._inner = inner
            self.kind_calls = 0

        def iter_events(self, *args, **kwargs):
            raise AssertionError(
                "event 物理 fork 不得对源调用全量 iter_events")

        def iter_events_by_kinds(self, *args, **kwargs):
            self.kind_calls += 1
            return self._inner.iter_events_by_kinds(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    work = tempfile.mkdtemp(prefix="branch_evt_spy_sqlite_")
    store = make_session_store(sessions_dir(work))
    try:
        ctx = _ctx(work, store=store)
        _emit(ctx)
        tracker = CostTracker()
        ctx.cost_tracker = tracker
        _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=11, output_tokens=1, calls=1), 1000.0)
        _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=22, output_tokens=2, calls=1), 1001.0)
        save_session(ctx, name="spy 父会话")
        old_sid = ctx.current_session_id
        source_events = _raw_events(ctx.session_mgr, old_sid)
        users = [e for e in source_events
                 if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role")
                 == "user"]
        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_event(old_sid, users[1]["event_id"])
        boundary = int(plan.cut.target_seq)

        real_journal = ctx.context.event_journal
        guard = _GuardJournal(real_journal)
        ctx.context.detach_event_journal()
        ctx.context.attach_event_journal(guard, sync=False)

        clone_calls = []
        orig_clone = ctx.session_mgr.clone_session_storage

        def _clone_spy(src, dst, *, through_seq=None):
            clone_calls.append((src, dst, through_seq))
            return orig_clone(src, dst, through_seq=through_seq)

        cost_inputs = []
        orig_rebuild = orch_session_mod.rebuild_cost_data

        def _rebuild_spy(cost_data, events, **kwargs):
            cost_inputs.append((copy.deepcopy(cost_data),
                                copy.deepcopy(list(events)), dict(kwargs)))
            return orig_rebuild(cost_data, events, **kwargs)

        at_calls = []
        orig_at = ctx.session_mgr.load_window_at

        def _at_spy(sid, target_seq):
            at_calls.append((sid, int(target_seq)))
            return orig_at(sid, target_seq)

        try:
            with mock.patch.object(
                    ctx.session_mgr, "clone_session_storage",
                    side_effect=_clone_spy), mock.patch.object(
                    ctx.session_mgr, "load_window",
                    side_effect=AssertionError(
                        "event 物理 fork 不得调用源 load_window")), \
                    mock.patch.object(
                    ctx.session_mgr, "load_window_at",
                    side_effect=_at_spy), mock.patch.object(
                    ctx.context, "export_usage",
                    side_effect=AssertionError(
                        "event 物理 fork 不得依赖 context.export_usage")), \
                    mock.patch.object(
                    orch_session_mod, "rebuild_cost_data",
                    side_effect=_rebuild_spy):
                result = svc.commit_fork(plan)
        finally:
            if ctx.current_session_id == old_sid:
                if getattr(ctx.context, "event_journal", None) is guard:
                    ctx.context.detach_event_journal()
                    ctx.context.attach_event_journal(
                        real_journal, sync=False)
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        assert guard.kind_calls >= 1
        assert clone_calls and clone_calls[0][0] == old_sid
        assert clone_calls[0][2] == boundary, clone_calls
        assert (new_sid, boundary) in at_calls, at_calls
        assert len(cost_inputs) == 1
        _parent_cost, cost_events, cost_kwargs = cost_inputs[0]
        assert cost_kwargs == {
            "preserve_cache_on_empty": False,
            "include_keepalive": False,
        }, cost_kwargs
        assert cost_events
        assert len(cost_events) < len(source_events), (
            len(cost_events), len(source_events))
        for ev in cost_events:
            assert ev["kind"] == "turn"
            payload = ev["payload"]
            role = (payload.get("turn") or {}).get("role")
            assert role in ("user", "assistant"), ev
            if role == "assistant":
                assert payload.get("turn") == {"role": "assistant"}
                assert "parts" not in payload["turn"]
                assert "usage" in payload
        assert result.cursor == boundary
        prefix_events = [e for e in source_events
                         if int(e["seq"]) <= boundary]
        from deeparche.orch.transcript import conversation_count
        expected_count = conversation_count(
            DisplayProjector.project(prefix_events))
        meta = next(m for m in ctx.session_mgr.list_sessions()
                    if m.session_id == new_sid)
        assert meta.message_count == expected_count
        assert meta.count_is_estimate is False
        assert _raw_events(ctx.session_mgr, old_sid) == source_events
    finally:
        active = getattr(ctx.context, "event_journal", None)
        if active is not None:
            ctx.context.detach_event_journal()
            try:
                active.close()
            except Exception:                       # noqa: BLE001
                pass
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理（SQLite）：无全量 iter/load_window/export_usage；成本输入为窄 terminal 投影")


def test_fork_event_physical_sqlite_failure_injection_cleans_all():
    """event 物理失败注入（SQLite）：全部新产物清理 + 源逐字节不变。"""
    from unittest import mock

    import deeparche.product.orch.session_store as store_mod
    from deeparche.core.context import ContextManager
    from deeparche.llm.pricing import CostTracker
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import make_session_store
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    work = tempfile.mkdtemp(prefix="branch_evt_fail_sqlite_")
    store = make_session_store(sessions_dir(work))
    try:
        ctx = _ctx(work, store=store)
        _emit(ctx)
        tracker = CostTracker()
        ctx.cost_tracker = tracker
        _priced_turn(ctx, tracker, "u0", Usage(
            input_tokens=10, output_tokens=1, calls=1), 1000.0)
        _priced_turn(ctx, tracker, "u1", Usage(
            input_tokens=20, output_tokens=2, calls=1), 1001.0)
        old_sid = ctx.current_session_id
        child = "sub-evt-fail-1"
        child_journal = store.open_journal(child)
        child_ctx = ContextManager("childsys")
        child_ctx.attach_event_journal(child_journal)
        child_ctx.ensure_epoch("childsys", [])
        child_ctx.add_user("child work")
        child_ctx.add_assistant(Turn(
            role="assistant",
            parts=[Part(type="text", text="child-done")]))
        child_ctx.flush_event_journal()
        child_journal.close()
        store.save_index(
            child, name="child work", system_prompt="childsys",
            system_spec=prompt_spec_dict("childsys"), cost_data={},
            checkpoint={"agent_type": "subagent", "parent": old_sid,
                        "root": old_sid, "lineage": [old_sid],
                        "status": "ok", "usage_ledger": {}},
            message_count=2, count_is_estimate=False)
        ctx.context.append_control("sys_subagent_result", {
            "session_id": child, "subagent_id": child, "status": "ok",
            "depth": 1, "usage": None, "cost": None}, critical=True)
        ctx.context.add_user("u2")
        ctx.context.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="a2")]))
        ctx.context.add_user("u3")
        sidecar = _write_sidecar_state(
            store.sessions_dir, old_sid, payload={"tasks": {"a": 1}})
        save_session(ctx, name="失败注入源")
        source_events = _raw_events(store, old_sid)
        users = [e for e in source_events
                 if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role")
                 == "user"]
        target_eid = users[-1]["event_id"]
        source_before = store.load_window(old_sid)
        source_snapshot = {
            "events": copy.deepcopy(source_before["events"]),
            "cost_data": copy.deepcopy(source_before["cost_data"]),
            "checkpoint": copy.deepcopy(source_before["checkpoint"]),
        }
        _close_archive_quiet(source_before)
        child_before = store.load_window(child)
        child_snapshot = {
            "events": copy.deepcopy(child_before["events"]),
            "cost_data": copy.deepcopy(child_before["cost_data"]),
            "checkpoint": copy.deepcopy(child_before["checkpoint"]),
        }
        _close_archive_quiet(child_before)
        source_meta_before = next(
            m for m in store.list_sessions() if m.session_id == old_sid)
        source_meta_fields = (
            source_meta_before.name, source_meta_before.message_count,
            source_meta_before.count_is_estimate,
            source_meta_before.fork_parent_session_id,
            source_meta_before.forked_from_event_id,
            source_meta_before.forked_at_seq)
        sidecar_bytes = sidecar.read_bytes()
        before_sessions = {m.session_id for m in store.list_sessions()}

        def _assert_clean(label):
            assert ctx.current_session_id == old_sid, label
            now_sessions = {m.session_id for m in store.list_sessions()}
            assert now_sessions == before_sessions, (label, now_sessions)
            src_now = store.load_window(old_sid)
            try:
                assert src_now["events"] == source_snapshot["events"], (
                    label, "源会话事件被修改")
                assert src_now["cost_data"] == source_snapshot["cost_data"], (
                    label, "源会话成本被修改")
                assert src_now["checkpoint"] == (
                    source_snapshot["checkpoint"]), (
                    label, "源会话 checkpoint 被修改")
            finally:
                _close_archive_quiet(src_now)
            child_now = store.load_window(child)
            try:
                assert child_now["events"] == child_snapshot["events"], (
                    label, "源 task 子会话事件被修改")
                assert child_now["cost_data"] == (
                    child_snapshot["cost_data"]), label
                assert child_now["checkpoint"] == (
                    child_snapshot["checkpoint"]), label
            finally:
                _close_archive_quiet(child_now)
            src_meta_now = next(
                m for m in store.list_sessions()
                if m.session_id == old_sid)
            assert (
                src_meta_now.name, src_meta_now.message_count,
                src_meta_now.count_is_estimate,
                src_meta_now.fork_parent_session_id,
                src_meta_now.forked_from_event_id,
                src_meta_now.forked_at_seq) == source_meta_fields, label
            assert sidecar.read_bytes() == sidecar_bytes, (
                label, "源 sidecar 被修改")
            assert not [p for p in store.sessions_dir.iterdir()
                        if p.name.startswith(".staging-")], (
                label, "隐藏 staging 残留")
            allowed = {old_sid, child, ".locks"}
            assert {p.name for p in store.sessions_dir.iterdir()} <= allowed, (
                label, {p.name for p in store.sessions_dir.iterdir()})

        def _run_expect():
            svc = SessionBranchService(ctx)
            return svc.commit_fork(svc.plan_fork_event(old_sid, target_eid))

        with mock.patch.object(
                store_mod, "fork_session_state",
                side_effect=RuntimeError("inject entries")):
            try:
                _run_expect()
            except RuntimeError as exc:
                assert "inject entries" in str(exc), exc
            else:
                raise AssertionError("entries 注入未传播")
        _assert_clean("entries")

        orig_clone = ctx.session_mgr.clone_session_storage
        calls = {"n": 0}

        def _flaky_clone(src, dst, *, through_seq=None):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("inject child clone")
            return orig_clone(src, dst, through_seq=through_seq)

        with mock.patch.object(
                ctx.session_mgr, "clone_session_storage",
                side_effect=_flaky_clone):
            try:
                _run_expect()
            except RuntimeError as exc:
                assert "inject child clone" in str(exc), exc
            else:
                raise AssertionError("child clone 注入未传播")
        _assert_clean("child-clone")

        with mock.patch.object(
                ctx.session_mgr, "rewrite_staged_session",
                side_effect=RuntimeError("inject db rewrite")):
            try:
                _run_expect()
            except RuntimeError as exc:
                assert "inject db rewrite" in str(exc), exc
            else:
                raise AssertionError("rewrite 注入未传播")
        _assert_clean("db-rewrite")

        orig_finalize = ctx.session_mgr.finalize_cloned_session
        fin = {"n": 0}

        def _flaky_finalize(staging_id, target_id):
            fin["n"] += 1
            if fin["n"] >= 2:
                raise RuntimeError("inject finalize")
            return orig_finalize(staging_id, target_id)

        with mock.patch.object(
                ctx.session_mgr, "finalize_cloned_session",
                side_effect=_flaky_finalize):
            try:
                _run_expect()
            except RuntimeError as exc:
                assert "inject finalize" in str(exc), exc
            else:
                raise AssertionError("finalize 注入未传播")
        _assert_clean("finalize")

        with mock.patch.object(
                ctx.session_mgr, "load_window_at",
                side_effect=RuntimeError("inject load target")):
            try:
                _run_expect()
            except RuntimeError as exc:
                assert "inject load target" in str(exc), exc
            else:
                raise AssertionError("load_window_at 注入未传播")
        _assert_clean("load-target")

        ctx.context.add_user("after-failures")
        ctx.context.flush_event_journal()
        assert any(
            getattr(e, "kind", "") == "turn"
            and any(
                p.get("text") == "after-failures"
                for p in ((getattr(e, "payload", {}) or {})
                          .get("turn") or {}).get("parts") or [])
            for e in ctx.context.events)
        assert not [p for p in store.sessions_dir.iterdir()
                    if p.name.startswith(".staging-")]
    finally:
        active = getattr(ctx.context, "event_journal", None)
        if active is not None:
            ctx.context.detach_event_journal()
            try:
                active.close()
            except Exception:                       # noqa: BLE001
                pass
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理失败注入（SQLite）：全产物清理 + 源不变 + 旧 journal 可写")


def test_fork_event_physical_empty_prefix_epoch_file_and_sqlite():
    """空 prefix：目标补规范 epoch（seq=1）+ 正常 load_window_at(1) + 可继续。"""
    from deeparche.core.context import Epoch
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import make_session_store

    for backend in ("file", "sqlite"):
        work = tempfile.mkdtemp(prefix=f"branch_evt_empty_{backend}_")
        store = (make_session_store(sessions_dir(work))
                 if backend == "sqlite"
                 else FileSessionStore(sessions_dir(work)))
        ctx = _ctx(work, store=store)
        try:
            _emit(ctx)
            tracker = CostTracker()
            ctx.cost_tracker = tracker
            _priced_turn(ctx, tracker, "u0", Usage(
                input_tokens=99, output_tokens=9, calls=1), 1000.0)
            save_session(ctx, name="空 prefix 父会话")
            old_sid = ctx.current_session_id
            events = _raw_events(ctx.session_mgr, old_sid)
            first_user = next(
                e for e in events if e["kind"] == "turn"
                and (e["payload"].get("turn") or {}).get("role") == "user")
            svc = SessionBranchService(ctx)
            plan = svc.plan_fork_event(old_sid, first_user["event_id"])
            assert int(plan.cut.target_seq) == 0
            result = svc.commit_fork(plan)
            new_sid = ctx.current_session_id
            assert result.cursor == 0, backend
            assert result.forked_from_event_id == first_user["event_id"]
            assert result.forked_at_seq == 1
            raw_target = _raw_events(ctx.session_mgr, new_sid)
            assert len(raw_target) == 1, (backend, raw_target)
            epoch_ev = raw_target[0]
            assert epoch_ev["seq"] == 1
            assert epoch_ev["kind"] == "epoch"
            payload = epoch_ev["payload"]
            assert payload["system"] == "s", (backend, payload)
            assert payload["tools"] == []
            assert payload["epoch_id"] == Epoch.create("s", []).epoch_id
            meta = next(m for m in ctx.session_mgr.list_sessions()
                        if m.session_id == new_sid)
            assert meta.message_count == 0, backend
            assert meta.count_is_estimate is False, backend
            assert meta.forked_from_event_id == first_user["event_id"]
            assert meta.forked_at_seq == 1
            loaded = ctx.session_mgr.load_window(new_sid)
            assert loaded is not None
            try:
                assert loaded["checkpoint"].get("usage_ledger") == {}
                assert int((loaded.get("cost_data") or {}).get(
                    "total", {}).get("input_tokens") or 0) == 0
            finally:
                _close_archive_quiet(loaded)
            loaded_at = ctx.session_mgr.load_window_at(new_sid, 1)
            at_events = copy.deepcopy(loaded_at["events"])
            _close_archive_quiet(loaded_at)
            assert [e["event_id"] for e in at_events] == [
                epoch_ev["event_id"]]
            assert [ev.event_id for ev in ctx.context.events] == [
                epoch_ev["event_id"]]
            assert not [
                m for m in ctx.context.build_messages(mark_sent=False)
                if m.get("role") in ("user", "assistant", "tool")]
            ctx.context.add_user("new-u")
            ctx.context.add_assistant(Turn(
                role="assistant", parts=[Part(type="text", text="new-a")]))
            ctx.context.flush_event_journal()
            raw_after = _raw_events(ctx.session_mgr, new_sid)
            assert [int(e["seq"]) for e in raw_after] == [1, 2, 3], (
                backend, [e["seq"] for e in raw_after])
            reloaded = ctx.session_mgr.load_window(new_sid)
            assert reloaded is not None
            try:
                assert [e["seq"] for e in reloaded["events"]] == [1, 2, 3]
            finally:
                _close_archive_quiet(reloaded)
            assert _raw_events(ctx.session_mgr, old_sid) == events
        finally:
            active = getattr(ctx.context, "event_journal", None)
            if active is not None:
                ctx.context.detach_event_journal()
                try:
                    active.close()
                except Exception:                       # noqa: BLE001
                    pass
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理空 prefix：规范 epoch + load_window_at(1) + 继续/重载（File/SQLite）")


def test_fork_event_physical_nested_children_remap_and_active_skip():
    """event 物理 fork：嵌套 terminal children 递归 clone/remap；active 跳过。"""
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    work = tempfile.mkdtemp(prefix="branch_evt_nested_child_")
    try:
        store = FileSessionStore(sessions_dir(work))
        ctx = _ctx(work, store=store)
        _emit(ctx)
        c = ctx.context
        c.add_user("u0")
        c.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="a0")]))
        grand = "grand-evt-1"
        _write_task_child(store, grand, "child-evt-1", "ok", "grand work")
        child = "child-evt-1"
        cj = EventJournal(store.sessions_dir, child)
        child_ctx = ContextManager("childsys")
        child_ctx.attach_event_journal(cj)
        child_ctx.ensure_epoch("childsys", [])
        child_ctx.add_user("child work")
        child_ctx.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="child done")]))
        child_ctx.append_control("sys_subagent_result", {
            "session_id": grand, "subagent_id": grand, "status": "ok",
            "depth": 1, "usage": None, "cost": None}, critical=True)
        child_ctx.flush_event_journal()
        store.save_index(
            child, name="child work", system_prompt="childsys",
            system_spec=prompt_spec_dict("childsys"), cost_data={},
            checkpoint={"agent_type": "subagent", "parent": "s1",
                        "root": "s1", "lineage": ["s1"],
                        "status": "ok", "usage_ledger": {}},
            message_count=2, count_is_estimate=False)
        child_ctx.detach_event_journal()
        cj.close()
        active_child = "child-evt-live"
        _write_task_child(store, active_child, "s1", "ok", "live work")
        c.append_control("sys_subagent_result", {
            "session_id": child, "subagent_id": child, "status": "ok",
            "depth": 1, "usage": None, "cost": None}, critical=True)
        c.append_control("sys_subagent_result", {
            "session_id": active_child,
            "subagent_id": active_child, "status": "ok",
            "depth": 1, "usage": None, "cost": None}, critical=True)
        c.add_user("u1")
        c.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="a1")]))
        c.add_user("u2")
        old_sid = ctx.current_session_id
        ctx.subagent_mgr = SimpleNamespace(
            list_active=lambda: [{"subagent_id": active_child}])
        events = _raw_events(store, old_sid)
        users = [e for e in events if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role") == "user"]
        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_event(old_sid, users[-1]["event_id"])
        result = svc.commit_fork(plan)
        new_sid = ctx.current_session_id
        assert result.cursor > 0
        target_events = _raw_events(store, new_sid)
        result_ctrl = [
            e for e in target_events
            if e["kind"] == "sys_subagent_result"]
        assert len(result_ctrl) == 2
        remapped = {
            str((e["payload"] or {}).get("session_id"))
            for e in result_ctrl}
        assert child not in remapped
        assert active_child in remapped, remapped
        new_child = next(
            sid for sid in remapped if sid not in (child, active_child))
        copied_child = store.load_window(new_child)
        assert copied_child is not None
        try:
            cp = copied_child["checkpoint"]
            assert cp.get("parent") == new_sid
            assert cp.get("root") == old_sid
            assert cp.get("lineage") == [new_sid]
            grand_refs = [
                e for e in copied_child["events"]
                if e["kind"] == "sys_subagent_result"]
            assert len(grand_refs) == 1
            new_grand = str(
                (grand_refs[0]["payload"] or {}).get("session_id"))
            assert new_grand not in (grand, child, active_child)
            assert (grand_refs[0]["payload"] or {}).get(
                "subagent_id") == new_grand
        finally:
            _close_archive_quiet(copied_child)
        copied_grand = store.load_window(new_grand)
        assert copied_grand is not None
        try:
            gcp = copied_grand["checkpoint"]
            assert gcp.get("parent") == new_child
            assert gcp.get("root") == old_sid
            assert gcp.get("lineage") == [new_sid, new_child]
        finally:
            _close_archive_quiet(copied_grand)
        assert store.load_detail(grand)["meta"].name == "grand work"
        assert store.load_detail(child)["meta"].name == "child work"
        active_meta = store.load_detail(active_child)["checkpoint"]
        assert active_meta.get("parent") == "s1"
        assert store.load_detail(active_child)["meta"].name == "live work"
    finally:
        active = getattr(ctx.context, "event_journal", None)
        if active is not None:
            ctx.context.detach_event_journal()
            active.close()
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ event 物理 fork：嵌套 terminal children 递归 clone/remap + active skip")


def test_fork_physical_hardening_concurrent_append_boundaries():
    """并发 append：head 不接受未来事件快照；event 前缀排除未来事件；refs 限定快照边界。"""
    from unittest import mock

    import deeparche.product.orch.session_store as store_mod
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import (
        BranchPlanStale,
        SessionBranchService,
    )
    from deeparche.product.orch.session_store import (
        make_legacy_file_store,
        make_session_store,
    )

    def _user_turn_events(events: list[dict]) -> list[dict]:
        out = []
        for ev in events:
            if ev.get("kind") != "turn":
                continue
            turn = (ev.get("payload") or {}).get("turn") or {}
            if turn.get("role") == "user":
                out.append(ev)
        return out

    work = tempfile.mkdtemp(prefix="branch_phys_conc_event_")
    work2 = tempfile.mkdtemp(prefix="branch_phys_conc_refs_")
    ctx = ctx2 = None
    try:
        store = make_session_store(sessions_dir(work))
        ctx = _ctx(work, store=store)
        _emit(ctx)
        _seed(ctx, 3)
        old_sid = ctx.current_session_id
        save_session(ctx, name="源并发")
        ctx.context.flush_event_journal()
        base_events = _raw_events(store, old_sid)

        # 1) head clone 期间源并发 append：必须 stale fail-visible，不得静默带入未来事件。
        orig_clone = ctx.session_mgr.clone_session_storage
        injected = {"head": False}

        def _clone_append_head(src, dst, *, through_seq=None):
            if through_seq is None and not injected["head"]:
                injected["head"] = True
                ctx.context.add_user("head-race-future")
                ctx.context.flush_event_journal()
            return orig_clone(src, dst, through_seq=through_seq)

        with mock.patch.object(ctx.session_mgr, "clone_session_storage",
                               side_effect=_clone_append_head):
            svc = SessionBranchService(ctx)
            plan = svc.plan_fork_head(old_sid)
            try:
                svc.commit_fork(plan)
            except BranchPlanStale as exc:
                assert "并发" in str(exc) or "已变化" in str(exc), exc
            else:
                raise AssertionError("head 并发 append 必须判定计划过期")
        assert ctx.current_session_id == old_sid
        assert {m.session_id for m in store.list_sessions()} == {old_sid}
        sdir = Path(store.sessions_dir)
        assert not [p for p in sdir.iterdir()
                    if p.name.startswith(".staging-")], "失败后 staging 残留"
        after_head = _raw_events(store, old_sid)
        assert len(after_head) == len(base_events) + 1
        assert "head-race-future" in json.dumps(
            after_head, ensure_ascii=False)
        # 源 journal 仍可写
        ctx.context.add_user("after-head-race")
        ctx.context.flush_event_journal()

        # 2) event clone 期间源并发 append：prefix 只能含 boundary 以内事件。
        events_now = _raw_events(store, old_sid)
        users = _user_turn_events(events_now)
        assert len(users) >= 2
        svc = SessionBranchService(ctx)
        plan = svc.plan_fork_event(old_sid, users[1]["event_id"])
        boundary = int(plan.cut.target_seq)
        expected_ids = [e["event_id"] for e in events_now
                        if int(e["seq"]) <= boundary]
        orig_clone = ctx.session_mgr.clone_session_storage
        injected["event"] = False

        def _clone_append_event(src, dst, *, through_seq=None):
            if through_seq is not None and not injected["event"]:
                injected["event"] = True
                ctx.context.add_user("event-race-future")
                ctx.context.flush_event_journal()
            return orig_clone(src, dst, through_seq=through_seq)

        with mock.patch.object(ctx.session_mgr, "clone_session_storage",
                               side_effect=_clone_append_event):
            result = svc.commit_fork(plan)
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        target_events = _raw_events(store, new_sid)
        assert [e["event_id"] for e in target_events] == expected_ids
        assert "event-race-future" not in json.dumps(
            target_events, ensure_ascii=False)
        source_events = _raw_events(store, old_sid)
        assert "event-race-future" in json.dumps(
            source_events, ensure_ascii=False), "源并发 append 应保留"
        assert max(int(e["seq"]) for e in target_events) == boundary
        assert int(result.cursor) == boundary
        # target 继续写：seq 接着 prefix 边界，而不是跳到源未来 seq
        ctx.context.add_user("target-after-race")
        ctx.context.flush_event_journal()
        target_after = _raw_events(store, new_sid)
        assert max(int(e["seq"]) for e in target_after) == boundary + 1

        # 3) head clone 之后、task refs 查询前源并发 append（带子会话引用）：
        #    目标快照不含未来事件，也不得复制未来事件引用的 child。
        store2 = make_legacy_file_store(sessions_dir(work2))
        ctx2 = _ctx(work2, store=store2)
        _emit(ctx2)
        _seed(ctx2, 2)
        old_sid2 = ctx2.current_session_id
        child_future = "sub-conc-future-1"
        _write_task_child(store2, child_future, old_sid2, "ok",
                          "future child")
        save_session(ctx2, name="源引用边界")
        ctx2.context.flush_event_journal()
        prefix2 = _raw_events(store2, old_sid2)
        child_before = {
            e.rel: e.path.read_bytes()
            for e in store2.session_entries(child_future)
        }
        orig_fork_state = store_mod.fork_session_state
        state_calls = {"n": 0}

        def _fork_state_append(sdir_arg, old_arg, new_arg, **kwargs):
            if state_calls["n"] == 0:
                state_calls["n"] += 1
                ctx2.context.add_user("head-ref-future")
                ctx2.context.append_control("sys_subagent_result", {
                    "session_id": child_future,
                    "subagent_id": child_future, "status": "ok",
                    "depth": 1, "usage": None, "cost": None,
                }, critical=True)
                ctx2.context.flush_event_journal()
            return orig_fork_state(
                sdir_arg, old_arg, new_arg, **kwargs)

        with mock.patch.object(store_mod, "fork_session_state",
                               side_effect=_fork_state_append):
            svc2 = SessionBranchService(ctx2)
            svc2.commit_fork(svc2.plan_fork_head(old_sid2))
        new_sid2 = ctx2.current_session_id
        assert new_sid2 != old_sid2
        target2 = _raw_events(store2, new_sid2)
        assert [e["event_id"] for e in target2] == [
            e["event_id"] for e in prefix2]
        assert "head-ref-future" not in json.dumps(
            target2, ensure_ascii=False)
        sessions2 = {m.session_id for m in store2.list_sessions()}
        assert sessions2 == {old_sid2, child_future, new_sid2}, (
            sessions2, "未来事件引用的 child 不得被复制")
        assert {
            e.rel: e.path.read_bytes()
            for e in store2.session_entries(child_future)
        } == child_before
        source2 = _raw_events(store2, old_sid2)
        assert "head-ref-future" in json.dumps(
            source2, ensure_ascii=False)
    finally:
        for c in (ctx2, ctx):
            if c is None:
                continue
            active = getattr(c.context, "event_journal", None)
            if active is not None:
                c.context.detach_event_journal()
                active.close()
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
        _sh.rmtree(work2, ignore_errors=True)
    print("✅ fork 物理硬化：并发 append 边界/未来事件不可见/refs 限定快照")


def test_fork_physical_hardening_conflict_meta_and_locks():
    """失败矩阵：目标冲突不删既有会话；meta 写失败清理；源 lease/锁不变。"""
    from unittest import mock

    from deeparche.orch.session_lock import SessionLease
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import SessionBranchService
    from deeparche.product.orch.session_store import (
        make_legacy_file_store,
        make_session_store,
    )

    def _users(events: list[dict]) -> list[dict]:
        out = []
        for ev in events:
            if ev.get("kind") != "turn":
                continue
            if ((ev.get("payload") or {}).get("turn") or {}).get(
                    "role") == "user":
                out.append(ev)
        return out

    for backend in ("file", "sqlite"):
        work = tempfile.mkdtemp(prefix=f"branch_phys_fail_{backend}_")
        ctx = None
        src_lease = other_lease = None
        try:
            if backend == "sqlite":
                store = make_session_store(sessions_dir(work))
            else:
                store = make_legacy_file_store(sessions_dir(work))
            ctx = _ctx(work, store=store)
            _emit(ctx)
            _seed(ctx, 2)
            old_sid = ctx.current_session_id
            save_session(ctx, name="源失败矩阵")
            ctx.context.flush_event_journal()
            src_lease = store.acquire_writer(old_sid)
            other_lease = SessionLease.acquire(store.sessions_dir,
                                               "other-lock")
            sdir = Path(store.sessions_dir)
            owner = sdir / ".locks" / old_sid / "writer.json"
            other_owner = sdir / ".locks" / "other-lock" / "writer.json"
            owner_before = owner.read_bytes()
            lock_files_before = {
                p.name: p.stat().st_size for p in owner.parent.iterdir()
                if p.is_file()
            }
            other_before = other_owner.read_bytes()
            other_files_before = {
                p.name: p.stat().st_size
                for p in other_owner.parent.iterdir() if p.is_file()
            }
            before_sessions = {m.session_id for m in store.list_sessions()}
            old_entries = {
                e.rel: e.path.read_bytes()
                for e in store.session_entries(old_sid)
            }

            def _assert_clean(label: str) -> None:
                assert ctx.current_session_id == old_sid, label
                assert {m.session_id for m in store.list_sessions()} == (
                    before_sessions), (label, "会话集合变化")
                assert {
                    e.rel: e.path.read_bytes()
                    for e in store.session_entries(old_sid)
                } == old_entries, (label, "源会话产物被修改")
                assert owner.read_bytes() == owner_before, (
                    label, "源 lease owner 被修改")
                assert {
                    p.name: p.stat().st_size
                    for p in owner.parent.iterdir() if p.is_file()
                } == lock_files_before, (label, ".locks 被修改")
                assert other_owner.read_bytes() == other_before, label
                assert {
                    p.name: p.stat().st_size
                    for p in other_owner.parent.iterdir() if p.is_file()
                } == other_files_before, label
                assert store.writer_lease(old_sid) is not None, (
                    label, "源 lease 被释放")
                assert not [p for p in sdir.iterdir()
                            if p.name.startswith(".staging-")], (
                    label, "staging 残留")
                assert {p.name for p in sdir.iterdir()} <= (
                    before_sessions | {".locks"}), (
                    label, {p.name for p in sdir.iterdir()})

            def _plans(kind: str):
                svc = SessionBranchService(ctx)
                if kind == "head":
                    return svc, svc.plan_fork_head(old_sid)
                users = _users(_raw_events(store, old_sid))
                assert len(users) >= 2
                return svc, svc.plan_fork_event(
                    old_sid, users[1]["event_id"])

            # 1) 目标冲突（new_session_id 撞既有会话 id）：不得删除既有会话。
            for kind in ("head", "event"):
                with mock.patch("deeparche.orch.session.new_session_id",
                                return_value=old_sid):
                    svc, plan = _plans(kind)
                    try:
                        svc.commit_fork(plan)
                    except FileExistsError:
                        pass
                    else:
                        raise AssertionError(
                            f"{backend}/{kind} 目标冲突未 fail-visible")
                _assert_clean(f"{backend}-conflict-{kind}")

            # 2) meta/索引写失败（staging 已克隆并改写后）：清理全部新产物。
            for kind in ("head", "event"):
                if backend == "sqlite":
                    patcher = mock.patch(
                        "deeparche.orch.sqlite_session._write_meta_atomic",
                        side_effect=RuntimeError(
                            f"inject meta-{backend}-{kind}"))
                else:
                    patcher = mock.patch.object(
                        ctx.session_mgr, "rewrite_staged_session",
                        side_effect=RuntimeError(
                            f"inject meta-{backend}-{kind}"))
                with patcher:
                    svc, plan = _plans(kind)
                    try:
                        svc.commit_fork(plan)
                    except RuntimeError as exc:
                        assert "inject meta" in str(exc), exc
                    else:
                        raise AssertionError(
                            f"{backend}/{kind} meta 注入失败未传播")
                _assert_clean(f"{backend}-meta-{kind}")

            # 源会话与旧 journal 仍可写
            ctx.context.add_user("after-conflict-meta")
            ctx.context.flush_event_journal()
        finally:
            if other_lease is not None:
                other_lease.release()
            if src_lease is not None:
                src_lease.release()
            if ctx is not None:
                active = getattr(ctx.context, "event_journal", None)
                if active is not None:
                    ctx.context.detach_event_journal()
                    active.close()
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)
    print("✅ fork 物理硬化：目标冲突/meta 失败清理 + 源 lease/锁不变")


def test_fork_physical_hardening_attachment_lock_not_copied():
    """fork 不复制附件锁文件/未完成 part 临时文件；元数据仍 rebase。"""
    import shutil

    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.actions.session import cmd_sessions_fork
    from deeparche.product.orch.input_attachment import (
        LOCK_FILENAME,
        InputAttachmentService,
    )
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = tempfile.mkdtemp(prefix="branch_phys_att_lock_")
    ctx = None
    try:
        store = make_session_store(sessions_dir(work))
        ctx = _ctx(work, store=store)
        _emit(ctx)
        _seed(ctx, 1)
        old_sid = ctx.current_session_id
        save_session(ctx, name="源附件锁")
        svc = InputAttachmentService(work)
        att = svc.attach(old_sid, "note.txt", "text/plain", b"payload")
        uploads = sessions_dir(work) / old_sid / "attachments" / "uploads"
        src_lock = uploads / LOCK_FILENAME
        assert src_lock.is_file(), "夹具应生成附件锁文件"
        lock_bytes = src_lock.read_bytes()
        # 模拟未完成 part 临时文件（不应被 fork 复制）
        part_file = uploads / ".part-123-upload"
        part_file.write_bytes(b"partial")
        result = cmd_sessions_fork(ctx, [])
        assert result.ok, result
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        new_uploads = (sessions_dir(work) / new_sid / "attachments"
                       / "uploads")
        assert not (new_uploads / LOCK_FILENAME).exists(), (
            "fork 不得复制附件锁")
        assert not (new_uploads / ".part-123-upload").exists(), (
            "fork 不得复制未完成 part 文件")
        assert src_lock.is_file() and src_lock.read_bytes() == lock_bytes
        assert part_file.is_file()
        src_att = Path(work) / att.workspace_relative_path
        att_rel = src_att.relative_to(sessions_dir(work) / old_sid)
        fork_att = sessions_dir(work) / new_sid / att_rel
        assert fork_att.is_file() and fork_att.read_bytes() == b"payload"
        assert src_att.is_file() and src_att.read_bytes() == b"payload"
    finally:
        if ctx is not None:
            active = getattr(ctx.context, "event_journal", None)
            if active is not None:
                ctx.context.detach_event_journal()
                active.close()
        shutil.rmtree(work, ignore_errors=True)
    print("✅ fork 物理硬化：附件锁/part 临时文件不复制，源锁保留")


def test_revert_plan_index_error_cache_and_stale_visible():
    """OUT-000727 收尾：plan stale / cut 缓存稳定 / 缺失索引错误可见。"""
    import sqlite3

    from deeparche.orch.session import SessionIndexUnsupported
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_branch import (
        BranchPlanStale, SessionBranchService)
    from deeparche.product.orch.session_store import make_session_store

    work = tempfile.mkdtemp(prefix="rev_plan_closeout_")
    ctx = None
    try:
        store = make_session_store(sessions_dir(work))
        ctx = _ctx(work, store=store)
        _emit(ctx)
        _seed(ctx, 3)
        sid = ctx.current_session_id
        svc = SessionBranchService(ctx)
        plan = svc.plan_revert_turn(sid, 1, "context")
        cached_messages = int(plan.cut.messages)
        assert cached_messages > 0, cached_messages
        seq_before = max(int(ev.seq) for ev in ctx.context.events)
        # plan 生成后追加事件：预览缓存保持计划时值，commit 必须 stale
        ctx.context.add_user("after-plan-stale")
        ctx.context.flush_event_journal()
        assert int(plan.cut.messages) == cached_messages
        try:
            svc.commit_revert(plan)
        except BranchPlanStale as exc:
            assert exc.code == "stale_view_epoch"
        else:
            raise AssertionError("plan 后追加事件未 stale")
        assert not list(ctx.session.checkpoint.get("revert_stack") or [])
        assert max(int(ev.seq) for ev in ctx.context.events) == seq_before + 1
        ctx.context.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text="after-plan-a")]))
        ctx.context.flush_event_journal()
        raw = [dict(ev) if isinstance(ev, dict) else ev
               for ev in ctx.context.event_journal.iter_events()]
        users = [r for r in _visible(raw)
                 if r.kind == "turn" and r.role == "user"]
        assert users, "应有可见 user target"
        target_eid = users[0].event_id
        # 缺失 SQLite D 类目标索引 ⇒ plan/resolve 必须 fail-visible（不静默）
        db_path = sessions_dir(work) / sid / "session.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("DROP INDEX idx_events_user_target_seq")
            con.commit()
        finally:
            con.close()
        seq_missing = max(int(ev.seq) for ev in ctx.context.events)
        for fn in (lambda: svc.resolve_turn(sid, 1),
                   lambda: svc.plan_revert_turn(sid, 1, "context")):
            try:
                fn()
            except SessionIndexUnsupported as exc:
                assert "idx_events_user_target_seq" in str(exc), exc
            else:
                raise AssertionError("缺失 D 类目标索引未 fail-visible")
        assert max(int(ev.seq) for ev in ctx.context.events) == seq_missing
        # 可写 journal 显式 rebuild_index 从 events 重建，随后恢复可用
        ctx.context.event_journal.rebuild_index()
        plan_after = svc.plan_revert_turn(sid, 1, "context")
        assert plan_after.cut.target_user_event_id in {
            r.event_id for r in users}
        # T3：诊断 plan 不提交 ⇒ abort 释放 fence（后续 plan 不再 Busy）。
        svc.abort_branch_plan(plan_after)
        # journal 索引读取异常必须冒泡可见（branch_info / plan event）
        class _BrokenKindsJournal:
            def __init__(self, inner):
                self._inner = inner

            def iter_events(self, *args, **kwargs):
                raise AssertionError("收尾路径不得调用全量 iter_events")

            def iter_events_by_kinds(self, kinds, *args, **kwargs):
                raise RuntimeError(
                    f"injected index error: {tuple(kinds)}")

            def __getattr__(self, name):
                return getattr(self._inner, name)

        real = ctx.context.event_journal
        broken = _BrokenKindsJournal(real)
        ctx.context.detach_event_journal()
        ctx.context.attach_event_journal(broken, sync=False)
        try:
            for fn in (lambda: svc.branch_info(sid),
                       lambda: svc.plan_revert_event(
                           sid, target_eid, "context")):
                try:
                    fn()
                except RuntimeError as exc:
                    assert "injected index error" in str(exc), exc
                else:
                    raise AssertionError("索引读取异常被吞")
        finally:
            ctx.context.detach_event_journal()
            ctx.context.attach_event_journal(real, sync=False)
        # reset 改变 view_epoch（同时追加事件）⇒ 既有 plan 仍 stale
        plan_epoch = svc.plan_revert_turn(sid, 1, "context")
        ctx.context.append_control("sys_reset", {}, critical=True)
        ctx.context.flush_event_journal()
        try:
            svc.commit_revert(plan_epoch)
        except BranchPlanStale as exc:
            assert exc.code == "stale_view_epoch"
        else:
            raise AssertionError("reset 后 plan 未 stale")
        assert not list(ctx.session.checkpoint.get("revert_stack") or [])
    finally:
        if ctx is not None:
            active = getattr(ctx.context, "event_journal", None)
            if active is not None:
                ctx.context.detach_event_journal()
                try:
                    active.close()
                except Exception:                       # noqa: BLE001
                    pass
        import shutil as _sh
        _sh.rmtree(work, ignore_errors=True)
    print("✅ revert 收尾：plan stale/cut 缓存稳定/缺失 D 索引与索引异常可见")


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
        test_fork_attachment_copy_failure_cleans_all_new_products,
        test_fork_event_rejects_half_closed_tool_call,
        test_fork_copies_and_remaps_terminated_task_child,
        test_fork_failure_rolls_back_new_session,
        test_pending_session_keeps_legacy_errors_and_old_commands_absent,
        test_api_revert_plan_commit_undo_and_info,
        test_api_event_fork_targets_include_inherited_prefix_user_turns,
        test_user_only_event_target_and_sys_branch_selected_fields,
        test_checkpoint_keeps_savepoint_semantics,
        test_old_branch_without_user_fields_still_projects,
        test_fork_with_product_sqlite_store,
        test_fork_head_physical_runtime_normal_load_and_no_full_scan,
        test_fork_head_physical_failure_injection_cleans_all,
        test_fork_plan_indexed_oracle_equivalence_and_visibility_matrix,
        test_fork_plan_indexed_no_full_iter_events_and_bounded_cut_count,
        test_revert_branch_read_path_indexed_oracle_and_guards,
        test_segment_files_journal_fallback_indexed_oracle_and_errors,
        test_branch_info_indexed_fork_costs_and_guard,
        test_fork_event_physical_prefix_durable_and_runtime_equivalence,
        test_fork_event_physical_control_visibility_and_hidden_tool,
        test_fork_event_physical_windowed_prefix_and_normal_load,
        test_fork_event_physical_sqlite_no_full_scan_spies,
        test_fork_event_physical_sqlite_failure_injection_cleans_all,
        test_fork_event_physical_empty_prefix_epoch_file_and_sqlite,
        test_fork_event_physical_nested_children_remap_and_active_skip,
        test_fork_physical_hardening_concurrent_append_boundaries,
        test_fork_physical_hardening_conflict_meta_and_locks,
        test_fork_physical_hardening_attachment_lock_not_copied,
        test_revert_plan_index_error_cache_and_stale_visible,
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
