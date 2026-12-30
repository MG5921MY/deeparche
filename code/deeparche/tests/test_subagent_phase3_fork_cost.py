#!/usr/bin/env python3
"""阶段3（OUT-000871）：fork A（共享子会话/.state 快照）+ 共享 lease 并发 +
成本独立记账（父仅自身 / child 独立 / 旧 sys 事件不读）验收测试。"""

import copy
import json
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import Part, StreamEvent, Turn, Usage  # noqa: E402
from deeparche.llm.pricing import CostTracker, ModelPricing  # noqa: E402
from deeparche.orch.session_lock import SessionBusy  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig,
    SubAgentManager,
    SubAgentPolicy,
)
from deeparche.orch.transcript import DisplayProjector, turn_dicts  # noqa: E402
from deeparche.product.orch.actions.base import save_session  # noqa: E402
from deeparche.product.orch.actions.session import (  # noqa: E402
    cmd_cost, cmd_sessions_fork,
)
from deeparche.product.orch.app import register_subagent_tool  # noqa: E402
from deeparche.product.orch.cost_view import (  # noqa: E402
    derive_child_cost, roster_child_cost_rows, subagent_cost_entries,
)
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402
from deeparche.tests.support.state_fixture import state_store_for  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler  # noqa: E402
from deeparche.tests.test_commands_side_effects import make_ctx  # noqa: E402
from deeparche.product.api.runtime import CostRuntime  # noqa: E402


def _ctx(work, store=None):
    ctx = make_ctx(work, confirm_result=True, with_snapshot=True,
                   store=store)
    ctx.emit = lambda text, level="info": None
    return ctx


def _seed(ctx, pairs=2):
    for i in range(pairs):
        ctx.context.add_user(f"u{i}")
        ctx.context.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text=f"a{i}")]))
    ctx.context.flush_event_journal()
    ctx.messages_log[:] = turn_dicts(
        DisplayProjector.project(ctx.context.events))
    return [dict(ev) if isinstance(ev, dict) else ev
            for ev in ctx.context.event_journal.iter_events()]


def _product_mgr(work, store, sid):
    tools = ToolRegistry()
    loop = AgentLoop(llm=None, context=ContextManager("sys"), tools=tools)
    deps = with_assembler(
        parent_loop=loop, parent_registry=tools, session_mgr=store,
        parent_session_id=sid, session_id=sid, work_dir=str(work),
        providers={}, toml_config={}, cost_presets={})
    mgr = SubAgentManager(
        deps, SubAgentPolicy(configs={
            "all": SubAgentConfig(name="all", description="全")}))
    reg = ToolRegistry()
    register_subagent_tool(reg, mgr, providers={}, toml_config={},
                           cost_presets={}, work_dir=str(work))
    return mgr, reg, getattr(mgr, "_product_subagent_backend", None)


def _new_subagent_session(store, sid):
    write_event_session(
        store, sid, "子 system",
        [{"role": "user", "content": "child hi"}],
        name=f"子会话 {sid}",
        checkpoint={"agent_type": "subagent", "agent": "all",
                    "revert_stack": []})


class _GatedLLM:
    def __init__(self, gate):
        self.gate = gate
        self.entered = threading.Event()
        self.calls = 0

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        self.entered.set()
        self.gate.wait(timeout=10)
        yield StreamEvent(type="text", delta="fork分支完成")
        yield StreamEvent(type="done", content="fork分支完成")


class _ReplyLLM:
    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="B接续完成")
        yield StreamEvent(type="done", content="B接续完成")


class _ErrorLLM:
    def stream(self, messages, tools=None, capabilities=None):
        yield StreamEvent(type="text", delta="异常前部分")
        raise RuntimeError("fork branch provider boom")


def _gated_mgr(work, store, sid, llm):
    tools = ToolRegistry()
    loop = AgentLoop(llm=llm, context=ContextManager("sys"), tools=tools)
    deps = with_assembler(
        parent_loop=loop, parent_registry=tools, session_mgr=store,
        parent_session_id=sid, session_id=sid, work_dir=str(work),
        providers={}, toml_config={}, cost_presets={})
    mgr = SubAgentManager(
        deps, SubAgentPolicy(configs={
            "all": SubAgentConfig(name="all", description="全",
                                  persistent=True)}))
    reg = ToolRegistry()
    register_subagent_tool(reg, mgr, providers={}, toml_config={},
                           cost_presets={}, work_dir=str(work))
    return mgr, getattr(mgr, "_product_subagent_backend", None)


# ---------------------------------------------------------------- fork A

def test_fork_a_state_snapshot_and_parent_fork_isolation():
    """fork A：.state 名单(adopted/total_calls)快照复制；父子后续 add 互不影响。"""
    work = Path(tempfile.mkdtemp(prefix="p3_fork_a_"))
    try:
        store = make_session_store(sessions_dir(work))
        ctx = _ctx(str(work), store)
        _seed(ctx)
        ctx.context.add_user("last")
        ctx.context.flush_event_journal()
        save_session(ctx, name="父会话")
        old_sid = ctx.current_session_id
        _new_subagent_session(store, "ses-shared-1")
        pmgr, _preg, pbackend = _product_mgr(work, store, old_sid)
        pbackend.add_roster_entry("ses-shared-1", "共享快照")
        parent_state = state_store_for(
            str(work), old_sid, "subagent")
        data = parent_state.read("subagent")
        data["total_calls"] = 2
        parent_state.write("subagent", data)
        before_ids = {m.session_id for m in store.list_sessions()}

        res = cmd_sessions_fork(ctx, [])
        assert res.ok, res
        new_sid = ctx.current_session_id
        after_ids = {m.session_id for m in store.list_sessions()}
        assert after_ids == before_ids | {new_sid}, (before_ids, after_ids)

        # fork .state 名单快照：adopted + label + total_calls 完整复制
        fork_state = state_store_for(str(work), new_sid, "subagent")
        fork_data = fork_state.read("subagent")
        assert fork_data == data, fork_data
        assert fork_data["total_calls"] == 2
        assert fork_data["entries"]["ses-shared-1"]["status"] == "adopted"
        assert fork_data["entries"]["ses-shared-1"]["label"] == "共享快照"

        # fork 独立运行时（新 store 实例/新 manager/产品 backend）
        store2 = make_session_store(sessions_dir(work))
        fmgr, _freg, fbackend = _product_mgr(work, store2, new_sid)
        assert any(e["subagent_id"] == "ses-shared-1"
                   for e in fbackend.subagent_list()["entries"])
        _new_subagent_session(store, "ses-parent-new")
        _new_subagent_session(store, "ses-fork-new")

        # 父新增：只写父 .state；fork 名单不受影响
        pbackend.add_roster_entry("ses-parent-new", "父新增")
        assert any(e["subagent_id"] == "ses-parent-new"
                   for e in pbackend.subagent_list()["entries"])
        assert not any(e["subagent_id"] == "ses-parent-new"
                       for e in fbackend.subagent_list()["entries"])
        # fork 新增：只写 fork .state；父名单不受影响
        fbackend.add_roster_entry("ses-fork-new", "fork新增")
        assert any(e["subagent_id"] == "ses-fork-new"
                   for e in fbackend.subagent_list()["entries"])
        assert not any(e["subagent_id"] == "ses-fork-new"
                       for e in pbackend.subagent_list()["entries"])
        # 共享原 subagent_id；add 不计 total_calls；后续 update 互不影响
        assert data["entries"]["ses-shared-1"]["label"] == "共享快照"
        fbackend.subagent_update("ses-shared-1", "fork改")
        assert fbackend.subagent_status("ses-shared-1")["label"] == "fork改"
        assert pbackend.subagent_status("ses-shared-1")["label"] == "共享快照"
        for st in (parent_state, fork_state):
            assert st.read("subagent")["total_calls"] == 2
        print("✅ fork A：.state 快照复制（adopted/total_calls）+ 父子新增/更新隔离")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def test_fork_event_cut_copies_full_state_not_trimmed():
    """event-cut fork：`.state` 名单整份复制（不按事件边界裁剪）。"""
    work = Path(tempfile.mkdtemp(prefix="p3_fork_cut_"))
    try:
        store = make_session_store(sessions_dir(work))
        ctx = _ctx(str(work), store)
        events = _seed(ctx, pairs=2)
        ctx.context.flush_event_journal()
        save_session(ctx, name="event-cut父会话")
        old_sid = ctx.current_session_id
        _new_subagent_session(store, "ses-cut-1")
        _pmgr, _reg, pbackend = _product_mgr(work, store, old_sid)
        pbackend.add_roster_entry("ses-cut-1", "event-cut标签")
        st = state_store_for(str(work), old_sid, "subagent")
        data = st.read("subagent")
        data["total_calls"] = 9
        st.write("subagent", data)
        raw = events
        users = [e for e in raw if e["kind"] == "turn"
                 and (e["payload"].get("turn") or {}).get("role")
                 == "user"]
        assert len(users) >= 2
        res = cmd_sessions_fork(ctx, ["event", users[0]["event_id"]])
        assert res.ok, res
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        fork_data = state_store_for(
            str(work), new_sid, "subagent").read("subagent")
        assert fork_data == data, fork_data
        assert fork_data["total_calls"] == 9
        assert fork_data["entries"]["ses-cut-1"]["label"] == "event-cut标签"
        print("✅ event-cut fork：.state 名单/total_calls/adopted 整份快照复制（不裁剪）")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def test_shared_child_writer_lease_busy_and_reads_parallel():
    """共享子会话：写租约并发 busy fail-visible；只读/读操作可并行。"""
    work = Path(tempfile.mkdtemp(prefix="p3_shared_lease_"))
    try:
        sdir = sessions_dir(work)
        store = make_session_store(sdir)
        ctx = _ctx(str(work), store)
        _seed(ctx)
        ctx.context.add_user("last")
        ctx.context.flush_event_journal()
        save_session(ctx, name="父会话")
        old_sid = ctx.current_session_id
        child = "ses-lease-child"
        _new_subagent_session(store, child)
        _pmgr, _preg, pbackend = _product_mgr(work, store, old_sid)
        pbackend.add_roster_entry(child, "共享子")
        res = cmd_sessions_fork(ctx, [])
        assert res.ok, res
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        # fork 独立运行时（独立 store 实例，同一 sessions dir）
        store2 = make_session_store(sdir)
        _fmgr, _freg, fbackend = _product_mgr(work, store2, new_sid)

        # 父侧持有共享子会话 writer lease
        lease = store.acquire_writer(child, "parent-run-owner")
        try:
            # 第二方（fork）写尝试：SessionStore writer lease busy fail-visible
            try:
                store2.acquire_writer(child, "fork-run-owner")
            except SessionBusy:
                pass
            else:
                raise AssertionError("共享子会话第二写者必须 SessionBusy")
            # fork backend 写（delete/remove）拒绝（持写租约）
            for fn in (
                    lambda: fbackend.subagent_delete(child),
                    lambda: fbackend.subagent_remove(child)):
                try:
                    fn()
                except ValueError as exc:
                    assert "租约" in str(exc) or "busy" in str(exc).lower(), exc
                else:
                    raise AssertionError("持写租约时 delete/remove 应拒绝")
            # 读并行：名单/状态/会话记录/存储读取均成功（不取写租约）
            listed = fbackend.subagent_list()["entries"]
            assert any(e["subagent_id"] == child for e in listed), listed
            assert fbackend.subagent_status(child)["status"] == "adopted"
            sess = fbackend.subagent_session(child)
            assert sess["subagent_id"] == child and sess["messages"], sess
            assert store2.load_detail(child) is not None
            loaded = store2.load_window(child)
            assert loaded is not None
            archive = loaded.get("event_archive")
            if archive is not None:
                archive.close()
            # 父/fork 名单读写隔离仍可用（写自己的 .state 不碰共享子会话）
            fbackend.subagent_update(child, "fork标签")
            assert fbackend.subagent_status(child)["label"] == "fork标签"
            assert pbackend.subagent_status(child)["label"] == "共享子"
        finally:
            store.release_writer(child, "parent-run-owner")
        # 释放后第二方可获取租约（串行非永久锁）
        lease2 = store2.acquire_writer(child, "fork-run-owner")
        store2.release_writer(child, "fork-run-owner")
        print("✅ 共享子会话：写租约并发 busy + delete/remove 拒绝 + 只读并行/名单隔离")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- 成本独立

def test_cost_independent_no_sys_and_report_owner():
    """DEC-000130：无 sys_subagent_result 消费；父 /cost 仅自身；child 独立 owner。"""
    import deeparche.product.orch.cost_view as cost_view
    from deeparche.product.orch.actions.session import cmd_cost
    from deeparche.orch.subagent import SubAgentManager as _M

    assert not hasattr(cost_view, "derive_parent_cost")
    assert not hasattr(_M, "child_cost_entries")

    def _cost(amount):
        p = ModelPricing(input_price=amount, output_price=0.0, symbol="$")
        ct = CostTracker(pricing=p)
        ct.add(Usage(input_tokens=1_000_000), at=1.0)
        return ct.to_dict()

    child_cost = _cost(2.0)
    sm = SimpleNamespace(
        load_window=lambda sid: {"cost_data": child_cost}
        if sid == "sa-1" else None)
    entries = [{"subagent_id": "sa-1", "label": "子"}]
    rows = roster_child_cost_rows(sm, entries)
    assert rows[0]["owner"] == "subagent:sa-1"
    assert rows[0]["cost"] == 2.0 and not rows[0]["partial"], rows

    # /cost：父格式仅自身 + 子代理独立记账行；父 CostTracker 不被改动
    tracker = CostTracker(pricing=ModelPricing(
        input_price=1.0, output_price=0.0, symbol="$"))
    tracker.add(Usage(input_tokens=1000), at=1.0)
    before = copy.deepcopy(tracker.to_dict())
    output: list[str] = []
    backend = SimpleNamespace(roster_entries=lambda _sid: entries)
    host = SimpleNamespace(
        cost_tracker=tracker,
        components=SimpleNamespace(compaction=None),
        subagent_mgr=SimpleNamespace(_product_subagent_backend=backend),
        session_mgr=sm, current_session_id="parent", context=SimpleNamespace(
            events=[]),
        emit=lambda text, level="info": output.append(text))
    cmd_cost(host, "")
    text = "\n".join(output)
    assert "OWN-PARENT" not in text
    assert "子代理（独立记账）" in text and "sa-1" in text, text
    assert "2.000000" in text, text
    assert "父成本派生" not in text and "自身+子" not in text
    assert tracker.to_dict() == before, "展示 child 不得改父 CostTracker"

    # 旧 sys_subagent_result 事件不读：/cost 输出与 context.events 无关
    old_events = [{"kind": "sys_subagent_result", "payload": {
        "child_scope_id": "scope-a", "session_id": "sa-1",
        "subagent_id": "sa-1", "status": "ok",
        "usage": {"input_tokens": 999}, "cost": _cost(9.0)}}]
    host2 = SimpleNamespace(
        cost_tracker=tracker,
        components=SimpleNamespace(compaction=None),
        subagent_mgr=None, session_mgr=None, current_session_id="parent",
        context=SimpleNamespace(events=old_events),
        emit=lambda text, level="info": output.append(text))
    out2: list[str] = []
    host2.emit = lambda t, level="info": out2.append(t)
    cmd_cost(host2, "")
    assert out2 == [tracker.format_full(context_window=None)]

    # cost_report extra entries：名单 + 子会话 cost_data 派生 owner
    rt_host = SimpleNamespace(
        cost_tracker=tracker,
        _subagent_mgr=SimpleNamespace(_product_subagent_backend=backend),
        session_mgr=sm, session_id="parent", _model_calls=None,
        assembly=None, components=SimpleNamespace(cost_tracker=tracker))
    extra = CostRuntime(rt_host)._cost_extra_entries()
    assert extra and all(e.owner == "subagent:sa-1" for e in extra), extra
    assert all(str(e.entry_id).startswith("subagent:sa-1:") for e in extra)
    assert tracker.to_dict() == before
    print("✅ DEC-000130：无 sys 消费；父 /cost 仅自身；child 独立展示 + report owner")


def test_real_fork_branch_shared_child_single_active_lifecycle():
    """OUT-000875 1.5：真实 fork 分支链路——A 真实 persistent 运行共享 S 持租约时
    B list/status 保持本地快照(adopted)、resume busy、默认/force/cascade
    remove/delete 拒；A 完成/异常/取消自动收口后 B 无重启/手 release 可 resume
    成功并默认 remove 接管；A/B 每次子运行 owner 不同且不按 id 固定。"""
    work = Path(tempfile.mkdtemp(prefix="p3_fork_real_lifecycle_"))
    try:
        sdir = sessions_dir(work)
        store = make_session_store(sdir)
        ctx = _ctx(str(work), store)
        _seed(ctx)
        ctx.context.add_user("last")
        ctx.context.flush_event_journal()
        save_session(ctx, name="父A")
        old_sid = ctx.current_session_id
        shared_ids = ["ses-fork-s1", "ses-fork-s2", "ses-fork-s3"]
        for s in shared_ids:
            _new_subagent_session(store, s)
        pmgr, _preg, pbackend = _product_mgr(work, store, old_sid)
        for s in shared_ids:
            pbackend.add_roster_entry(s, f"共享 {s}")

        res = cmd_sessions_fork(ctx, [])
        assert res.ok, res
        new_sid = ctx.current_session_id
        assert new_sid != old_sid
        store2 = make_session_store(sdir)
        bmgr, bbackend = _gated_mgr(work, store2, new_sid, _ReplyLLM())
        for s in shared_ids:
            entries = bbackend.subagent_list()["entries"]
            e = next(x for x in entries if x["subagent_id"] == s)
            assert e["status"] == "adopted", e

        # ---- S1：A 同步真实运行持租约；B 本地快照/拒绝/完成接管 ----
        gate = threading.Event()
        gated = _GatedLLM(gate)
        amgr, _abackend = _gated_mgr(work, store, old_sid, gated)
        owners_a: list[tuple[str, str]] = []
        releases_a: list[tuple[str, str]] = []
        orig_acq_a = store.acquire_writer
        orig_rel_a = store.release_writer

        def _rec_acq_a(s, owner):
            owners_a.append((s, owner))
            return orig_acq_a(s, owner)

        def _rec_rel_a(s, owner):
            releases_a.append((s, owner))
            return orig_rel_a(s, owner)

        store.acquire_writer = _rec_acq_a
        store.release_writer = _rec_rel_a
        s1 = shared_ids[0]
        box: list = []
        th = threading.Thread(
            target=lambda: box.append(amgr.run_subagent(
                "A运行S1", subagent_type="all", subagent_id=s1,
                persistent=True)), daemon=True)
        th.start()
        assert gated.entered.wait(timeout=10), "A 未进入共享子代理运行"
        assert store.writer_lease(s1) is not None, "A 运行中应持有 S 租约"
        assert s1 in amgr._active

        b_state_file = sdir / new_sid / ".state" / "subagent.json"
        b_before = b_state_file.read_bytes()
        assert bbackend.subagent_status(s1)["status"] == "adopted"
        r_busy = bmgr.run_subagent(
            "B续接S1", subagent_type="all", subagent_id=s1, persistent=True)
        assert r_busy.status == "error", r_busy
        assert "session busy" in r_busy.output and "另一个运行实例" in r_busy.output, (
            r_busy.output)
        assert s1 not in bmgr._active
        assert store2.writer_lease(s1) is None
        assert b_state_file.read_bytes() == b_before, "B busy 不得写自身名单"
        for call in (
                lambda: bbackend.subagent_remove(s1),
                lambda: bbackend.subagent_delete(s1),
                lambda: bbackend.subagent_delete(s1, force=True),
                lambda: bbackend.subagent_delete(s1, cascade=True, force=True)):
            try:
                call()
            except ValueError as exc:
                assert "租约" in str(exc) or "运行" in str(exc), exc
            else:
                raise AssertionError("B 活跃共享子代理应拒绝 remove/delete")
        assert store.load_detail(s1) is not None

        gate.set()
        th.join(timeout=15)
        assert not th.is_alive(), "A S1 线程未收口"
        r_a = box[0]
        assert r_a.status == "ok", (r_a.status, r_a.output)
        assert store.writer_lease(s1) is None, "A 完成必须按子 owner 释放租约"
        assert bbackend.subagent_status(s1)["status"] == "adopted", (
            "A 子运行不得覆盖 B 本地名单快照")
        owner_a_set = {o for s, o in owners_a if s == s1}
        assert len(owner_a_set) == 1, owners_a
        owner_a = next(iter(owner_a_set))
        assert owner_a not in {s1, old_sid, new_sid}
        assert owner_a.startswith("child-"), owner_a
        assert releases_a and all(o == owner_a for s, o in releases_a if s == s1), (
            releases_a)

        owners_b: list[tuple[str, str]] = []
        releases_b: list[tuple[str, str]] = []
        orig_acq_b = store2.acquire_writer
        orig_rel_b = store2.release_writer

        def _rec_acq_b(s, owner):
            owners_b.append((s, owner))
            return orig_acq_b(s, owner)

        def _rec_rel_b(s, owner):
            releases_b.append((s, owner))
            return orig_rel_b(s, owner)

        store2.acquire_writer = _rec_acq_b
        store2.release_writer = _rec_rel_b
        r_b_ok = bmgr.run_subagent(
            "B接续成功", subagent_type="all", subagent_id=s1, persistent=True)
        assert r_b_ok.status == "ok", r_b_ok.output
        assert store2.writer_lease(s1) is None
        owner_b_set = {o for s, o in owners_b if s == s1}
        assert len(owner_b_set) == 1, owners_b
        owner_b = next(iter(owner_b_set))
        assert owner_b != owner_a, "每次子运行实例必须新 owner"
        assert owner_b not in {s1, old_sid, new_sid}
        assert owner_b.startswith("child-"), owner_b
        assert releases_b and all(o == owner_b for s, o in releases_b if s == s1), (
            releases_b)
        assert bbackend.subagent_status(s1)["status"] == "completed"
        rem = bbackend.subagent_remove(s1)
        assert rem.get("removed") is True
        try:
            bbackend.subagent_status(s1)
        except ValueError:
            pass
        else:
            raise AssertionError("B 完成默认 remove 后应移出名单")
        assert store.load_detail(s1) is not None, "remove 只移名单不删目录"

        # ---- S2：A 异常/error 退出自动收口；B resume 接管 ----
        s2 = shared_ids[1]
        owners_a.clear(); releases_a.clear()
        err_mgr, _ = _gated_mgr(work, store, old_sid, _ErrorLLM())
        r_err = err_mgr.run_subagent(
            "A异常S2", subagent_type="all", subagent_id=s2, persistent=True)
        assert r_err.status == "error", (r_err.status, r_err.output)
        assert store.writer_lease(s2) is None, "A error 退出必须自动释放租约"
        err_owners = {o for s, o in owners_a if s == s2}
        assert len(err_owners) == 1
        assert all(o == next(iter(err_owners)) for s, o in releases_a if s == s2)
        assert bbackend.subagent_status(s2)["status"] == "adopted"
        owners_b.clear(); releases_b.clear()
        r_b2 = bmgr.run_subagent(
            "B接管S2", subagent_type="all", subagent_id=s2, persistent=True)
        assert r_b2.status == "ok", r_b2.output
        assert store2.writer_lease(s2) is None
        b2_owners = {o for s, o in owners_b if s == s2}
        assert len(b2_owners) == 1
        assert next(iter(b2_owners)) != next(iter(err_owners))
        assert bbackend.subagent_status(s2)["status"] == "completed"
        assert bbackend.subagent_remove(s2).get("removed") is True

        # ---- S3：A 取消收口自动释放；B resume 接管 ----
        s3 = shared_ids[2]
        gate3 = threading.Event()
        gated3 = _GatedLLM(gate3)
        c_mgr, _ = _gated_mgr(work, store, old_sid, gated3)
        owners_a.clear(); releases_a.clear()
        box3: list = []
        th3 = threading.Thread(
            target=lambda: box3.append(c_mgr.run_subagent(
                "A取消S3", subagent_type="all", subagent_id=s3,
                persistent=True)), daemon=True)
        th3.start()
        assert gated3.entered.wait(timeout=10)
        assert store.writer_lease(s3) is not None
        with c_mgr._active_lock:
            child_loop = c_mgr._active[s3]["loop"]
        child_loop.cancel()
        gate3.set()
        th3.join(timeout=15)
        assert not th3.is_alive()
        r_c = box3[0]
        assert r_c.status == "cancelled", (r_c.status, r_c.output)
        assert store.writer_lease(s3) is None, "A 取消收口必须释放租约"
        assert bbackend.subagent_status(s3)["status"] == "adopted"
        owners_b.clear(); releases_b.clear()
        r_b3 = bmgr.run_subagent(
            "B接管S3", subagent_type="all", subagent_id=s3, persistent=True)
        assert r_b3.status == "ok", r_b3.output
        assert store2.writer_lease(s3) is None
        b3_owners = {o for s, o in owners_b if s == s3}
        a3_owners = {o for s, o in owners_a if s == s3}
        assert len(b3_owners) == 1 and len(a3_owners) == 1
        assert next(iter(b3_owners)) != next(iter(a3_owners))
        assert bbackend.subagent_status(s3)["status"] == "completed"
        assert bbackend.subagent_remove(s3).get("removed") is True
        print("✅ 真实 fork 分支共享子代理：A 持租约→B 本地快照/adopted、"
              "resume busy、force/cascade remove/delete 拒；A 完成/异常/取消"
              "自动收口后 B 可 resume/默认 remove；A/B owner 不同")
    finally:
        store.acquire_writer = locals().get("orig_acq_a", store.acquire_writer)
        store.release_writer = locals().get("orig_rel_a", store.release_writer)
        try:
            store2.acquire_writer = locals().get("orig_acq_b", store2.acquire_writer)
            store2.release_writer = locals().get("orig_rel_b", store2.release_writer)
        except Exception:                                   # noqa: BLE001
            pass
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def main():
    test_fork_a_state_snapshot_and_parent_fork_isolation()
    test_fork_event_cut_copies_full_state_not_trimmed()
    test_shared_child_writer_lease_busy_and_reads_parallel()
    test_real_fork_branch_shared_child_single_active_lifecycle()
    test_cost_independent_no_sys_and_report_owner()
    print("\n阶段3 fork A / 共享 lease / 成本独立验收测试全部通过 ✅")


if __name__ == "__main__":
    setup_stdout()
    main()
