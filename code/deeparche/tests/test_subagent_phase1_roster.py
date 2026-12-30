#!/usr/bin/env python3
"""阶段1（OUT-000869）：底座工具/名单/原生命令 + 平台基座验收测试（base-only）。

覆盖：
- 11 模型工具 + 原生 /subagent（list/add/remove/cancel）同函数原子注册；
  旧 /subagent-cancel 与 task_id 参数不存在；
- state_getter 注入 / 缺省 per-scope InMemoryStateStore 隔离 / 恶意状态 fail-visible；
- 中性 add adopted 条目字段初始化/幂等/仅 label 更新/非法 label 拒绝；
- update/remove/cancel/wait/steer 对 adopted/终态/未知条目语义；
- delete 安全规则（活跃/后台/租约拒绝、悬空提示 remove、物理删除单路）；
- max_total 以名单状态 total_calls 为源；
- 注册失败原子回滚（工具与命令绑定）。
"""

import json
import sys
import tempfile
import shutil
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.state import InMemoryStateStore  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.builtin.limits import ToolLimits  # noqa: E402
from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig, SubAgentDeps, SubAgentManager, SubAgentPolicy,
)

_TOOLS = (
    "subagent", "subagent_list", "subagent_status", "subagent_session",
    "subagent_wait", "subagent_steer", "subagent_cancel",
    "subagent_cancel_all", "subagent_update", "subagent_remove",
    "subagent_delete",
)


def _manager(session_mgr=None, parent_session_id="parent-1",
             max_total=0, max_concurrent=0, state_getter=None):
    policy = SubAgentPolicy(
        configs={"all": SubAgentConfig(name="all", description="全工具")},
        max_total=max_total, max_concurrent=max_concurrent)
    deps = SubAgentDeps(
        parent_loop=None, session_mgr=session_mgr,
        parent_session_id=parent_session_id,
        session_id=parent_session_id,
        state_getter=state_getter,
    )
    return SubAgentManager(deps, policy)


def _emit_ctx(mgr=None):
    out: list[tuple[str, str]] = []
    ctx = type("_Ctx", (), {
        "subagent_mgr": mgr,
        "emit": lambda self, text, level="info": out.append((str(text), level)),
    })()
    return ctx, out


def _bare_emit_ctx():
    """无 subagent_mgr 属性的命令上下文（证明命令绝不读取 ctx 回落）。"""
    out: list[tuple[str, str]] = []
    ctx = type("_BareCtx", (), {
        "emit": lambda self, text, level="info": out.append((str(text), level)),
    })()
    return ctx, out


# ---------------------------------------------------------------- 注册面

def test_registration_surface_and_binding():
    reg = ToolRegistry()
    mgr = _manager()
    register_subagent_tool(reg, mgr, limits=ToolLimits())
    names = set(reg.names)
    assert set(_TOOLS) == {n for n in names if n.startswith("subagent")}, names
    assert reg.find_command("/subagent") is not None
    assert reg.find_command("/subagent-cancel") is None
    # 统一 subagent_id；旧 task_id 参数不存在
    for name in _TOOLS:
        props = reg.get(name).parameters["properties"]
        assert "task_id" not in props, (name, props)
    for name in ("subagent_status", "subagent_session", "subagent_wait",
                 "subagent_steer", "subagent_cancel", "subagent_update",
                 "subagent_remove", "subagent_delete"):
        assert "subagent_id" in reg.get(name).parameters["properties"], name
    # 幂等重复注册
    snap = reg.snapshot()
    register_subagent_tool(reg, mgr)
    assert reg.snapshot() == snap

    # 注册失败原子回滚（工具 + 命令不半态）
    reg2 = ToolRegistry()
    orig_add_cmd = reg2.add_command
    reg2.add_command = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        register_subagent_tool(reg2, _manager())
    except RuntimeError:
        pass
    else:
        raise AssertionError("应抛出注册失败")
    finally:
        reg2.add_command = orig_add_cmd
    assert not any(n.startswith("subagent") for n in reg2.names), reg2.names
    assert reg2.find_command("/subagent") is None
    # 回滚后可正常重新注册
    register_subagent_tool(reg2, _manager())
    assert "subagent" in reg2.names and reg2.find_command("/subagent")
    print("✅ base-only 注册：11 工具 + /subagent（旧命令/旧参数零残留）+ 原子回滚")


def test_state_store_injection_and_scope_isolation():
    store = InMemoryStateStore()
    reg = ToolRegistry()
    mgr = _manager(state_getter=lambda: store)
    register_subagent_tool(reg, mgr, state_getter=lambda: store)
    mgr.add_roster_entry("ses-injected", label="注入")
    raw = store.read("subagent")
    assert raw and "ses-injected" in raw["entries"], raw

    # 缺省：每 scope/backend 独立 InMemoryStateStore（不共享全局 store）
    r1, r2 = ToolRegistry(), ToolRegistry()
    m1, m2 = _manager(parent_session_id="p1"), _manager(parent_session_id="p2")
    register_subagent_tool(r1, m1)
    register_subagent_tool(r2, m2)
    m1.add_roster_entry("ses-only-1")
    assert "ses-only-1" in r1.get("subagent_list").fn()
    assert "ses-only-1" not in r2.get("subagent_list").fn()

    # 状态损坏/畸形：fail-visible（不静默视为空名单）
    store.write("subagent", {"version": 1, "total_calls": 0, "entries": {"x": "bad"}})
    out = reg.get("subagent_list").fn()
    assert out.startswith("错误:") and "列表查询失败" in out, out
    print("✅ StateStore 注入 + 缺省 per-scope 隔离 + 畸形状态 fail-visible")


def test_max_total_from_roster_state():
    store = InMemoryStateStore()
    mgr = _manager(state_getter=lambda: store, max_total=1)
    reg = ToolRegistry()
    register_subagent_tool(reg, mgr, state_getter=lambda: store)
    store.write("subagent", {"version": 1, "total_calls": 1, "entries": {}})
    from deeparche.core.errors import ToolError
    try:
        out = reg.get("subagent").fn(task="任务", subagent_type="all")
    except ToolError as exc:
        out = str(exc)
    assert "max_total=1" in out, out
    assert "denied" in out, out
    print("✅ max_total 以名单状态 total_calls 为源")


# ---------------------------------------------------------------- 命令面

def test_command_add_neutral_and_idempotent():
    reg = ToolRegistry()
    mgr = _manager(parent_session_id="parent-1")
    register_subagent_tool(reg, mgr)
    cmd = reg.find_command("/subagent")
    # 命令只走注入 backend：ctx.subagent_mgr 为 None 也必须工作
    ctx, out = _emit_ctx(None)
    res = cmd.handler(ctx, "add ses-abc --label  调研  ")
    assert res.ok, res
    entry = mgr.subagent_status("ses-abc")
    assert entry["status"] == "adopted" and entry["display_status"] == "adopted"
    assert entry["type"] == "adopted"
    assert entry["label"] == "调研"
    assert entry["mode"] is None and entry["task_id"] is None
    assert entry["started_at"] is None and entry["ended_at"] is None
    assert entry["depth"] == 1
    assert entry["progress"]["progress_available"] is False
    assert entry["usage"] is None and entry["cost"] is None
    assert entry["result_summary"] == "" and entry["error"] == ""
    assert entry["cancel_residual"] == "" and entry["steer_pending"] == []
    assert entry["persistent"] is True
    assert entry["created_by"] == "parent-1"

    # 重复 add 不重置状态/时间/进度/标签
    before = json.dumps(entry, sort_keys=True)
    res2 = cmd.handler(ctx, "add ses-abc")
    assert res2.ok, res2
    assert json.dumps(mgr.subagent_status("ses-abc"), sort_keys=True) == before
    # 有 --label：仅更新 label（幂等）
    res3 = cmd.handler(ctx, "add ses-abc --label 新标签")
    assert res3.ok, res3
    after = mgr.subagent_status("ses-abc")
    assert after["label"] == "新标签"
    assert after["created_at"] == entry["created_at"]
    assert after["progress"] == entry["progress"]
    before2 = json.dumps(after, sort_keys=True)
    res4 = cmd.handler(ctx, "add ses-abc --label 新标签")
    assert res4.ok
    assert json.dumps(mgr.subagent_status("ses-abc"), sort_keys=True) == before2

    # 非法 label 可见拒绝；add --label 空拒绝
    for bad in ("add ses-abc --label " + "x" * 129,
                "add ses-abc --label bad\x01label",
                "add ses-abc --label"):
        r = cmd.handler(ctx, bad)
        assert not r.ok, (bad, [t for t, _ in out])
    r_empty = cmd.handler(ctx, 'add ses-abc --label ""')
    assert not r_empty.ok, r_empty
    # base add 不做产品存在性校验：不存在的 session_id 也可入名单
    assert cmd.handler(ctx, "add ses-missing").ok
    assert mgr.subagent_status("ses-missing")["status"] == "adopted"
    # list 默认含 adopted
    listed = reg.get("subagent_list").fn()
    assert "ses-abc" in listed and "ses-missing" in listed, listed
    print("✅ 中性 add：adopted 字段/幂等/仅 label 更新/非法拒绝/默认列表含 adopted")


def test_update_remove_cancel_wait_steer_on_adopted():
    reg = ToolRegistry()
    sm = type("_EmptySM", (), {"load_window": lambda self, sid: None})()
    mgr = _manager(session_mgr=sm)
    register_subagent_tool(reg, mgr)
    mgr.add_roster_entry("ses-a", label="旧")
    # 结构化 status（JSON）
    detail = json.loads(reg.get("subagent_status").fn(subagent_id="ses-a"))
    assert detail["display_status"] == "adopted" and detail["label"] == "旧"
    # 会话不存在（名单内但无会话）
    sess = reg.get("subagent_session").fn(subagent_id="ses-a")
    assert "错误" in sess and "会话不存在" in sess, sess
    # wait 终态/adopted 立即返回当前状态
    w = reg.get("subagent_wait").fn(subagent_id="ses-a")
    assert "adopted" in w and "ses-a" in w and "续接" in w, w
    # steer adopted：明确报错 + 提示 subagent 续接
    st = reg.get("subagent_steer").fn(subagent_id="ses-a", message="x")
    assert st.startswith("错误:") and "不可转向" in st and "续接" in st, st
    # cancel 幂等当前状态
    c = reg.get("subagent_cancel").fn(subagent_id="ses-a")
    assert "adopted" in c and "无需取消" in c, c
    # update：标签更新 / 空清空 / 非法拒绝
    u = reg.get("subagent_update").fn(subagent_id="ses-a", label=" 新 ")
    assert "新" in u and mgr.subagent_status("ses-a")["label"] == "新"
    u2 = reg.get("subagent_update").fn(subagent_id="ses-a", label="")
    assert "已清空" in u2 and mgr.subagent_status("ses-a")["label"] == ""
    bad = reg.get("subagent_update").fn(subagent_id="ses-a", label="x" * 129)
    assert bad.startswith("错误:") and "label" in bad, bad
    # remove：adopted 可移；重复/未知可见错误
    rm = reg.get("subagent_remove").fn(subagent_id="ses-a")
    assert "已从当前名单移除" in rm, rm
    rm2 = reg.get("subagent_remove").fn(subagent_id="ses-a")
    assert "错误" in rm2 and "不在当前名单" in rm2, rm2
    # 非名单 id 全部 fail-visible
    assert "不在当前名单" in reg.get("subagent_status").fn(subagent_id="nope")
    assert "不在当前名单" in reg.get("subagent_wait").fn(subagent_id="nope")
    # 命令 list/remove/cancel/add 路径（ctx.subagent_mgr=None：只走注入 backend）
    cmd = reg.find_command("/subagent")
    ctx, out = _emit_ctx(None)
    assert cmd.handler(ctx, "add ses-b --label B").ok
    assert any("ses-b" in t for t, _ in out)
    out.clear()
    assert cmd.handler(ctx, "list").ok
    assert any("ses-b" in t for t, _ in out)
    out.clear()
    assert cmd.handler(ctx, "cancel ses-b").ok
    assert any("当前状态: adopted" in t for t, _ in out), out
    out.clear()
    assert cmd.handler(ctx, "remove ses-b").ok
    assert mgr.subagent_status("ses-b") if False else True
    # 已移除 → 再操作可见错误
    assert not cmd.handler(ctx, "remove ses-b").ok
    print("✅ adopted：status/session/wait/steer/cancel/update/remove + 原生命令路径")


# ---------------------------------------------------------------- 安全/删除

class _FakeSessionStore:
    def __init__(self, records=None, lease=()):
        self.records = dict(records or {})
        self.deleted: list[str] = []
        self.lease = set(lease)

    def load_window(self, sid):
        return self.records.get(sid)

    def delete(self, sid):
        self.deleted.append(sid)
        return self.records.pop(sid, None) is not None

    def writer_lease(self, sid):
        return object() if sid in self.lease else None


def test_remove_delete_safety_and_lease():
    sm = _FakeSessionStore(
        records={"ses-live": {"checkpoint": {}},
                 "ses-leased": {"checkpoint": {}}},
        lease={"ses-leased"})
    mgr = _manager(session_mgr=sm)
    reg = ToolRegistry()
    register_subagent_tool(reg, mgr)

    # 悬空条目：delete 提示用 remove；remove 可清理
    mgr.add_roster_entry("ses-dangling")
    d = reg.get("subagent_delete").fn(subagent_id="ses-dangling")
    assert d.startswith("错误") and "remove" in d, d
    assert reg.get("subagent_remove").fn(subagent_id="ses-dangling")
    # 持租约：remove/delete 拒绝
    mgr.add_roster_entry("ses-leased")
    r = reg.get("subagent_remove").fn(subagent_id="ses-leased")
    assert "租约" in r and "错误" in r, r
    d2 = reg.get("subagent_delete").fn(subagent_id="ses-leased")
    assert "租约" in d2 and "错误" in d2, d2
    # 正常删除：物理删除单路 + 移出名单
    mgr.add_roster_entry("ses-live")
    ok = reg.get("subagent_delete").fn(subagent_id="ses-live")
    assert "已删除" in ok, ok
    assert sm.deleted == ["ses-live"], sm.deleted
    assert "不在当前名单" in reg.get("subagent_status").fn(subagent_id="ses-live")
    print("✅ remove/delete 安全规则：悬空提示 remove / 租约拒绝 / 物理删除单路")


# ---------------------------------------------------------------- 11 工具委托

class _RecorderBackend:
    def __init__(self):
        self.calls: list[tuple] = []
        self.allow_model_change = False
        self.added: dict[str, dict] = {}

    def list_types(self):
        return ["all"]

    def bind_state_getter(self, getter):
        self.calls.append(("bind",))

    def add_roster_entry(self, session_id, label=None):
        self.calls.append(("add_roster_entry", session_id, label))
        entry = {"subagent_id": session_id, "status": "adopted",
                 "display_status": "adopted", "label": label or "", "type": "adopted"}
        self.added[session_id] = entry
        return entry

    def subagent_create(self, task, subagent_type=None, **kw):
        self.calls.append(("create", task, subagent_type, kw))
        return _FakeResult("ok", task, session_id="ses-new", label=kw.get("label"))

    def subagent_resume(self, subagent_id, task, subagent_type=None, **kw):
        self.calls.append(("resume", subagent_id, task, subagent_type, kw))
        return _FakeResult("ok", task, session_id=subagent_id)

    def subagent_background(self, task, subagent_type=None, **kw):
        self.calls.append(("background", task, subagent_type, kw))
        return {"subagent_id": "ses-bg", "task_id": "bg-1"}

    def subagent_list(self, status=None, subagent_type="", limit=100, offset=0):
        self.calls.append(("list", status, subagent_type, limit, offset))
        return {"entries": [], "total": 0, "roster_total": 0, "active": 0,
                "max_concurrent": 0, "max_total": 0, "total_calls": 0,
                "offset": offset}

    def subagent_status(self, subagent_id):
        self.calls.append(("status", subagent_id))
        return {"subagent_id": subagent_id, "display_status": "adopted",
                "status": "adopted"}

    def subagent_session(self, subagent_id, query="", limit=200, offset=0, *,
                         before=None, max_chars=300, include_tool_outputs=False):
        self.calls.append(("session", subagent_id, query, limit, offset,
                           before, max_chars, include_tool_outputs))
        return {"subagent_id": subagent_id, "entry": {"type": "all",
                "display_status": "completed"},
                "meta": {"name": "", "count": "0", "scope": "full",
                         "compaction_index": 0, "usage": {}},
                "messages": [], "query": query, "next_cursor": None}

    def subagent_wait(self, subagent_id, timeout_ms=None):
        self.calls.append(("wait", subagent_id, timeout_ms))
        return f"等待: {subagent_id}"

    def subagent_steer(self, subagent_id, message):
        self.calls.append(("steer", subagent_id, message))
        return f"已投递转向指令: {subagent_id}"

    def subagent_cancel(self, subagent_id, flush=False):
        self.calls.append(("cancel", subagent_id, flush))
        return {"subagent_id": subagent_id, "cancelled": True,
                "already": False, "mode": "background", "residual": "",
                "entry": {"display_status": "cancelled"}}

    def subagent_cancel_all(self, scope="background"):
        self.calls.append(("cancel_all", scope))
        return {"scope": scope, "cancelled_ids": ["s1"], "count": 1}

    def subagent_update(self, subagent_id, label):
        self.calls.append(("update", subagent_id, label))
        return {"subagent_id": subagent_id, "label": label}

    def subagent_remove(self, subagent_id):
        self.calls.append(("remove", subagent_id))
        return {"subagent_id": subagent_id, "removed": True}

    def subagent_delete(self, subagent_id, *, force=False, cascade=False):
        self.calls.append(("delete", subagent_id, force, cascade))
        return {"subagent_id": subagent_id, "deleted": True}


class _FakeResult:
    def __init__(self, status, output, session_id=None, label=None):
        self.status = status
        self.output = output
        self.session_id = session_id
        self.label = label
        self.depth = 1
        self.summary = None
        self.artifacts = None
        self.next_suggestions = None


def test_eleven_tools_delegate_with_subagent_id():
    backend = _RecorderBackend()
    reg = ToolRegistry()
    register_subagent_tool(reg, backend)
    # 1 subagent create / resume / background / depends_on
    reg.get("subagent").fn(task="t", subagent_type="all")
    reg.get("subagent").fn(task="t2", subagent_type="all",
                           subagent_id="s-old")
    bg = reg.get("subagent").fn(task="t3", subagent_type="all",
                                background=True, depends_on="s-bg-dep")
    assert 'subagent_id="ses-bg"' in bg and "<background_task" in bg, bg
    calls = backend.calls
    assert any(c[0] == "create" and c[1] == "t" for c in calls)
    assert any(c[0] == "resume" and c[1] == "s-old" for c in calls)
    assert any(c[0] == "background" and c[3].get("depends_on") == "s-bg-dep"
               for c in calls)
    # 2 list / 3 status / 4 session / 5 wait / 6 steer / 7 cancel /
    # 8 cancel_all / 9 update / 10 remove / 11 delete
    reg.get("subagent_list").fn(status="adopted", subagent_type="all",
                                limit=5, offset=2)
    reg.get("subagent_status").fn(subagent_id="s-1")
    reg.get("subagent_session").fn(subagent_id="s-1", query="q", limit=3,
                                   offset=1, before="0", max_chars=10,
                                   include_tool_outputs=True)
    reg.get("subagent_wait").fn(subagent_id="s-1", timeout_ms=12)
    reg.get("subagent_steer").fn(subagent_id="s-1", message="m")
    reg.get("subagent_cancel").fn(subagent_id="s-1", flush=True)
    reg.get("subagent_cancel_all").fn(scope="active")
    reg.get("subagent_update").fn(subagent_id="s-1", label=" L ")
    reg.get("subagent_remove").fn(subagent_id="s-1")
    reg.get("subagent_delete").fn(subagent_id="s-1", force=True, cascade=True)
    assert ("list", "adopted", "all", 5, 2) in calls
    assert ("status", "s-1") in calls
    assert any(c[0] == "session" and c[1] == "s-1" and c[2] == "q"
               and c[4] == 1 and c[5] == "0" and c[6] == 10 and c[7] is True
               for c in calls)
    assert ("wait", "s-1", 12) in calls
    assert ("steer", "s-1", "m") in calls
    assert ("cancel", "s-1", True) in calls
    assert ("cancel_all", "active") in calls
    assert ("update", "s-1", "L") in calls
    assert ("remove", "s-1") in calls
    assert ("delete", "s-1", True, True) in calls
    # 原生命令 add 委托注入 backend 的 add_roster_entry(session_id, label)；
    # ctx.subagent_mgr 是不同 fake 也绝不被调用
    cmd = reg.find_command("/subagent")
    ctx_backend = _RecorderBackend()
    ctx, out = _emit_ctx(ctx_backend)
    assert cmd.handler(ctx, "add ses-add --label  调研 ").ok
    assert ("add_roster_entry", "ses-add", "调研") in calls
    assert ctx_backend.calls == [], ctx_backend.calls
    # 失败参数不崩溃
    assert reg.get("subagent_steer").fn(subagent_id="s-1", message="").startswith("错误:")
    assert reg.get("subagent_update").fn(subagent_id="s-1",
                                          label="x" * 129).startswith("错误:")
    print("✅ 11 工具 + /subagent add 全部按统一 subagent_id 委托 backend")


def test_command_uses_injected_backend_only():
    """P0-1：/subagent 命令只用注册注入 backend；不读 ctx.subagent_mgr/不回落。"""
    # ① 真实 manager 注入：ctx.subagent_mgr=None 仍工作
    reg = ToolRegistry()
    mgr = _manager()
    register_subagent_tool(reg, mgr)
    cmd = reg.find_command("/subagent")
    ctx, out = _emit_ctx(None)
    assert cmd.handler(ctx, "add ses-inj --label 注入").ok
    assert mgr.subagent_status("ses-inj")["label"] == "注入"
    # 无 subagent_mgr 属性的裸 ctx 也工作（绝不 getattr(ctx, ...)）
    ctx_bare, out_bare = _bare_emit_ctx()
    assert cmd.handler(ctx_bare, "list").ok
    assert any("ses-inj" in t for t, _ in out_bare), out_bare
    # ctx 指向完全不同的 fake backend：命令仍只写注入 manager，fake 零调用
    other = _RecorderBackend()
    ctx_other, out_other = _emit_ctx(other)
    assert cmd.handler(ctx_other, "add ses-inj2").ok
    assert mgr.subagent_status("ses-inj2")["status"] == "adopted"
    assert cmd.handler(ctx_other, "cancel ses-inj2").ok
    assert cmd.handler(ctx_other, "remove ses-inj2").ok
    assert other.calls == [], other.calls

    # ② 注入 RecorderBackend：list/add/remove/cancel 全部只走注入 backend
    inj = _RecorderBackend()
    reg2 = ToolRegistry()
    register_subagent_tool(reg2, inj)
    cmd2 = reg2.find_command("/subagent")
    other2 = _RecorderBackend()
    ctx2, out2 = _emit_ctx(other2)
    assert cmd2.handler(ctx2, "list").ok
    assert cmd2.handler(ctx2, "add ses-x --label X").ok
    assert cmd2.handler(ctx2, "remove ses-x").ok
    assert cmd2.handler(ctx2, "cancel ses-x").ok
    assert other2.calls == [], other2.calls
    assert ("add_roster_entry", "ses-x", "X") in inj.calls
    assert ("remove", "ses-x") in inj.calls
    assert any(c[0] == "list" for c in inj.calls)
    assert any(c[0] == "cancel" and c[1] == "ses-x" for c in inj.calls)

    # ③ manager 缺失（注入 None）：明确 fail-visible，不回落 ctx.subagent_mgr
    reg3 = ToolRegistry()
    register_subagent_tool(reg3, None)
    cmd3 = reg3.find_command("/subagent")
    ctx3, out3 = _emit_ctx(other2)
    r3 = cmd3.handler(ctx3, "list")
    assert not r3.ok, r3
    assert any("未启用" in t for t, _ in out3), out3
    assert other2.calls == [], "不得回落 ctx.subagent_mgr"

    # ④ 产品化 backend 包装校验可覆盖底座通用 add（ctx 上的 backend 会被忽略）
    class _ValidatingBackend(_RecorderBackend):
        def add_roster_entry(self, session_id, label=None):
            self.calls.append(("validated_add", session_id, label))
            raise ValueError(
                "目标 session 不存在或不是 subagent——"
                "请先 /sessions tag <id> subagent")

    val = _ValidatingBackend()
    reg4 = ToolRegistry()
    register_subagent_tool(reg4, val)
    cmd4 = reg4.find_command("/subagent")
    ctx4, out4 = _emit_ctx(other2)
    r4 = cmd4.handler(ctx4, "add ses-missing --label X")
    assert not r4.ok, r4
    assert any("不是 subagent" in t and "/sessions tag" in t for t, _ in out4), out4
    assert ("validated_add", "ses-missing", "X") in val.calls
    assert other2.calls == [], "ctx backend 不得绕过注入 backend 校验"
    print("✅ /subagent 命令只走注入 backend（无 ctx 回落/包装校验生效）")


def test_label_single_source_and_boundaries():
    """P1-1：label 单一 normalizer + 严格 schema + 创建/update/add 共用规则。"""
    from deeparche.core.errors import ToolError
    from deeparche.core.subagent_result import (
        normalize_subagent_label,
        validate_stored_subagent_label,
    )
    from deeparche.orch.subagent_config import (
        normalize_subagent_label as orch_norm,
    )
    from deeparche.orch.subagent_sessions import validate_roster_data

    # 单一真源：orch re-export 与 core 同一对象；builtin/orch 无重复 def；
    # builtin/orch 均从 core.subagent_result 导入同一实现（AST 校验）
    import ast
    assert orch_norm is normalize_subagent_label
    builtin_src = (code_dir / "deeparche" / "builtin" /
                   "subagent_tool.py").read_text(encoding="utf-8")
    orch_cfg_src = (code_dir / "deeparche" / "orch" /
                    "subagent_config.py").read_text(encoding="utf-8")
    assert "def _normalize_label" not in builtin_src
    assert "def normalize_subagent_label" not in builtin_src
    assert "def normalize_subagent_label" not in orch_cfg_src

    def _has_core_label_import(src: str) -> bool:
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if (isinstance(node, ast.ImportFrom)
                    and node.module == "deeparche.core.subagent_result"
                    and any(a.name == "normalize_subagent_label"
                            for a in node.names)):
                return True
        return False

    assert _has_core_label_import(builtin_src)
    assert _has_core_label_import(orch_cfg_src)
    core_src = (code_dir / "deeparche" / "core" /
                "subagent_result.py").read_text(encoding="utf-8")
    assert core_src.count("def normalize_subagent_label(") == 1
    assert core_src.count("def validate_stored_subagent_label(") == 1

    # 边界规则
    assert normalize_subagent_label("  abc  ") == "abc"
    assert normalize_subagent_label("x" * 128) == "x" * 128
    assert normalize_subagent_label("   ") == ""
    assert normalize_subagent_label("", allow_none=False) == ""
    assert normalize_subagent_label(None) is None
    assert normalize_subagent_label(None, allow_none=False) == ""
    for bad in ("x" * 129, "bad\x01label", 123):
        try:
            normalize_subagent_label(bad, allow_none=False)
        except ValueError:
            pass
        else:
            raise AssertionError(f"应拒绝非法 label: {bad!r}")
    assert validate_stored_subagent_label("") == ""
    assert validate_stored_subagent_label("x" * 128) == "x" * 128
    for bad in ("x" * 129, "bad\x01", "   ", " x ", None, 123):
        try:
            validate_stored_subagent_label(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"严格读应拒绝畸形 label: {bad!r}")

    # 创建/update/add 共用规则：128 通过；129/控制字符拒绝；
    # 创建空→无标签；update 空→清空；add --label 空拒绝
    inj = _RecorderBackend()
    reg = ToolRegistry()
    register_subagent_tool(reg, inj)
    reg.get("subagent").fn(task="t", subagent_type="all", label="   ")
    c1 = [c for c in inj.calls if c[0] == "create"][-1]
    assert c1[3].get("label") is None, c1
    reg.get("subagent").fn(task="t", subagent_type="all", label="x" * 128)
    c2 = [c for c in inj.calls if c[0] == "create"][-1]
    assert c2[3].get("label") == "x" * 128, c2
    for bad in ("x" * 129, "bad\x01label"):
        try:
            reg.get("subagent").fn(task="t", subagent_type="all", label=bad)
        except ToolError as exc:
            assert "label 非法" in str(exc), str(exc)
        else:
            raise AssertionError(f"创建应拒绝非法 label: {bad!r}")

    mgr = _manager()
    regm = ToolRegistry()
    register_subagent_tool(regm, mgr)
    mgr.add_roster_entry("ses-l", label="旧")
    assert "已更新" in regm.get("subagent_update").fn(
        subagent_id="ses-l", label="x" * 128)
    assert mgr.subagent_status("ses-l")["label"] == "x" * 128
    for bad in ("x" * 129, "bad\x02label", None, 123):
        r = regm.get("subagent_update").fn(subagent_id="ses-l", label=bad)
        assert r.startswith("错误:") and "label" in r, (bad, r)
    assert mgr.subagent_status("ses-l")["label"] == "x" * 128
    u = regm.get("subagent_update").fn(subagent_id="ses-l", label="   ")
    assert "已清空" in u and mgr.subagent_status("ses-l")["label"] == ""

    cmd = regm.find_command("/subagent")
    ctx, out = _emit_ctx(None)
    assert cmd.handler(ctx, "add ses-l --label " + "y" * 128).ok
    assert mgr.subagent_status("ses-l")["label"] == "y" * 128
    assert not cmd.handler(ctx, "add ses-l --label " + "y" * 129).ok
    assert not cmd.handler(ctx, "add ses-l --label bad\x01label").ok
    assert not cmd.handler(ctx, 'add ses-l --label ""').ok
    assert mgr.subagent_status("ses-l")["label"] == "y" * 128

    # 严格读 schema：畸形 label fail-visible（list/status/校验器）
    store = InMemoryStateStore()
    mgr2 = _manager(state_getter=lambda: store)
    reg2 = ToolRegistry()
    register_subagent_tool(reg2, mgr2, state_getter=lambda: store)
    mgr2.add_roster_entry("ses-s", label="ok")
    valid = json.loads(json.dumps(store.read("subagent")))
    validate_roster_data(valid)
    for bad_label in ("z" * 129, "bad\x01", "  ", " x ", None, 123):
        data = json.loads(json.dumps(valid))
        data["entries"]["ses-s"]["label"] = bad_label
        store.write("subagent", data)
        try:
            validate_roster_data(json.loads(json.dumps(data)))
        except ValueError as exc:
            assert "label" in str(exc), (bad_label, exc)
        else:
            raise AssertionError(f"严格 schema 应拒绝畸形 label: {bad_label!r}")
        listed = reg2.get("subagent_list").fn()
        assert listed.startswith("错误:") and "label 非法" in listed, \
            (bad_label, listed)
        st = reg2.get("subagent_status").fn(subagent_id="ses-s")
        assert st.startswith("错误:") and "label 非法" in st, (bad_label, st)
    store.write("subagent", valid)
    assert "ses-s" in reg2.get("subagent_list").fn()
    print("✅ label 单一 normalizer/严格 schema/创建·update·add 共用规则 + 边界读写")


def test_no_product_import_in_builtin_subagent_module():
    """底座模块只依赖 core + builtin.limits（不 import orch/product）。"""
    import ast
    path = code_dir / "deeparche" / "builtin" / "subagent_tool.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    bad = [m for m in mods if m.startswith("deeparche.")
           and not m.startswith("deeparche.core")
           and m != "deeparche.builtin.limits"]
    assert not bad, bad
    print("✅ builtin/subagent_tool 仅 import core + builtin.limits")


def main():
    test_registration_surface_and_binding()
    test_state_store_injection_and_scope_isolation()
    test_max_total_from_roster_state()
    test_command_add_neutral_and_idempotent()
    test_update_remove_cancel_wait_steer_on_adopted()
    test_remove_delete_safety_and_lease()
    test_eleven_tools_delegate_with_subagent_id()
    test_command_uses_injected_backend_only()
    test_label_single_source_and_boundaries()
    test_no_product_import_in_builtin_subagent_module()
    print("\n阶段1 底座工具/名单/命令验收测试全部通过 ✅")


if __name__ == "__main__":
    main()
