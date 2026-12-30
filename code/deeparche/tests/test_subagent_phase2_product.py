#!/usr/bin/env python3
"""阶段2（OUT-000870）：产品 backend / 名单持久化 StateStore / add校验 /
/sessions tag / 补全源 / delete 安全规则 验收测试。

L3 验收覆盖：
- 产品 backend 经 ToolStateStore/session_tool_state → <sessions>/<sid>/.state/subagent.json
  （schema v1 严格、原子写+进程内 session 锁、读/候选 mkdir=False 不物化、写点/重启可见）；
- /subagent add 产品校验（目标存在且 agent_type=subagent、只读/不取 lease、不改目标/不增
  total_calls、中性 adopted 幂等）；
- 11 工具产品语义（adopted/update/remove/cancel/wait/steer/status/list/session）；
- subagent_delete 安全规则（活跃/后台/租约拒绝、共享引用、嵌套 cascade/环保护、
  悬空提示 remove、force 行为、物理删除单路、成功后移名单）；
- /sessions tag <id> <main|subagent>（非切换/不写名单/活跃租约拒绝/幂等/失败回滚/
  不改事件成本名字）；
- per-scoped child backend/StateStore late-bound 隔离；
- 产品补全 runtime._candidate_arg_data subagent_roster（只读/mkdir=False/异常降级空/
  /sessions tag sessions源+choices）；
- max_total 持久化跨重启/fork 快照继承（add 不计）；策略门回归。
"""

import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.loop import AgentLoop  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.core.types import StreamEvent  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    ROSTER_STATE_KEY,
    SubAgentConfig,
    SubAgentManager,
    SubAgentManagerRef,
    SubAgentPolicy,
    validate_roster_data,
)
from deeparche.product.orch.actions.session import cmd_sessions  # noqa: E402
from deeparche.product.orch.app import register_subagent_tool  # noqa: E402
from deeparche.product.orch.paths import sessions_dir as _sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import (  # noqa: E402
    fork_session_state,
    make_session_store,
    session_active,
)
from deeparche.product.orch.subagent_backend import (  # noqa: E402
    ProductSubAgentBackend,
)
from deeparche.tests.support.state_fixture import (  # noqa: E402
    ToolStateStore,
    get_tool_state,
    session_tool_state,
)
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler  # noqa: E402


class FakeLLM:
    class adapter:
        model = "m"
        thinking = None
        max_output_tokens = None
    read_timeout = 120.0
    max_retries = 3

    def __init__(self, reply="完成"):
        self.reply = reply
        self.calls = 0
        self.gate = None

    def stream(self, messages, tools=None, capabilities=None):
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(10)
        yield StreamEvent(type="text", delta=self.reply)
        yield StreamEvent(type="done", content=self.reply)


def _emit_ctx(*, session_mgr=None, work_dir="", current_session_id=""):
    out: list[tuple[str, str]] = []
    ctx = type("_Ctx", (), {
        "subagent_mgr": None,
        "session_mgr": session_mgr,
        "work_dir": work_dir,
        "current_session_id": current_session_id,
        "writer_owner": "test-root-owner",
        "runtime": None,
        "confirm": lambda self, prompt=None, *a: True,
        "emit": lambda self, text, level="info": out.append((str(text), level)),
    })()
    return ctx, out


def _add_entry_raw(subagent_id: str, *, label: str = "",
                   created_by: str = "p") -> dict:
    now = time.time()
    return {
        "subagent_id": subagent_id,
        "type": "adopted",
        "label": label,
        "depth": 1,
        "mode": None,
        "status": "adopted",
        "task_id": None,
        "created_at": now,
        "started_at": None,
        "updated_at": now,
        "ended_at": None,
        "max_turns": 0,
        "progress": {
            "progress_available": False, "turns_used": 0, "max_turns": 0,
            "current_action": "", "tool_calls_count": 0,
            "tokens": {"input": 0, "output": 0, "cache_read": 0},
            "cost": None, "elapsed_ms": 0, "last_error": "",
        },
        "usage": None,
        "cost": None,
        "result_summary": "", "error": "", "steer_pending": [],
        "cancel_residual": "", "persistent": True,
        "created_by": created_by,
    }


def _seed_roster(sdir: Path, sid: str, targets: list[str], *,
                 total_calls: int = 0) -> None:
    entries = {t: _add_entry_raw(t, created_by=sid) for t in targets}
    data = {"version": 1, "total_calls": int(total_calls), "entries": entries}
    validate_roster_data(data)
    store = session_tool_state(sdir, sid, tool="subagent", mkdir=True)
    store.write(ROSTER_STATE_KEY, data)


def _make_env(*, parent_sid="ses-parent-1", configs=None, max_total=0,
              max_concurrent=0, allow_model_change=False,
              session_id_getter=None, root_session_id="",
              root_session_id_getter=None, with_runner=False):
    work = Path(tempfile.mkdtemp(prefix="sub_p2_"))
    sdir = _sessions_dir(work)
    sm = make_session_store(sdir)
    write_event_session(
        sm, parent_sid, "父 system",
        [{"role": "user", "content": "hello"}], name="父会话",
        checkpoint={"agent_type": "primary", "agent": "all",
                    "revert_stack": []})
    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop(**kw):
        return "ok"

    llm = FakeLLM()
    loop = AgentLoop(llm=llm, context=ContextManager("父 system"),
                     tools=tools)
    runner = None
    if with_runner:
        from deeparche.core.background import BackgroundRunner
        runner = BackgroundRunner()
    deps = with_assembler(
        parent_loop=loop, parent_registry=tools,
        session_mgr=sm, parent_session_id=parent_sid,
        session_id=parent_sid, work_dir=str(work),
        session_id_getter=session_id_getter,
        root_session_id=root_session_id,
        root_session_id_getter=root_session_id_getter,
        background_runner=runner, providers={}, toml_config={},
        cost_presets={})
    policy = SubAgentPolicy(
        configs=configs or {"all": SubAgentConfig(name="all", description="全")},
        max_total=max_total, max_concurrent=max_concurrent,
        allow_model_change=allow_model_change)
    mgr = SubAgentManager(deps, policy)
    reg = ToolRegistry()
    register_subagent_tool(reg, mgr, providers={}, toml_config={},
                           cost_presets={}, work_dir=str(work))
    return {
        "work": work, "sdir": sdir, "sm": sm, "sm_mgr": sm, "mgr": mgr,
        "reg": reg, "runner": runner, "llm": llm, "parent": parent_sid,
        "backend": getattr(mgr, "_product_subagent_backend", None),
    }


def _create_session(env, sid, *, agent_type="subagent", name=""):
    write_event_session(
        env["sm"], sid, "子 system",
        [{"role": "user", "content": "hi"}], name=name,
        checkpoint={"agent_type": agent_type, "agent": "all",
                    "revert_stack": []})


# ---------------------------------------------------------------- 持久化/add/状态

def test_persistence_add_validation_schema_and_lock():
    from deeparche.core.errors import ToolError
    env = _make_env()
    try:
        sdir, sm, parent, reg, mgr = env["sdir"], env["sm"], env["parent"], env["reg"], env["mgr"]
        backend = env["backend"]
        assert isinstance(backend, ProductSubAgentBackend), backend
        _create_session(env, "ses-target-1", name="目标原名")
        _create_session(env, "ses-primary-1", agent_type="primary")
        parent_state = sdir / parent / ".state"
        target_state = sdir / "ses-target-1" / ".state"
        assert not parent_state.exists(), "初始父名单目录不应存在"

        # 只读 list 不物化 .state
        empty = reg.get("subagent_list").fn()
        assert "当前名单为空" in empty, empty
        assert not parent_state.exists(), "只读 list 不得创建 .state"

        # 产品 backend 经 ToolStateStore 持久化（.state/subagent.json 信封）
        cmd = reg.find_command("/subagent")
        ctx, out = _emit_ctx()
        r = cmd.handler(ctx, "add ses-target-1 --label 调研")
        assert r.ok, (r, out)
        state_file = parent_state / "subagent.json"
        assert state_file.is_file(), state_file
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        assert raw.get("schema") == "subagent/v1", raw.keys()
        data = raw["data"]
        validate_roster_data(data)
        assert data["total_calls"] == 0, "add 不增加 total_calls"
        entry = data["entries"]["ses-target-1"]
        assert entry["status"] == "adopted" and entry["type"] == "adopted"
        assert entry["label"] == "调研"
        assert entry["mode"] is None and entry["task_id"] is None
        assert entry["started_at"] is None and entry["ended_at"] is None
        assert entry["depth"] == 1
        assert entry["progress"]["progress_available"] is False
        assert entry["usage"] is None and entry["cost"] is None
        assert entry["persistent"] is True
        assert entry["created_by"] == parent
        # 目标会话只读校验：未创建目标 .state/未取 lease/未改名字/checkpoint
        assert not target_state.exists(), "add 不得触碰目标会话目录"
        assert sm.writer_lease("ses-target-1") is None
        detail = sm.load_detail("ses-target-1")
        assert detail["meta"].name == "目标原名"
        assert detail["checkpoint"].get("agent_type") == "subagent"
        # registry 工具状态注册可达同一单源路径
        st = get_tool_state(reg, "subagent")
        assert st is not None and st.path_for("subagent").name == "subagent.json"
        assert str(st.root).replace("\\", "/").endswith(f"{parent}/.state")

        # 校验失败：不存在 / 非 subagent（primary）→ fail-visible + tag 提示
        ctx2, out2 = _emit_ctx()
        r_missing = cmd.handler(ctx2, "add ses-nope")
        assert not r_missing.ok
        assert any("不存在" in t and "/sessions tag ses-nope subagent" in t
                   for t, _ in out2), out2
        out2.clear()
        r_primary = cmd.handler(ctx2, "add ses-primary-1")
        assert not r_primary.ok
        assert any("不是子代理" in t and
                   "/sessions tag ses-primary-1 subagent" in t
                   for t, _ in out2), out2
        assert data["total_calls"] == 0

        # /sessions tag 后目标合法可 add；再 tag 回 main 后被拒绝
        tag_ctx, tag_out = _emit_ctx(session_mgr=sm,
                                     work_dir=str(env["work"]),
                                     current_session_id=parent)
        assert cmd_sessions(tag_ctx, "tag ses-primary-1 subagent").ok, tag_out
        ctx3, out3 = _emit_ctx()
        r_tagged = cmd.handler(ctx3, "add ses-primary-1 --label 已标记")
        assert r_tagged.ok, (r_tagged, out3)
        # 目标仍 active/无 lease 变化
        assert "ses-primary-1" in reg.get("subagent_status").fn(
            subagent_id="ses-primary-1")
        assert cmd_sessions(tag_ctx, "tag ses-primary-1 main").ok, tag_out
        out3.clear()
        r_main = cmd.handler(ctx3, "add ses-primary-1")
        assert not r_main.ok and any("不是子代理" in t for t, _ in out3), out3

        # 目标持 writer lease：add 不检查占用/不取 lease（仍成功且原 lease 保留）
        _create_session(env, "ses-target-2")
        lease = sm.acquire_writer("ses-target-2", "add-test-owner")
        try:
            assert cmd.handler(ctx3, "add ses-target-2").ok
            assert sm.writer_lease("ses-target-2") is lease
        finally:
            sm.release_writer("ses-target-2", "add-test-owner")

        # 重复 add 幂等 / 仅 --label 更新 / 128 边界 / 非法
        before = reg.get("subagent_status").fn(subagent_id="ses-target-1")
        b_json = json.loads(before)
        assert cmd.handler(ctx3, "add ses-target-1").ok
        assert json.loads(reg.get("subagent_status").fn(
            subagent_id="ses-target-1")) == b_json
        assert cmd.handler(ctx3, "add ses-target-1 --label 新标签").ok
        assert json.loads(reg.get("subagent_status").fn(
            subagent_id="ses-target-1"))["label"] == "新标签"
        assert cmd.handler(ctx3, "add ses-target-1 --label " + "x" * 128).ok
        out3.clear()
        assert not cmd.handler(ctx3, "add ses-target-1 --label " + "x" * 129).ok
        assert not cmd.handler(ctx3, "add ses-target-1 --label").ok

        # schema 严格：缺键/错类型/null 错类型 → 读取 fail-visible
        corrupted = json.loads(json.dumps(data))
        del corrupted["entries"]["ses-target-1"]["label"]
        state_file.write_text(json.dumps(
            {"schema": "subagent/v1", "data": corrupted}, ensure_ascii=False),
            encoding="utf-8")
        lst = reg.get("subagent_list").fn()
        assert lst.startswith("错误:") and "缺字段" in lst, lst
        st_out = reg.get("subagent_status").fn(subagent_id="ses-target-1")
        assert st_out.startswith("错误:") and "缺字段" in st_out
        corrupted = json.loads(json.dumps(data))
        corrupted["entries"]["ses-target-1"]["status"] = "bogus"
        state_file.write_text(json.dumps(
            {"schema": "subagent/v1", "data": corrupted}, ensure_ascii=False),
            encoding="utf-8")
        assert "status 非法" in reg.get("subagent_list").fn()
        # 恢复合法状态
        state_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        # adopted 兼容：update 清空 / cancel 幂等 / wait 当前状态 / steer 续接提示 /
        # remove 仅名单（其他名单不动；会话保留）
        _seed_roster(sdir, "ses-other-b", ["ses-target-1"])
        other_before = (sdir / "ses-other-b" / ".state" / "subagent.json").read_bytes()
        u = reg.get("subagent_update").fn(subagent_id="ses-target-1", label="")
        assert "已清空" in u
        assert json.loads(reg.get("subagent_status").fn(
            subagent_id="ses-target-1"))["label"] == ""
        wait_out = reg.get("subagent_wait").fn(subagent_id="ses-target-1")
        assert "adopted" in wait_out and "续接" in wait_out, wait_out
        steer_out = reg.get("subagent_steer").fn(
            subagent_id="ses-target-1", message="x")
        assert steer_out.startswith("错误:") and "续接" in steer_out, steer_out
        cancel_out = reg.get("subagent_cancel").fn(subagent_id="ses-target-1")
        assert "adopted" in cancel_out and "无需取消" in cancel_out, cancel_out
        rm = reg.get("subagent_remove").fn(subagent_id="ses-target-1")
        assert "已从当前名单移除" in rm
        assert sm.load_detail("ses-target-1") is not None, "remove 不删会话"
        assert (sdir / "ses-other-b" / ".state" / "subagent.json").read_bytes() \
            == other_before, "其他名单不得被修改"
        assert json.loads(state_file.read_text(encoding="utf-8"))["data"]["entries"].get(
            "ses-target-1") is None
        out3.clear()
        rm2 = reg.get("subagent_remove").fn(subagent_id="ses-target-1")
        assert rm2.startswith("错误:") and "不在当前名单" in rm2, rm2

        # 进程内 session 锁：并发 add 不同目标无丢写/无计数漂移
        targets = [f"ses-conc-{i}" for i in range(6)]
        for t in targets:
            _create_session(env, t)
        # 目标须存在且为 subagent（上面已创建）；并发经 backend.add_roster_entry
        errors: list[Exception] = []

        def _add(t):
            try:
                backend.add_roster_entry(t, f"L{t[-1]}")
            except Exception as exc:                            # noqa: BLE001
                errors.append(exc)

        # 注意 ses-conc-* 需 agent_type=subagent（_create_session 默认）
        threads = [threading.Thread(target=_add, args=(t,)) for t in targets]
        [th.start() for th in threads]
        [th.join() for th in threads]
        assert not errors, errors
        entries = json.loads(state_file.read_text(encoding="utf-8"))["data"]["entries"]
        assert all(t in entries for t in targets), sorted(entries)
        assert entries[targets[0]]["created_by"] == parent
        assert json.loads(state_file.read_text(encoding="utf-8"))["data"]["total_calls"] == 0
        print("✅ 产品持久化 StateStore/add 校验/严格 schema/锁/adopted 兼容")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_product_add_rejects_current_session_self_and_base_only_boundary():
    """P0-1：产品 add 拒绝当前会话自身（tagged subagent 名单不变）+ base-only 边界不变。"""
    env = _make_env()
    try:
        sdir, sm, parent, reg, backend = (
            env["sdir"], env["sm"], env["parent"], env["reg"], env["backend"])
        tag_ctx, tag_out = _emit_ctx(
            session_mgr=sm, work_dir=str(env["work"]),
            current_session_id=parent)
        r_tag = cmd_sessions(tag_ctx, f"tag {parent} subagent")
        assert r_tag.ok, (r_tag, tag_out)
        assert sm.load_detail(parent)["checkpoint"].get("agent_type") == "subagent"
        state_file = sdir / parent / ".state" / "subagent.json"
        assert not state_file.exists(), "tag 不应创建名单状态"

        cmd = reg.find_command("/subagent")
        ctx, out = _emit_ctx()
        r_self = cmd.handler(ctx, f"add {parent} --label self")
        assert not r_self.ok, r_self
        assert any(("自身" in t or "当前会话" in t) for t, _ in out), out
        assert not state_file.exists(), "add 自身拒绝不得写状态"
        try:
            backend.add_roster_entry(parent)
        except ValueError as exc:
            assert "自身" in str(exc) or "当前会话" in str(exc), exc
        else:
            raise AssertionError("backend.add_roster_entry 应拒绝当前会话自身")
        assert not state_file.exists()

        _create_session(env, "ses-self-ok")
        _create_session(env, "ses-self-primary", agent_type="primary")
        out.clear()
        r_ok = cmd.handler(ctx, "add ses-self-ok --label 正常")
        assert r_ok.ok, (r_ok, out)
        snap = state_file.read_bytes()
        out.clear()
        r_self2 = cmd.handler(ctx, f"add {parent}")
        assert not r_self2.ok, r_self2
        assert state_file.read_bytes() == snap, "拒绝自身后名单必须不变"
        listed = reg.get("subagent_list").fn()
        assert "ses-self-ok" in listed and f"[adopted] {parent}" not in listed, listed

        # 产品校验保持：目标不存在 / 非 subagent 目标仍拒绝
        out.clear()
        r_missing = cmd.handler(ctx, "add ses-no-such")
        assert not r_missing.ok and any("不存在" in t for t, _ in out), out
        out.clear()
        r_prim = cmd.handler(ctx, "add ses-self-primary")
        assert not r_prim.ok and any("不是子代理" in t for t, _ in out), out

        # base-only 通用 add 不强制产品校验（当前自身/不存在目标均按阶段1 边界）
        from deeparche.orch.subagent import SubAgentDeps
        base_self = "ses-base-self"
        base = SubAgentManager(
            SubAgentDeps(parent_session_id=base_self, session_id=base_self),
            SubAgentPolicy(configs={
                "all": SubAgentConfig(name="all", description="全")}))
        entry = base.add_roster_entry(base_self, "base")
        assert entry["subagent_id"] == base_self and entry["status"] == "adopted"
        assert base.subagent_status(base_self)["status"] == "adopted"
        assert base.add_roster_entry("ses-base-missing")["status"] == "adopted"
        print("✅ add 自身拒绝（名单不变）+ 正常目标通过 + 目标/类型校验保持 + base-only 边界不变")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_root_manager_registered_persistent_state_bound_before_any_tool():
    """P1-2：重启后 root manager 注册期即绑定持久化 StateStore（未调用任何工具前直读命中）。"""
    env = _make_env()
    try:
        sdir, sm, parent, reg = (
            env["sdir"], env["sm"], env["parent"], env["reg"])
        _create_session(env, "ses-p1-target")
        cmd = reg.find_command("/subagent")
        assert cmd.handler(_emit_ctx()[0],
                           "add ses-p1-target --label 重启前").ok
        # 持久状态同时写入 total_calls（验证直接 manager 配额读取也命中持久化）
        state_file = sdir / parent / ".state" / "subagent.json"
        store0 = session_tool_state(sdir, parent, tool="subagent", mkdir=True)
        data0 = json.loads(json.dumps(store0.read("subagent")))
        data0["total_calls"] = 3
        store0.write("subagent", data0)
        assert state_file.is_file()

        tools = ToolRegistry()
        loop = AgentLoop(llm=FakeLLM(),
                         context=ContextManager("父 system"), tools=tools)
        deps2 = with_assembler(
            parent_loop=loop, parent_registry=tools, session_mgr=sm,
            parent_session_id=parent, session_id=parent,
            work_dir=str(env["work"]), providers={}, toml_config={},
            cost_presets={})
        mgr2 = SubAgentManager(
            deps2, SubAgentPolicy(configs={
                "all": SubAgentConfig(name="all", description="全")}))
        assert mgr2._state_getter is None
        reg2 = ToolRegistry()
        register_subagent_tool(reg2, mgr2, providers={}, toml_config={},
                               cost_presets={}, work_dir=str(env["work"]))
        # 关键：尚未调用任何 subagent 工具/backend 方法
        assert callable(mgr2._state_getter), \
            "root manager 注册期必须立即绑定产品持久化 state_getter"
        bound_store = mgr2._state_getter()
        assert isinstance(bound_store, ToolStateStore), type(bound_store)
        assert mgr2._own_state_store.read("subagent") is None, \
            "不得落 base 默认 InMemory store"
        # 直接 manager 名单读取（非工具面）命中持久化 StateStore
        detail = mgr2.subagent_status("ses-p1-target")
        assert detail["status"] == "adopted" and detail["label"] == "重启前", detail
        assert mgr2.subagent_list()["total"] == 1
        assert mgr2.total_calls == 3, mgr2.total_calls
        assert mgr2._own_state_store.read("subagent") is None
        print("✅ root manager 注册期立即绑定持久化 getter：未调工具直读命中 .state（非 InMemory）")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


# ---------------------------------------------------------------- dynamic/restart/fork/max_total

def test_dynamic_session_restart_fork_and_max_total():
    from deeparche.core.errors import ToolError
    holder = {"sid": "ses-parent-1"}
    env = _make_env(session_id_getter=lambda: holder["sid"])
    try:
        sdir, sm, reg, mgr = env["sdir"], env["sm"], env["reg"], env["mgr"]
        backend = env["backend"]
        _create_session(env, "ses-parent-2", agent_type="primary")
        _create_session(env, "ses-target-a")
        ctx, out = _emit_ctx()
        cmd = reg.find_command("/subagent")
        assert cmd.handler(ctx, "add ses-target-a").ok
        p1_file = sdir / "ses-parent-1" / ".state" / "subagent.json"
        p2_file = sdir / "ses-parent-2" / ".state" / "subagent.json"
        assert p1_file.is_file() and not p2_file.exists()
        d1 = json.loads(p1_file.read_text(encoding="utf-8"))["data"]
        assert d1["entries"]["ses-target-a"]["created_by"] == "ses-parent-1"

        # 切换当前会话：只写当前父会话 StateStore（不捕获启动时 session）
        holder["sid"] = "ses-parent-2"
        assert "ses-target-a" not in reg.get("subagent_list").fn()
        assert cmd.handler(ctx, "add ses-target-a --label P2").ok
        assert p2_file.is_file()
        d2 = json.loads(p2_file.read_text(encoding="utf-8"))["data"]
        assert d2["entries"]["ses-target-a"]["created_by"] == "ses-parent-2"
        assert d2["entries"]["ses-target-a"]["label"] == "P2"
        assert json.loads(p1_file.read_text(encoding="utf-8"))["data"]["entries"][
            "ses-target-a"]["label"] == ""
        assert "P2" in reg.get("subagent_list").fn()

        # 实际执行（sync）→ 名单写回 completed/usage/total_calls 持久化
        holder["sid"] = "ses-parent-1"
        res_out = reg.get("subagent").fn(task="做一件事", subagent_type="all")
        assert 'status="ok"' in res_out, res_out
        d1 = json.loads(p1_file.read_text(encoding="utf-8"))["data"]
        assert d1["total_calls"] == 1, d1["total_calls"]
        run_entries = [e for e in d1["entries"].values() if e["type"] == "all"]
        assert len(run_entries) == 1, d1["entries"]
        e_run = run_entries[0]
        assert e_run["status"] == "completed" and e_run["mode"] == "sync"
        assert e_run["result_summary"], e_run

        # 重启（新 manager 同 sessions dir）可见持久名单 + max_total 以 state 为源
        tools = ToolRegistry()
        loop = AgentLoop(llm=FakeLLM(), context=ContextManager("父 system"),
                         tools=tools)
        deps2 = with_assembler(
            parent_loop=loop, parent_registry=tools, session_mgr=sm,
            parent_session_id="ses-parent-1", session_id="ses-parent-1",
            work_dir=str(env["work"]), providers={}, toml_config={},
            cost_presets={})
        mgr2 = SubAgentManager(
            deps2, SubAgentPolicy(
                configs={"all": SubAgentConfig(name="all", description="全")},
                max_total=1))
        reg2 = ToolRegistry()
        register_subagent_tool(reg2, mgr2, providers={}, toml_config={},
                               cost_presets={}, work_dir=str(env["work"]))
        assert "ses-target-a" in reg2.get("subagent_list").fn()
        try:
            out_deny = reg2.get("subagent").fn(task="再来", subagent_type="all")
        except ToolError as exc:
            out_deny = str(exc)
        assert "max_total=1" in out_deny and "denied" in out_deny, out_deny
        # add 不检查/不增加 total_calls
        ctx2, out2 = _emit_ctx()
        cmd2 = reg2.find_command("/subagent")
        assert cmd2.handler(ctx2, "add ses-target-a").ok
        assert json.loads(p1_file.read_text(encoding="utf-8"))["data"]["total_calls"] == 1

        # fork 快照继承 .state（同 total_calls / 名单）
        new_sid = "ses-fork-1"
        copied = fork_session_state(sdir, "ses-parent-1", new_sid)
        assert copied >= 1, copied
        fork_file = sdir / new_sid / ".state" / "subagent.json"
        assert fork_file.is_file()
        fork_data = json.loads(fork_file.read_text(encoding="utf-8"))["data"]
        assert fork_data["total_calls"] == 1
        assert "ses-target-a" in fork_data["entries"]
        print("✅ 动态当前会话/重启可见/max_total 持久单源/fork 快照继承")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


# ---------------------------------------------------------------- delete 安全规则

def test_product_delete_shared_nested_cascade_dangling_lease():
    env = _make_env()
    try:
        sdir, sm, parent, reg = env["sdir"], env["sm"], env["parent"], env["reg"]
        backend = env["backend"]
        cmd = reg.find_command("/subagent")

        def _new(sid, *, agent_type="subagent"):
            _create_session(env, sid, agent_type=agent_type)

        # 共享引用：B 名单引用 S → 默认拒绝并列出 B；force 才删且 B 保留 dangling
        _new("ses-S")
        _new("ses-B", agent_type="primary")
        assert cmd.handler(_emit_ctx()[0], "add ses-S").ok
        _seed_roster(sdir, "ses-B", ["ses-S"])
        b_before = (sdir / "ses-B" / ".state" / "subagent.json").read_bytes()
        out = reg.get("subagent_delete").fn(subagent_id="ses-S")
        assert out.startswith("错误") and "引用" in out and "ses-B" in out \
            and "force" in out, out
        assert sm.load_detail("ses-S") is not None
        assert "ses-S" in json.loads((sdir / parent / ".state" / "subagent.json")
                                     .read_text(encoding="utf-8"))["data"]["entries"]
        out_force = reg.get("subagent_delete").fn(subagent_id="ses-S", force=True)
        assert "已删除子代理会话" in out_force, out_force
        assert sm.load_detail("ses-S") is None, "物理删除应删会话"
        assert not (sdir / "ses-S").exists(), "会话目录（含 .state）应清理"
        assert "ses-S" not in json.loads(
            (sdir / parent / ".state" / "subagent.json").read_text(
                encoding="utf-8"))["data"]["entries"]
        assert (sdir / "ses-B" / ".state" / "subagent.json").read_bytes() == b_before, \
            "force 后其他名单保留 missing 条目不自动修改"

        # 嵌套：S2→T2→U2；cascade=false 拒绝并列出后代；cascade=true 列清单递归删除
        for sid in ("ses-S2", "ses-T2", "ses-U2"):
            _new(sid)
        assert cmd.handler(_emit_ctx()[0], "add ses-S2").ok
        _seed_roster(sdir, "ses-S2", ["ses-T2"])
        _seed_roster(sdir, "ses-T2", ["ses-U2"])
        out_no = reg.get("subagent_delete").fn(subagent_id="ses-S2")
        assert out_no.startswith("错误") and "S2" in out_no and "T2" in out_no \
            and "cascade" in out_no, out_no
        for sid in ("ses-S2", "ses-T2", "ses-U2"):
            assert sm.load_detail(sid) is not None
        out_cas = reg.get("subagent_delete").fn(subagent_id="ses-S2", cascade=True)
        assert "已删除子代理会话" in out_cas and "级联删除后代" in out_cas, out_cas
        assert "ses-T2" in out_cas and "ses-U2" in out_cas, out_cas
        for sid in ("ses-S2", "ses-T2", "ses-U2"):
            assert sm.load_detail(sid) is None, sid
            assert not (sdir / sid).exists()
        assert "ses-S2" not in json.loads(
            (sdir / parent / ".state" / "subagent.json").read_text(
                encoding="utf-8"))["data"]["entries"]

        # 后代共享引用：B2 引用 T3 → cascade 默认拒绝；force+cascade 才删
        for sid in ("ses-S3", "ses-T3"):
            _new(sid)
        assert cmd.handler(_emit_ctx()[0], "add ses-S3").ok
        _seed_roster(sdir, "ses-S3", ["ses-T3"])
        _seed_roster(sdir, "ses-B2", ["ses-T3"])
        out_shared_desc = reg.get("subagent_delete").fn(
            subagent_id="ses-S3", cascade=True)
        assert out_shared_desc.startswith("错误") and "ses-T3" in out_shared_desc \
            and "ses-B2" in out_shared_desc and "force" in out_shared_desc, out_shared_desc
        assert sm.load_detail("ses-S3") is not None and sm.load_detail("ses-T3") is not None
        out_fc = reg.get("subagent_delete").fn(
            subagent_id="ses-S3", cascade=True, force=True)
        assert "已删除子代理会话" in out_fc, out_fc
        assert sm.load_detail("ses-S3") is None and sm.load_detail("ses-T3") is None

        # 嵌套环：S4↔T4 → cascade fail-visible（不无限递归/不删半套）
        for sid in ("ses-S4", "ses-T4"):
            _new(sid)
        assert cmd.handler(_emit_ctx()[0], "add ses-S4").ok
        _seed_roster(sdir, "ses-S4", ["ses-T4"])
        _seed_roster(sdir, "ses-T4", ["ses-S4"])
        out_cyc = reg.get("subagent_delete").fn(
            subagent_id="ses-S4", cascade=True, force=True)
        assert out_cyc.startswith("错误") and "环" in out_cyc, out_cyc
        assert sm.load_detail("ses-S4") is not None and sm.load_detail("ses-T4") is not None
        # 3 节点后代环（不含根引用）：默认（非 force）由 cascade 环保护直接拒绝
        for sid in ("ses-S6", "ses-T6", "ses-U6"):
            _new(sid)
        assert cmd.handler(_emit_ctx()[0], "add ses-S6").ok
        _seed_roster(sdir, "ses-S6", ["ses-T6"])
        _seed_roster(sdir, "ses-T6", ["ses-U6"])
        _seed_roster(sdir, "ses-U6", ["ses-T6"])
        out_cyc2 = reg.get("subagent_delete").fn(
            subagent_id="ses-S6", cascade=True)
        assert out_cyc2.startswith("错误") and "环" in out_cyc2, out_cyc2
        for sid in ("ses-S6", "ses-T6", "ses-U6"):
            assert sm.load_detail(sid) is not None, sid

        # 悬空条目：add D 后物理删会话（模拟悬空）→ delete 提示 remove，remove 清理
        _new("ses-D")
        assert cmd.handler(_emit_ctx()[0], "add ses-D").ok
        assert sm.delete("ses-D") is True
        out_dang = reg.get("subagent_delete").fn(subagent_id="ses-D")
        assert out_dang.startswith("错误") and "不存在" in out_dang \
            and "subagent_remove" in out_dang or "remove" in out_dang, out_dang
        assert "ses-D" in json.loads(
            (sdir / parent / ".state" / "subagent.json").read_text(
                encoding="utf-8"))["data"]["entries"]
        assert "已从当前名单移除" in reg.get("subagent_remove").fn(subagent_id="ses-D")

        # writer lease 拒绝 remove/delete；释放后可移/可删
        _new("ses-L1")
        _new("ses-L2")
        ctx_l = _emit_ctx()[0]
        assert cmd.handler(ctx_l, "add ses-L1").ok
        assert cmd.handler(ctx_l, "add ses-L2").ok
        lease = sm.acquire_writer("ses-L1", "remove-test-owner")
        try:
            out_rm = reg.get("subagent_remove").fn(subagent_id="ses-L1")
            assert out_rm.startswith("错误") and "租约" in out_rm, out_rm
            out_dl = reg.get("subagent_delete").fn(subagent_id="ses-L1")
            assert out_dl.startswith("错误") and "租约" in out_dl, out_dl
            assert sm.load_detail("ses-L1") is not None
        finally:
            sm.release_writer("ses-L1", "remove-test-owner")
        assert "已从当前名单移除" in reg.get("subagent_remove").fn(subagent_id="ses-L1")
        out_dl2 = reg.get("subagent_delete").fn(subagent_id="ses-L2")
        assert "已删除子代理会话" in out_dl2, out_dl2
        assert sm.load_detail("ses-L2") is None

        # 损坏的其他名单扫描 fail-visible（严格 schema/损坏文件）
        _new("ses-S5")
        _new("ses-B5", agent_type="primary")
        assert cmd.handler(_emit_ctx()[0], "add ses-S5").ok
        bad_state = sdir / "ses-B5" / ".state" / "subagent.json"
        bad_state.parent.mkdir(parents=True, exist_ok=True)
        bad_state.write_text(json.dumps(
            {"schema": "subagent/v1", "data": {"version": 1, "total_calls": 0,
                                                "entries": {"x": "bad"}}}),
            encoding="utf-8")
        out_bad = reg.get("subagent_delete").fn(subagent_id="ses-S5")
        assert out_bad.startswith("错误") and "扫描名单状态" in out_bad, out_bad
        assert sm.load_detail("ses-S5") is not None
        print("✅ delete 安全：共享引用/force/嵌套 cascade/环/悬空/租约/损坏扫描")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


# ---------------------------------------------------------------- /sessions tag

class _FailFirstUpdateStore:
    """代理：第一次 update_checkpoint 抛异常（不写），回滚调用写回旧值。"""

    def __init__(self, inner):
        self._inner = inner
        self.calls: list[dict] = []
        self.failed_once = False

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def update_checkpoint(self, sid, checkpoint):
        self.calls.append(dict(checkpoint))
        if not self.failed_once:
            self.failed_once = True
            raise RuntimeError("模拟 checkpoint 写入失败")
        return self._inner.update_checkpoint(sid, checkpoint)


def test_sessions_tag_main_subagent_lease_idempotent_rollback():
    work = Path(tempfile.mkdtemp(prefix="tag_p2_"))
    try:
        sdir = _sessions_dir(work)
        store = FileSessionStore(sessions_dir=sdir)
        sid = "ses-tag-1"
        old_cp = {
            "agent_type": "primary", "parent": "old-parent", "root": "old-root",
            "lineage": ["old-parent"], "agent": "x", "status": "ok",
        }
        write_event_session(
            store, sid, "SYS", [{"role": "user", "content": "hi"}],
            name="原名", checkpoint=old_cp,
            cost_data={"total": {"input_tokens": 5, "output_tokens": 3}})
        events_before = (sdir / sid / "events.jsonl").read_bytes()
        detail_before = store.load_detail(sid)
        session_json_before = json.loads(
            (sdir / sid / "session.json").read_text(encoding="utf-8"))
        cost_before = session_json_before.get("cost_data")
        state_file = sdir / sid / ".state" / "subagent.json"
        _seed_roster(sdir, sid, ["ses-other"])
        roster_before = state_file.read_bytes()

        ctx, out = _emit_ctx(session_mgr=store, work_dir=str(work),
                             current_session_id="ses-current")
        # main -> subagent：非切换身份转换；清 legacy；不改事件/成本/名字/名单
        r = cmd_sessions(ctx, "tag ses-tag-1 subagent")
        assert r.ok, (r, out)
        cp = store.load_detail(sid)["checkpoint"]
        assert cp["agent_type"] == "subagent", cp
        assert "parent" not in cp and "root" not in cp and "lineage" not in cp, cp
        assert cp["agent"] == "x" and cp["status"] == "ok", cp
        assert store.load_detail(sid)["meta"].name == "原名"
        assert json.loads((sdir / sid / "session.json").read_text(
            encoding="utf-8")).get("cost_data") == cost_before
        assert (sdir / sid / "events.jsonl").read_bytes() == events_before
        assert state_file.read_bytes() == roster_before, "tag 不得改任何 roster"
        assert ctx.current_session_id == "ses-current", "tag 不 switch/不 resume"
        assert store.writer_lease(sid) is None, "tag 后释放自身获取的 lease"

        # 幂等：再次 tag subagent 不写盘（不更新 last_active/checkpoint）
        detail_mid = store.load_detail(sid)
        out.clear()
        r2 = cmd_sessions(ctx, "tag ses-tag-1 subagent")
        assert r2.ok and any("幂等" in t for t, _ in out), out
        detail_after = store.load_detail(sid)
        assert detail_after["checkpoint"] == detail_mid["checkpoint"]
        assert detail_after["meta"].last_active == detail_mid["meta"].last_active

        # subagent -> main（primary 根）
        out.clear()
        r3 = cmd_sessions(ctx, "tag ses-tag-1 main")
        assert r3.ok, (r3, out)
        cp3 = store.load_detail(sid)["checkpoint"]
        assert cp3["agent_type"] == "primary", cp3
        assert "parent" not in cp3 and "root" not in cp3 and "lineage" not in cp3
        assert ctx.current_session_id == "ses-current"

        # 非法参数 / 不存在
        assert not cmd_sessions(ctx, "tag ses-tag-1 bogus").ok
        assert not cmd_sessions(ctx, "tag").ok
        assert not cmd_sessions(ctx, "tag ses-nope main").ok

        # 活跃/持 writer lease 拒绝（不写状态）
        cp_before = store.load_detail(sid)["checkpoint"]
        lease = store.acquire_writer(sid, "tag-active-owner")
        try:
            out.clear()
            r_busy = cmd_sessions(ctx, "tag ses-tag-1 subagent")
            assert not r_busy.ok, r_busy
            assert r_busy.code == "session_busy", r_busy.code
            assert any("活跃" in t or "租约" in t for t, _ in out), out
            assert store.load_detail(sid)["checkpoint"] == cp_before
        finally:
            store.release_writer(sid, "tag-active-owner")
        assert not session_active(work, sid), "释放后不活跃"

        # 失败回滚旧 checkpoint（update 异常 → rollback 旧值；lease 释放）
        sid2 = "ses-tag-2"
        old2 = {
            "agent_type": "subagent", "parent": "p-old", "root": "r-old",
            "lineage": ["p-old"], "agent": "y", "status": "ok",
        }
        write_event_session(
            store, sid2, "SYS", [{"role": "user", "content": "hi"}],
            checkpoint=old2)
        proxy = _FailFirstUpdateStore(store)
        ctx2, out2 = _emit_ctx(session_mgr=proxy, work_dir=str(work),
                               current_session_id="ses-current")
        r_fail = cmd_sessions(ctx2, "tag ses-tag-2 main")
        assert not r_fail.ok and r_fail.code == "write_failed", r_fail
        assert len(proxy.calls) == 2, proxy.calls
        assert proxy.calls[0]["agent_type"] == "primary"
        assert proxy.calls[1] == old2, proxy.calls[1]
        assert store.load_detail(sid2)["checkpoint"] == old2, \
            "失败后应回滚旧 checkpoint"
        assert store.writer_lease(sid2) is None, "失败路径也必须释放 lease"
        assert any("回滚" in t for t, _ in out2), out2
        print("✅ /sessions tag：main/subagent/非切换/幂等/租约拒绝/失败回滚/不改名单事件成本名字")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- scoped child backend

def test_scoped_child_backend_late_bound_isolation():
    env = _make_env(allow_model_change=True)
    try:
        work, sdir, sm, parent, root_reg, root_mgr = (
            env["work"], env["sdir"], env["sm"], env["parent"],
            env["reg"], env["mgr"])
        _create_session(env, "ses-shared-target")
        policy = SubAgentPolicy(
            configs={"all": SubAgentConfig(name="all", description="全")},
            allow_model_change=True)
        child_ref = SubAgentManagerRef(policy)
        child_reg = ToolRegistry()
        # 注册期 ref 尚未 bind：产品 callback 必须完成注册（不触发 late-bound 解析）
        register_subagent_tool(child_reg, child_ref, providers={},
                               toml_config={}, cost_presets={},
                               work_dir=str(work))
        assert "subagent" in child_reg.names and "/subagent" in child_reg.command_names()
        assert "model_info" in child_reg.names  # allow_model_change 父/子语义保留

        # 子 manager（真实子 session id）绑定后，子 scoped backend 按子 sid 持久化
        child_sid = "ses-child-x"
        write_event_session(sm, child_sid, "子 system",
                            [{"role": "user", "content": "hi"}],
                            checkpoint={"agent_type": "subagent"})
        child_tools = ToolRegistry()
        child_loop = AgentLoop(llm=FakeLLM(),
                               context=ContextManager("子 system"),
                               tools=child_tools)
        child_mgr = SubAgentManager(
            with_assembler(
                parent_loop=child_loop, parent_registry=child_tools,
                session_mgr=sm, parent_session_id=child_sid,
                session_id=child_sid, work_dir=str(work),
                providers={}, toml_config={}, cost_presets={}),
            policy)
        child_ref.bind(child_mgr)

        child_cmd = child_reg.find_command("/subagent")
        ctx_c, out_c = _emit_ctx()
        r_child = child_cmd.handler(ctx_c, "add ses-shared-target --label 子名单")
        assert r_child.ok, (r_child, out_c)
        child_state = sdir / child_sid / ".state" / "subagent.json"
        parent_state = sdir / parent / ".state" / "subagent.json"
        assert child_state.is_file(), "子 scope 应写子 session 的 .state"
        assert not parent_state.exists(), "子 scope 不得写父名单 StateStore"
        child_data = json.loads(child_state.read_text(encoding="utf-8"))["data"]
        assert child_data["entries"]["ses-shared-target"]["created_by"] == child_sid
        assert child_data["entries"]["ses-shared-target"]["label"] == "子名单"
        assert "ses-shared-target" not in root_reg.get("subagent_list").fn(), \
            "父名单不得见子 scope 名单"

        # 父工具/命令注入其根 session 名单，与子隔离
        ctx_p, out_p = _emit_ctx()
        root_cmd = root_reg.find_command("/subagent")
        assert root_cmd.handler(ctx_p, "add ses-shared-target --label 父名单").ok
        assert parent_state.is_file()
        assert "父名单" in root_reg.get("subagent_list").fn()
        assert "子名单" not in root_reg.get("subagent_list").fn()
        child_list = child_reg.get("subagent_list").fn()
        assert "子名单" in child_list and "父名单" not in child_list, child_list
        print("✅ scoped child backend late-bound：子/父工具·命令·名单 StateStore 互不串")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


# ---------------------------------------------------------------- runtime candidate data

def test_runtime_candidate_roster_readonly_and_tag_choices():
    from types import SimpleNamespace
    from deeparche.product.api import ProductRuntime
    from deeparche.product.api.commands import register_commands
    from deeparche.product.api.runtime import (
        CommandRuntime, CostRuntime, SessionLifecycle, SessionRuntime,
        WorkspaceAssembler,
    )
    env = _make_env()
    try:
        work, sdir, sm, parent, reg, mgr = (
            env["work"], env["sdir"], env["sm"], env["parent"],
            env["reg"], env["mgr"])
        _create_session(env, "ses-roster-target", name="名单目标")
        _emit_ctx()[0]  # no-op
        cmd = reg.find_command("/subagent")
        assert cmd.handler(_emit_ctx()[0], "add ses-roster-target --label 调研").ok
        register_commands(reg)  # /sessions（tag）等业务命令

        # 运行时装配对象：共享同一产品 backend（注册回调已附加到根 manager）
        rt = object.__new__(ProductRuntime)
        rt.work_dir = str(work)
        rt._generation = 1
        rt._session_id_override = parent
        rt.session_mgr = sm
        rt._subagent_mgr = mgr
        rt.components = SimpleNamespace(tools=reg)
        rt._attachments = {}
        rt._controller_attachment_id = None
        rt._services = (WorkspaceAssembler(rt), SessionRuntime(rt),
                        CommandRuntime(rt), CostRuntime(rt),
                        SessionLifecycle(rt))
        att = rt.attach("observer")
        backend = getattr(mgr, "_product_subagent_backend", None)
        assert backend is not None

        def cand(text):
            return rt.command_candidates(att.attachment_id, text)["candidates"]

        rows = cand("/subagent remove ")
        assert any(r["value"] == "ses-roster-target" for r in rows), rows
        row = next(r for r in rows if r["value"] == "ses-roster-target")
        assert row["label"] == "调研", row
        assert "adopted" in row["detail"] and "adopted" in row["detail"], row
        assert cand("/subagent cancel "), "cancel 同源名单候选"
        assert any(r["value"] == "ses-roster-target"
                   for r in cand("/subagent cancel "))
        # add 使用 sessions 源
        assert any(r["value"] == "ses-roster-target"
                   for r in cand("/subagent add "))
        # /sessions tag：sessions 源 + choices main/subagent
        assert any(r["value"] == "ses-roster-target" for r in cand("/sessions tag "))
        tag_kind = [r["value"] for r in cand("/sessions tag ses-roster-target ")]
        assert tag_kind == ["main", "subagent"], tag_kind
        assert [r["value"] for r in cand("/sessions tag ses-roster-target m")] == ["main"]

        # 只读/候选 mkdir=False 不物化不写盘：无名单的会话候选为空且不创建 .state
        _create_session(env, "ses-no-roster", agent_type="primary")
        rt._session_id_override = "ses-no-roster"
        att2 = rt.attach("observer")

        def cand2(text):
            return rt.command_candidates(att2.attachment_id, text)["candidates"]

        assert cand2("/subagent remove ") == []
        assert not (sdir / "ses-no-roster" / ".state").exists(), \
            "候选读取不得创建 .state"
        assert backend.roster_entries("ses-no-roster") == []
        assert not (sdir / "ses-no-roster" / ".state").exists()
        # 直接文件缺失也不物化 pending 目录（mkdir=False）
        loaded_store = session_tool_state(sdir, "ses-no-roster", tool="subagent",
                                          mkdir=False)
        assert not loaded_store.root.exists()

        # 状态损坏：候选读取异常降级空候选（不阻断输入）
        bad = sdir / "ses-no-roster" / ".state" / "subagent.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text(json.dumps(
            {"schema": "subagent/v1", "data": {"version": 1, "total_calls": 0,
                                                "entries": {"x": "bad"}}}),
            encoding="utf-8")
        assert cand2("/subagent remove ") == []
        assert cand2("/subagent cancel ") == []
        print("✅ runtime 补全：产品 backend roster_entries 只读/mkdir=False/损坏降级空/tag choices")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_background_live_remove_delete_reject_cancel():
    """后台运行中条目：steer 投递 / remove·delete 拒绝 / cancel 写回 cancelled。"""
    import re
    env = _make_env(with_runner=True)
    gate = threading.Event()
    try:
        sdir, parent, reg, mgr = (
            env["sdir"], env["parent"], env["reg"], env["mgr"])
        env["llm"].gate = gate
        out = reg.get("subagent").fn(task="后台任务", subagent_type="all",
                                     background=True, label="BG")
        m = re.search(r'<background_task subagent_id="([^"]+)"', out)
        assert m, out
        sid = m.group(1)
        detail: dict = {}
        for _ in range(100):
            try:
                detail = json.loads(
                    reg.get("subagent_status").fn(subagent_id=sid))
            except Exception:                                  # noqa: BLE001
                detail = {}
            if detail.get("display_status") == "background" \
                    and detail.get("task_id"):
                break
            threading.Event().wait(0.05)
        assert detail.get("display_status") == "background", detail
        assert detail.get("label") == "BG", detail
        st = reg.get("subagent_steer").fn(subagent_id=sid, message="补一句")
        assert "已投递" in st, st
        detail2 = json.loads(reg.get("subagent_status").fn(subagent_id=sid))
        assert detail2.get("steer_pending") and \
            "补一句" in detail2["steer_pending"][0], detail2
        rm = reg.get("subagent_remove").fn(subagent_id=sid)
        assert rm.startswith("错误") and ("后台" in rm or "运行" in rm), rm
        dl = reg.get("subagent_delete").fn(subagent_id=sid)
        assert dl.startswith("错误") and ("后台" in dl or "运行" in dl), dl
        data = json.loads(
            (sdir / parent / ".state" / "subagent.json").read_text(
                encoding="utf-8"))["data"]
        assert data["entries"][sid]["status"] == "background"
        assert data["entries"][sid]["task_id"]
        c = reg.get("subagent_cancel").fn(subagent_id=sid)
        assert "已取消后台子代理任务" in c, c
        d3 = mgr.subagent_status(sid)
        assert d3["status"] == "cancelled", d3
        assert d3["steer_pending"] == [], d3
        print("✅ 后台运行中：steer 投递 / remove·delete 拒绝 / cancel 写回 cancelled")
    finally:
        gate.set()
        if env.get("runner") is not None:
            try:
                env["runner"].wait_all()
            except Exception:                                  # noqa: BLE001
                pass
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_real_persistent_auto_release_and_delete_matrix():
    """OUT-000875 1.5：真实 persistent 同步完成/异常自动收口后（无手工 release）
    默认 remove/delete/共享 force/嵌套 cascade/force+cascade 均成功；同进程可用。"""
    env = _make_env()
    try:
        sdir, sm, reg, mgr = (
            env["sdir"], env["sm"], env["reg"], env["mgr"])
        ctx, out = _emit_ctx()

        def _run(label):
            r = mgr.run_subagent(label, subagent_type="all")
            assert r.status == "ok", r.output
            assert sm.writer_lease(r.subagent_id) is None, (
                f"完成子代理应交还租约: {r.subagent_id}")
            return r.subagent_id

        # 默认 remove（只移名单，目录保留）
        c1 = _run("默认 remove")
        assert "已从当前名单移除" in reg.get("subagent_remove").fn(
            subagent_id=c1)
        assert sm.load_detail(c1) is not None and (sdir / c1).is_dir()

        # 默认 delete（物理删除 + 移出当前名单）
        c2 = _run("默认 delete")
        assert "已删除子代理会话" in reg.get("subagent_delete").fn(
            subagent_id=c2)
        assert sm.load_detail(c2) is None and not (sdir / c2).exists()

        # 共享引用：force=false 拒绝；force=true 成功且其他名单保留 missing
        c3 = _run("共享引用")
        _create_session(env, "ses-shared-p", agent_type="primary")
        _seed_roster(sdir, "ses-shared-p", [c3])
        shared_before = (sdir / "ses-shared-p" / ".state" / "subagent.json").read_bytes()
        o_shared = reg.get("subagent_delete").fn(subagent_id=c3)
        assert o_shared.startswith("错误") and "引用" in o_shared and "force" in o_shared, o_shared
        assert sm.load_detail(c3) is not None
        o_force = reg.get("subagent_delete").fn(subagent_id=c3, force=True)
        assert "已删除子代理会话" in o_force, o_force
        assert sm.load_detail(c3) is None
        assert (sdir / "ses-shared-p" / ".state" / "subagent.json").read_bytes() == shared_before

        # 嵌套后代均已释放：cascade=false 拒绝；cascade=true 成功
        c4 = _run("嵌套")
        _create_session(env, "ses-nested-g")
        _seed_roster(sdir, c4, ["ses-nested-g"])
        o_nest = reg.get("subagent_delete").fn(subagent_id=c4)
        assert o_nest.startswith("错误") and "cascade" in o_nest, o_nest
        assert sm.load_detail(c4) is not None and sm.load_detail("ses-nested-g") is not None
        o_cas = reg.get("subagent_delete").fn(subagent_id=c4, cascade=True)
        assert "已删除子代理会话" in o_cas, o_cas
        assert sm.load_detail(c4) is None and sm.load_detail("ses-nested-g") is None

        # 共享后代 + 嵌套：cascade=true,force=false 拒绝；force+cascade 成功
        c5 = _run("共享后代")
        _create_session(env, "ses-nested-h")
        _seed_roster(sdir, c5, ["ses-nested-h"])
        _create_session(env, "ses-shared-desc-p", agent_type="primary")
        _seed_roster(sdir, "ses-shared-desc-p", ["ses-nested-h"])
        desc_before = (sdir / "ses-shared-desc-p" / ".state" / "subagent.json").read_bytes()
        o_desc = reg.get("subagent_delete").fn(subagent_id=c5, cascade=True)
        assert o_desc.startswith("错误") and "force" in o_desc, o_desc
        assert sm.load_detail(c5) is not None and sm.load_detail("ses-nested-h") is not None
        o_fc = reg.get("subagent_delete").fn(
            subagent_id=c5, cascade=True, force=True)
        assert "已删除子代理会话" in o_fc, o_fc
        assert sm.load_detail(c5) is None and sm.load_detail("ses-nested-h") is None
        assert (sdir / "ses-shared-desc-p" / ".state" / "subagent.json").read_bytes() == desc_before

        # 异常/错误退出：同步子代理抛异常后自动 release，同进程 remove/delete 可用
        env2 = _make_env()
        try:
            sm2, reg2, mgr2 = env2["sm"], env2["reg"], env2["mgr"]
            orig_stream = env2["llm"].stream

            def _raising(*a, **k):
                from deeparche.core.types import StreamEvent as _SE
                yield _SE(type="text", delta="异常前")
                raise RuntimeError("provider boom")

            env2["llm"].stream = _raising
            r_err = mgr2.run_subagent("异常任务", subagent_type="all")
            assert r_err.status == "error", (r_err.status, r_err.output)
            assert sm2.writer_lease(r_err.subagent_id) is None, (
                "异常退出必须按子 owner 释放租约")
            o_del = reg2.get("subagent_delete").fn(
                subagent_id=r_err.subagent_id)
            assert "已删除子代理会话" in o_del, o_del
            assert sm2.load_detail(r_err.subagent_id) is None
            env2["llm"].stream = orig_stream
        finally:
            import shutil
            shutil.rmtree(env2["work"], ignore_errors=True)
        print("✅ 真实持久生命周期：完成/异常自动释放 + 默认/force/cascade "
              "remove&delete 矩阵 + 共享保留 missing")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_background_cancel_grace_lease_release_and_delete():
    """OUT-000875 1.5：后台运行/取消工具已返回线程未 close（lease 仍持）时
    remove/delete/force/cascade 四类均拒且目标后代不删；收口后默认 remove/delete
    成功；状态/checkpoint 仍 cancelled。"""
    import re
    env = _make_env(with_runner=True)
    gate = threading.Event()
    try:
        sdir, sm, parent, reg, mgr = (
            env["sdir"], env["sm"], env["parent"], env["reg"], env["mgr"])
        env["llm"].gate = gate
        out = reg.get("subagent").fn(
            task="后台任务", subagent_type="all", background=True, label="BGM")
        m = re.search(r'<background_task subagent_id="([^"]+)"', out)
        assert m, out
        sid = m.group(1)
        for _ in range(200):
            if sm.writer_lease(sid) is not None and sid in mgr._active:
                break
            threading.Event().wait(0.05)
        assert sm.writer_lease(sid) is not None and sid in mgr._active, (
            "后台运行中应持有 child lease 并注册 active")
        # 目标带后代：活跃/取消 grace 四类拒绝且目标/后代不删
        _create_session(env, "ses-bg-child-g")
        _seed_roster(sdir, sid, ["ses-bg-child-g"])
        for call in (
                lambda: reg.get("subagent_remove").fn(subagent_id=sid),
                lambda: reg.get("subagent_delete").fn(subagent_id=sid),
                lambda: reg.get("subagent_delete").fn(subagent_id=sid, force=True),
                lambda: reg.get("subagent_delete").fn(
                    subagent_id=sid, cascade=True, force=True)):
            o = call()
            assert o.startswith("错误") and (
                "后台" in o or "运行" in o or "租约" in o), o
        assert sm.load_detail(sid) is not None
        assert sm.load_detail("ses-bg-child-g") is not None
        assert (sdir / sid).is_dir() and (sdir / "ses-bg-child-g").is_dir()

        # 取消工具 flush 返回 cancelled；线程仍阻塞 ⇒ lease 仍持，四类仍拒
        o_cancel = reg.get("subagent_cancel").fn(subagent_id=sid, flush=True)
        assert "cancelled" in o_cancel or "已取消" in o_cancel, o_cancel
        assert mgr.subagent_status(sid)["status"] == "cancelled"
        assert sm.writer_lease(sid) is not None, "取消 grace 期间仍持租约"
        for call in (
                lambda: reg.get("subagent_remove").fn(subagent_id=sid),
                lambda: reg.get("subagent_delete").fn(subagent_id=sid),
                lambda: reg.get("subagent_delete").fn(subagent_id=sid, force=True),
                lambda: reg.get("subagent_delete").fn(
                    subagent_id=sid, cascade=True, force=True)):
            o = call()
            assert o.startswith("错误") and (
                "后台" in o or "运行" in o or "租约" in o), o
        assert sm.load_detail(sid) is not None
        assert sm.load_detail("ses-bg-child-g") is not None

        gate.set()
        if env.get("runner") is not None:
            try:
                env["runner"].wait_all()
            except Exception:                                  # noqa: BLE001
                pass
        for _ in range(200):
            if sm.writer_lease(sid) is None and sid not in mgr._active:
                break
            threading.Event().wait(0.05)
        assert sm.writer_lease(sid) is None, "取消收口后必须释放 child lease"
        assert not sm.writer_lease("ses-bg-child-g")
        assert mgr.subagent_status(sid)["status"] == "cancelled"
        saved = sm.load_window(sid)
        assert saved is not None
        assert saved["checkpoint"].get("status") == "cancelled", saved["checkpoint"]
        assert "已从当前名单移除" in reg.get("subagent_remove").fn(
            subagent_id=sid)
        # 再做一个无嵌套的后台子代理：取消收口后默认 delete 成功（不 force）
        gate2 = threading.Event()
        env["llm"].gate = gate2
        out2 = reg.get("subagent").fn(
            task="后台任务2", subagent_type="all", background=True, label="BGM2")
        m2 = re.search(r'<background_task subagent_id="([^"]+)"', out2)
        assert m2, out2
        sid2 = m2.group(1)
        for _ in range(200):
            if sm.writer_lease(sid2) is not None and sid2 in mgr._active:
                break
            threading.Event().wait(0.05)
        assert sm.writer_lease(sid2) is not None
        o_c2 = reg.get("subagent_cancel").fn(subagent_id=sid2)
        assert "已取消" in o_c2 or "cancelled" in o_c2, o_c2
        gate2.set()
        try:
            env["runner"].wait_all()
        except Exception:                                      # noqa: BLE001
            pass
        for _ in range(200):
            if sm.writer_lease(sid2) is None and sid2 not in mgr._active:
                break
            threading.Event().wait(0.05)
        assert sm.writer_lease(sid2) is None
        assert "已删除子代理会话" in reg.get("subagent_delete").fn(
            subagent_id=sid2), "取消收口后默认 delete 应成功无需 force"
        assert sm.load_detail(sid2) is None
        print("✅ 后台/取消 grace：四类 remove/delete 拒且不删目标后代；收口后"
              "默认 remove/delete 成功；状态/checkpoint cancelled")
    finally:
        gate.set()
        if env.get("runner") is not None:
            try:
                env["runner"].wait_all()
            except Exception:                                  # noqa: BLE001
                pass
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_persistent_id_not_reused_with_shared_dangling_roster():
    """真实持久创建→共享 force-delete（另一父名单保留 dangling 旧 id）→
    新 store/新 manager 同 root 再创建：新 id≠旧 id；旧 dangling 仍 missing
    且不能解析到新子代理（身份不复活）。"""
    env = _make_env()
    try:
        sdir, sm, parent, reg, mgr = (
            env["sdir"], env["sm"], env["parent"], env["reg"], env["mgr"])
        _create_session(env, "ses-other-parent", agent_type="primary")
        r1 = mgr.run_subagent("首次", subagent_type="all")
        assert r1.status == "ok", r1.output
        old_sid = r1.subagent_id
        assert re.fullmatch(r"sub-[0-9a-f]{12}", old_sid), old_sid
        assert sm.load_detail(old_sid) is not None

        # 另一父名单保留 dangling 旧 id 快照
        _seed_roster(sdir, "ses-other-parent", [old_sid])
        other_file = sdir / "ses-other-parent" / ".state" / "subagent.json"
        other_before = other_file.read_bytes()

        # 共享引用下 force-delete：物理删除会话，其他名单保留 missing 旧 id
        out = reg.get("subagent_delete").fn(subagent_id=old_sid, force=True)
        assert "已删除子代理会话" in out, out
        assert sm.load_detail(old_sid) is None
        assert not (sdir / old_sid).exists()
        assert other_file.read_bytes() == other_before, "force 不自动改其他名单"

        # 新 store/新 manager 同 root 再创建
        sm2 = make_session_store(sdir)
        tools2 = ToolRegistry()

        @tools2.register(name="noop", description="noop",
                         parameters={"type": "object", "properties": {}})
        def noop2(**kw):
            return "ok"

        loop2 = AgentLoop(llm=FakeLLM(), context=ContextManager("父 system"),
                          tools=tools2)
        deps2 = with_assembler(
            parent_loop=loop2, parent_registry=tools2, session_mgr=sm2,
            parent_session_id=parent, session_id=parent,
            work_dir=str(env["work"]), providers={}, toml_config={},
            cost_presets={})
        mgr2 = SubAgentManager(
            deps2, SubAgentPolicy(configs={
                "all": SubAgentConfig(name="all", description="全")}))
        reg2 = ToolRegistry()
        register_subagent_tool(reg2, mgr2, providers={}, toml_config={},
                               cost_presets={}, work_dir=str(env["work"]))
        r2 = mgr2.run_subagent("再次", subagent_type="all")
        assert r2.status == "ok", r2.output
        new_sid = r2.subagent_id
        assert re.fullmatch(r"sub-[0-9a-f]{12}", new_sid), new_sid
        assert new_sid != old_sid, f"删除后同 root 不得复用旧 id: {old_sid}"
        assert sm2.load_detail(old_sid) is None, "旧 dangling 仍 missing"
        assert sm2.load_detail(new_sid) is not None
        # 旧 dangling 不能解析/续接到新子代理
        try:
            mgr2.subagent_resume(old_sid, "旧续接")
        except ValueError as exc:
            assert "不在当前名单" in str(exc), exc
        else:
            raise AssertionError("旧 dangling 不得解析为新子代理")
        assert old_sid not in reg2.get("subagent_list").fn()
        assert other_file.read_bytes() == other_before
        print("✅ 删除后新 store/manager 同 root 不复用；共享 dangling 旧 id 不复活")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def test_dynamic_root_session_switch_and_approval_views():
    """root 动态 provenance：主会话切换后新建持久/非持久子代理 parent/root/
    lineage=当前主会话；嵌套清 getter 固化顶层 root；旧记录不追改；
    background list_active / approval root 视图动态；名单无授权变化。"""
    from dataclasses import replace

    holder = {"sid": "ses-parent-1"}
    env = _make_env(
        configs={
            "all": SubAgentConfig(name="all", description="持久",
                                  persistent=True),
            "np": SubAgentConfig(name="np", description="非持久",
                                 persistent=False),
        },
        max_total=0,
        session_id_getter=lambda: holder["sid"],
        root_session_id="ses-parent-1",
        root_session_id_getter=lambda: holder["sid"])
    try:
        sdir, sm, reg, mgr = (
            env["sdir"], env["sm"], env["reg"], env["mgr"])
        _create_session(env, "ses-parent-2", agent_type="primary")
        _create_session(env, "ses-parent-3", agent_type="primary")
        assert mgr._root_session_id() == "ses-parent-1"
        assert mgr._parent_session_id() == "ses-parent-1"

        # 启动期静态 root 会被动态 getter 覆盖：切换当前主会话
        holder["sid"] = "ses-parent-2"
        assert mgr._root_session_id() == "ses-parent-2"
        assert mgr._parent_session_id() == "ses-parent-2"

        # spy assembler 捕获每次 SessionSpec（验证 parent/root/lineage）
        specs = []
        inner = mgr._deps.assembler

        class _SpyAssembler:
            def build(self, spec):
                specs.append(spec)
                return inner.build(spec)

        mgr._deps = replace(mgr._deps, assembler=_SpyAssembler())

        r_p = mgr.run_subagent("持久任务", subagent_type="all")
        assert r_p.status == "ok", r_p.output
        assert re.fullmatch(r"sub-[0-9a-f]{12}", r_p.subagent_id)
        spec_p = specs[-1]
        assert spec_p.parent_session_id == "ses-parent-2", spec_p
        assert spec_p.root_session_id == "ses-parent-2", spec_p
        assert tuple(spec_p.lineage) == ("ses-parent-2",), spec_p
        saved = sm.load_window(r_p.subagent_id)
        cp = saved["checkpoint"]
        assert cp["parent"] == "ses-parent-2", cp
        assert cp["root"] == "ses-parent-2", cp
        assert list(cp["lineage"]) == ["ses-parent-2"], cp
        # 当前会话名单记录 created_by 跟随当前主会话
        p2_roster = json.loads(
            (sdir / "ses-parent-2" / ".state" / "subagent.json")
            .read_text(encoding="utf-8"))["data"]
        assert p2_roster["entries"][r_p.subagent_id]["created_by"] \
            == "ses-parent-2"

        # 非持久：同生成器随机 id、不返回 session；spec parent/root/lineage 同源
        r_np = mgr.run_subagent("非持久任务", subagent_type="np")
        assert r_np.status == "ok", r_np.output
        assert re.fullmatch(r"sub-[0-9a-f]{12}", r_np.subagent_id)
        assert not getattr(r_np, "session_id", "")
        assert not (sdir / r_np.subagent_id).exists(), "非持久不得建会话目录"
        p2_roster2 = json.loads(
            (sdir / "ses-parent-2" / ".state" / "subagent.json")
            .read_text(encoding="utf-8"))["data"]
        assert r_np.subagent_id not in p2_roster2["entries"], \
            "非持久不得入持久名单"
        spec_np = specs[-1]
        assert spec_np.parent_session_id == "ses-parent-2", spec_np
        assert spec_np.root_session_id == "ses-parent-2", spec_np
        assert tuple(spec_np.lineage) == ("ses-parent-2",), spec_np

        # 嵌套 manager：getter 清空 + root 固化创建时顶层 root（切主不漂移）
        child = mgr._phase_build_child(
            mgr.resolve("all"), FakeLLM(), False, None, None,
            subagent_id="sub-nested-fixed", persist=False)
        try:
            nested = child.manager
            assert nested._deps.root_session_id_getter is None
            assert nested._deps.root_session_id == "ses-parent-2"
            assert nested._root_session_id() == "ses-parent-2"
            holder["sid"] = "ses-parent-3"
            assert mgr._root_session_id() == "ses-parent-3"
            assert nested._root_session_id() == "ses-parent-2", \
                "嵌套 root 不得随主会话切换漂移"
            # 切到 parent-3 后新建：新记录 root/parent/lineage 跟随 parent-3
            r_3 = mgr.run_subagent("切3任务", subagent_type="all")
            assert r_3.status == "ok", r_3.output
            spec_3 = specs[-1]
            assert spec_3.parent_session_id == "ses-parent-3", spec_3
            assert spec_3.root_session_id == "ses-parent-3", spec_3
            assert tuple(spec_3.lineage) == ("ses-parent-3",), spec_3
            cp3 = sm.load_window(r_3.subagent_id)["checkpoint"]
            assert cp3["parent"] == "ses-parent-3", cp3
            assert cp3["root"] == "ses-parent-3", cp3
        finally:
            if child.scope is not None:
                child.scope.close()
        holder["sid"] = "ses-parent-2"

        # 旧子代理/checkpoint/roster 记录不追改（切换+新建后仍 parent-2/root-2）
        saved_old = sm.load_window(r_p.subagent_id)
        assert saved_old["checkpoint"]["parent"] == "ses-parent-2"
        assert saved_old["checkpoint"]["root"] == "ses-parent-2"
        assert list(saved_old["checkpoint"]["lineage"]) == ["ses-parent-2"]

        # background list_active 的 parent/root 动态解析
        active_sid = "sub-active-dyn"
        with mgr._active_lock:
            mgr._active[active_sid] = {
                "loop": mgr._deps.parent_loop, "context": None,
                "depth": 1, "type": "all"}
        try:
            holder["sid"] = "ses-parent-2"
            listed = mgr.list_active()
            assert listed and listed[0]["subagent_id"] == active_sid
            assert listed[0]["parent"] == "ses-parent-2", listed[0]
            assert listed[0]["root"] == "ses-parent-2", listed[0]
        finally:
            with mgr._active_lock:
                mgr._active.pop(active_sid, None)

        # approval broker 视图：切换主会话后登记用动态 root/session/lineage
        class _Ev:
            tool_name = "shell_execute"
            request_id = "req-dyn-1"
            reason = "probe"

        entry = mgr._approval_broker.register(
            manager=mgr, event=_Ev(), subagent_id="sub-approval-dyn",
            type_name="all", source="probe")
        assert entry.root_session_id == "ses-parent-2", entry.root_session_id
        assert entry.parent_session_id == "ses-parent-2", entry.parent_session_id
        assert entry.lineage == ("ses-parent-2",), entry.lineage
        pend = mgr.pending_approvals()
        assert any(a == entry.key for a, _ev, _s in pend), pend
        assert mgr.resolve_approval(entry.key, "approve") is True
        assert mgr.pending_approvals() == []
        print("✅ root 动态：切主/持久非持久/嵌套固化/旧记录不改/list_active/approval")
    finally:
        import shutil
        shutil.rmtree(env["work"], ignore_errors=True)


def main():
    test_persistence_add_validation_schema_and_lock()
    test_product_add_rejects_current_session_self_and_base_only_boundary()
    test_root_manager_registered_persistent_state_bound_before_any_tool()
    test_dynamic_session_restart_fork_and_max_total()
    test_product_delete_shared_nested_cascade_dangling_lease()
    test_sessions_tag_main_subagent_lease_idempotent_rollback()
    test_scoped_child_backend_late_bound_isolation()
    test_runtime_candidate_roster_readonly_and_tag_choices()
    test_background_live_remove_delete_reject_cancel()
    test_real_persistent_auto_release_and_delete_matrix()
    test_background_cancel_grace_lease_release_and_delete()
    test_persistent_id_not_reused_with_shared_dangling_roster()
    test_dynamic_root_session_switch_and_approval_views()
    print("\n阶段2 产品 backend/StateStore/补全/tag 验收测试全部通过 ✅")


if __name__ == "__main__":
    setup_stdout()
    main()
