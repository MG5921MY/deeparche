"""会话级工具状态存储测试（R6，2026-10-12）—— 按**新分层**。

三层各自职责：
1. `core/state.py` —— **协议** + 内存实现（默认**不落盘**；零约定零 I/O）；
2. `product/tools/_state.py` —— **工具自持的完整策略**（落盘 + 信封 + key 校验 + 全部定制点）；
3. 会话生命周期（fork 复制 / 跨工作区复制 / 删除清理）—— **不在本文件**：2026-10-13
   收口到 `product/orch/session_store.py` 的**旁路产物名册**（按目录整体搬运），
   测试见 `tests/test_session_sidecars.py`。本文件只测 1 + 2 + 落点。

运行：`python tests/test_session_state.py`
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.core.state import InMemoryStateStore, StateStore  # noqa: E402
from deeparche.product.tools._state import (  # noqa: E402
    StateStoreError,
    ToolStateStore,
    safe_tool_key,
    session_state_dir,
    session_tool_state,
)


def _tmp(tag: str) -> str:
    return scratch_path(f"sstate_{tag}_")


# ---- 1) core：协议 + 内存实现（默认不落盘）----

def test_protocol_and_in_memory():
    """`InMemoryStateStore` 满足协议；进程内读写；**不落盘**（零 I/O）。"""
    store = InMemoryStateStore()
    assert isinstance(store, StateStore), "内存实现应满足 core 协议（runtime_checkable）"
    assert store.read("k") is None                      # 首读为空是**正常路径**
    store.write("k", {"v": 1})
    assert store.read("k") == {"v": 1}
    assert store.keys() == ["k"]
    assert store.delete("k") is True
    assert store.delete("k") is False
    print("✅ core 协议 + 内存实现（默认不落盘）")


# ---- 2) 工具自持策略：key 校验 / 信封 / 定制点 ----

def test_safe_tool_key_rules():
    """key 规则：合法规范化；非法/保留名/穿越 ⇒ **可见拒绝**（不静默改写）。"""
    assert safe_tool_key("todo") == "todo"
    assert safe_tool_key("My_Tool-1") == "my_tool-1"
    for bad in ("", "   ", "a/b", "a\\b", "..", "../x", "a b", "a" * 65, "con", "NUL"):
        try:
            safe_tool_key(bad)
            raise AssertionError(f"非法 key 应被拒绝: {bad!r}")
        except ValueError:
            pass
    print("✅ safe_tool_key（规范化 + 非法/保留名/穿越可见拒绝）")


def test_tool_store_roundtrip_and_envelope():
    """落盘往返：**信封**由策略打（schema/updated_at），`read` 只给 `data`。"""
    store = ToolStateStore(_tmp("rt"), tool="todo")
    store.write("todo", {"seq": 3, "tasks": {"todo-1": {"status": "pending"}}})
    assert store.read("todo") == {"seq": 3, "tasks": {"todo-1": {"status": "pending"}}}
    import json
    raw = json.loads(store.path_for("todo").read_text(encoding="utf-8"))
    assert raw["schema"] == "todo/v1", raw
    assert isinstance(raw["updated_at"], float), raw
    assert store.read("missing") is None                # 缺 key ⇒ None（正常路径）
    assert store.keys() == ["todo"], store.keys()
    print("✅ ToolStateStore 往返 + 统一信封 + 缺 key ⇒ None")


def test_customizable_points():
    """**定制点**（用户要求"文件名/目录等可完全自定义或传参"）：逐个生效。"""
    root = _tmp("cust")
    # ① 自定义文件名策略 + ② 自定义序列化（这里仍用 JSON，但走自定义函数）
    store = ToolStateStore(
        root, tool="my_index",
        filename_of=lambda key: f"idx-{key}.dat",
        suffix=".dat",
        encode=lambda d: repr(d).encode("utf-8"),
        decode=lambda b: eval(b.decode("utf-8")),      # noqa: S307 —— 测试内自造格式
        normalize_key=lambda k: str(k).lower(),
        atomic=False,
    )
    store.write("main", {"files": 2})
    assert store.path_for("main").name == "idx-main.dat", store.path_for("main")
    assert store.read("main") == {"files": 2}
    assert not [p for p in store.root.iterdir() if p.name.startswith(".")]
    # ③ 自定义 key 规则（此处允许大写，不走 safe_tool_key）
    assert store.path_for("MAIN").name == "idx-main.dat"
    print("✅ 定制点生效（文件名/后缀/序列化/key 规则/原子性可换）")


def test_corrupt_is_visible():
    """损坏 / 缺信封 ⇒ `StateStoreError`（**可见失败**，不装作没数据）。"""
    store = ToolStateStore(_tmp("bad"), tool="x")
    store.write("k", {"v": 1})
    store.path_for("k").write_text("{broken", encoding="utf-8")
    try:
        store.read("k")
        raise AssertionError("损坏状态应可见失败")
    except StateStoreError:
        pass
    store.path_for("k").write_text('{"nope": 1}', encoding="utf-8")
    try:
        store.read("k")
        raise AssertionError("缺信封应可见失败")
    except StateStoreError:
        pass
    print("✅ 损坏/缺信封 ⇒ StateStoreError（可见失败）")


def test_subkeys_and_atomic_no_leftover():
    """子键（`<key>.<sub>`）+ 原子写**不留临时文件**。"""
    root = _tmp("sub")
    store = ToolStateStore(root, tool="code_index")
    store.write("main", {"v": 1})
    store.write("main.docs", {"v": 2})                 # 子键（工具自定）
    assert set(store.keys()) == {"main", "main.docs"}, store.keys()
    leftovers = [p.name for p in store.root.iterdir() if p.name.startswith(".")]
    assert not leftovers, f"原子写残留：{leftovers}"
    print("✅ 子键 + 原子写无残留")


# ---- 3) 会话绑定（落点单源）----

def test_register_product_tools_wires_session_state():
    """**接线契约**（2026-10-13 真实 CLI 抓出的缺陷的回归锁）。

    `register_product_tools(session_id_getter=...)` **一个入参**必须让会话级家族
    同时落到会话级落点：`todo` / `memory`（builtin——注册函数参数注入）与
    `goal`（pack——工具状态注册表）。此前装配层从**错误对象**取会话 id
    （`ctx_ref["ctx"]` 实为 ContextManager）⇒ 两者**都静默退回内存**：工具调用
    成功、状态却从不落盘（真实 CLI 实测）。服务面更是**完全没接线**
    （`default_register_tools` 不传该参数）。
    """
    from pathlib import Path

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch import paths as P
    from deeparche.product.tools.registry import register_product_tools

    wd, sid = _tmp("wire"), "ses_wire1"
    sessions_dir = Path(wd) / P.SESSIONS_DIR
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=wd, session_id_getter=lambda: sid)
    assert "接线验证" in reg.get("todo").fn("add", description="接线验证")
    assert (session_state_dir(sessions_dir, sid) / "todo.json").is_file(), \
        "todo（builtin——参数注入）未落到会话级落点"
    assert "已建立本会话目标" in reg.get("goal_set").fn("接线验证目标")
    assert (session_state_dir(sessions_dir, sid) / "goal.json").is_file(), \
        "goal（pack——按注册表实例取）未落到会话级落点"
    assert "已保存记忆" in reg.get("memory").fn(
        action="save", scope="session", body="接线验证记忆")
    assert (session_state_dir(sessions_dir, sid) / "memory.json").is_file(), \
        "memory（builtin——参数注入）未落到会话级落点"

    # 未就绪（getter 返回 None）⇒ 退回内存（**默认不落盘**——底座语义）
    wd2 = _tmp("wire2")
    reg2 = ToolRegistry()
    register_product_tools(reg2, work_dir=wd2, session_id_getter=lambda: None)
    reg2.get("todo").fn("add", description="未就绪")
    reg2.get("memory").fn(action="save", scope="session", body="未就绪记忆")
    assert not (Path(wd2) / P.SESSIONS_DIR / "None" / ".state").exists()
    assert not (Path(wd2) / P.SESSIONS_DIR / "None.state").exists()
    assert list((Path(wd2) / P.SESSIONS_DIR).glob("*.state")) == [], \
        "会话未就绪不得造旧 sibling 状态目录"
    assert list((Path(wd2) / P.SESSIONS_DIR).rglob(".state")) == [], \
        "会话未就绪不得造状态目录"
    print("✅ register_product_tools 一个入参接线会话家族"
          "（todo+memory+goal）+ 未就绪退回内存")


def test_tool_state_getter_is_per_registry():
    """**取值器按注册表实例绑定**（F4——2026-10-13 修进程级全局串台）。

    缺陷（实测探针）：此前取值器存在**进程级** `_GETTERS`（键只有工具名）⇒ 同进程
    第二个 runtime / 工作区注册后**覆盖**第一个 ⇒ 第一个工作区的 goal 工具读写
    **第二个工作区**的会话状态（与 `api/runtime.py` 自述"同一进程可有多个 runtime
    ⇒ 不能用进程级全局"自相矛盾）。现挂在**该注册表对象**上。
    """
    from pathlib import Path

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch import paths as P
    from deeparche.product.tools.registry import register_product_tools

    wa, wb = _tmp("getterA"), _tmp("getterB")
    reg_a, reg_b = ToolRegistry(), ToolRegistry()
    register_product_tools(reg_a, work_dir=wa, session_id_getter=lambda: "ses_a1")
    register_product_tools(reg_b, work_dir=wb, session_id_getter=lambda: "ses_b1")

    assert "已建立本会话目标" in reg_a.get("goal_set").fn("A 的目标")
    assert "已建立本会话目标" in reg_b.get("goal_set").fn("B 的目标")

    a_state = session_state_dir(Path(wa) / P.SESSIONS_DIR, "ses_a1") / "goal.json"
    b_state = session_state_dir(Path(wb) / P.SESSIONS_DIR, "ses_b1") / "goal.json"
    assert a_state.is_file(), f"A 的注册表应写 A 的会话：{a_state}"
    assert b_state.is_file(), f"B 的注册表应写 B 的会话：{b_state}"
    # A 的状态里必须是 A 的目标（未被 B 覆盖）
    assert "A 的目标" in a_state.read_text("utf-8"), a_state.read_text("utf-8")
    print("✅ 取值器按注册表实例绑定（同进程多 runtime 不串台）")


def test_session_binding_path_is_single_source():
    """会话绑定落点：`<sessions_dir>/<sid>/.state/<工具>.json`（**单源**）。

    生命周期（fork/copy/delete）不在这里测——见 `tests/test_session_sidecars.py`。
    """
    from pathlib import Path

    sessions_dir = Path(_tmp("sess"))
    sid = "ses_old1"
    expected_dir = sessions_dir / sid / ".state"
    assert session_state_dir(sessions_dir, sid) == expected_dir
    old_sibling = sessions_dir / f"{sid}.state"
    old_sibling.mkdir(parents=True, exist_ok=True)
    (old_sibling / "goal.json").write_text('{"data":{"id":"legacy"}}',
                                          encoding="utf-8")
    store = session_tool_state(sessions_dir, sid, tool="goal")
    assert store.path_for("goal").parent == expected_dir
    assert store.path_for("goal").name == "goal.json"
    assert store.read("goal") is None, "新运行时不得读取旧 sibling .state"
    store.write("goal", {"id": "g1", "state": "active"})
    assert store.read("goal") == {"id": "g1", "state": "active"}
    assert (expected_dir / "goal.json").is_file()
    assert (old_sibling / "goal.json").read_text(encoding="utf-8") == \
        '{"data":{"id":"legacy"}}'
    # 会话 id 来自外部输入 ⇒ 经 key 校验（防路径穿越）
    try:
        session_state_dir(sessions_dir, "../evil")
        raise AssertionError("非法会话 id 应被拒绝")
    except ValueError:
        pass
    print("✅ 会话绑定落点单源 `<sid>/.state`（含路径穿越防护；不读旧 sibling）")


def test_todo_uses_injected_state_and_survives_restart():
    """**R3 端到端**：`todo` 经注入的 `StateStore` 落盘 ⇒ 模拟重启后清单仍在。

    这是"todo 落盘"的核心价值：此前 todo 是进程内 dict（重启即丢、resume 不恢复）。
    """
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.todo_tool import register_todo_tool
    from deeparche.product.tools._state import session_state_getter

    sessions_dir = _tmp("todo")
    sid = "ses_todo1"
    getter = session_state_getter(sessions_dir, lambda: sid, tool="todo")

    # 第一次"运行"：加两条任务、更新一条
    reg1 = ToolRegistry()
    register_todo_tool(reg1, state_getter=getter)
    fn1 = reg1.get("todo").fn
    assert "todo-1" in fn1("add", description="读需求")
    assert "todo-2" in fn1("add", description="改代码")
    assert "已更新" in fn1("update", id="todo-1", status="completed")
    assert "[completed]" in fn1("list")

    # 第二次"运行"（新 registry = 新进程语义；同一会话）⇒ 清单**仍在**
    reg2 = ToolRegistry()
    register_todo_tool(reg2, state_getter=getter)
    fn2 = reg2.get("todo").fn
    listed = fn2("list")
    assert "[completed]" in listed and "读需求" in listed, listed
    assert "todo-2" in listed
    # `seq` 也落盘 ⇒ 新任务 id 不与旧任务撞名
    assert "todo-3" in fn2("add", description="跑回归")

    # 未注入（默认）⇒ 内存：**不落盘**（另起一个 registry 看不到）
    reg3 = ToolRegistry()
    register_todo_tool(reg3)
    fn3 = reg3.get("todo").fn
    assert "todo-1" in fn3("add", description="内存任务")
    reg4 = ToolRegistry()
    register_todo_tool(reg4)
    assert reg4.get("todo").fn("list") == "（无任务）", "默认应不落盘（内存隔离）"
    print("✅ todo 经注入状态落盘（模拟重启后仍在）+ 默认内存不落盘")


def test_context_window_usage_bounded_across_restart():
    """Phase 3a：会话重启后模型窗口/usage 仍有界；工具状态互不污染。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn, Usage

    ctx = ContextManager("SYS")
    for i in range(8):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(
            Turn(role="assistant", parts=[Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=10 + i, output_tokens=1))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    tail = next(t.event_id for t in ctx.turns
                if t.role == "user" and (t.text or "") == "u7")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": tail, "pinned_ids": [], "prefix_ids": [],
    })
    events = [e.to_dict() for e in ctx.events]
    resumed = ContextManager.from_events(
        "SYS", events, usage_ledger=ctx.export_usage())
    assert resumed.context_window is not None
    window_ids = set(resumed.context_window.event_ids)
    assert set(resumed._usage) <= window_ids
    assert len(resumed._usage) == 1  # a7
    assert resumed._sent_ids <= window_ids
    assert len(resumed._turns_cache or []) == 3  # SUM + u7 + a7

    # 工具状态是独立存储：窗口事件不得写入工具信封/目录。
    store = ToolStateStore(_tmp("win"), tool="goal")
    store.write("goal", {"state": "active"})
    assert store.read("goal") == {"state": "active"}
    assert not [p for p in store.root.iterdir() if p.name.startswith(".")]
    print("✅ 会话重启：模型窗口/usage 有界；工具状态独立")


if __name__ == "__main__":
    setup_stdout()
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"会话状态存储测试: {len(fns) - failed}/{len(fns)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"会话状态存储测试全部通过 ✅（{len(fns)} 项）")
