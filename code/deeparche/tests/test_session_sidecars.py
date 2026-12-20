"""会话旁路产物统一管理测试（2026-10-13）。

被测对象：**"一个会话的产物集合"的单一权威** ——
底座 `orch/session.py`（`SessionEntry` + `session_entries` + 搬运/清理原语）
与产品名册 `product/orch/session_store.py`（`Sidecar` + 三入口 + 构造单源）。

覆盖（每条对应一个真实缺口或设计承诺）：
1. 扁平产物 `rel` == 文件名（与历史 `session_files` 语义逐字一致）；
2. `.state/` **按目录**枚举（⇒ 新增工具零登记）+ **不造空目录** + 临时文件不入条目；
3. 跨工作区复制**带上** `.state/`（缺口①：此前被 `is_file()` 漏掉）+ sha256 一致；
4. `--move` 覆盖旁路产物；目标同名 ⇒ 拒绝且**零写入**；
5. 复制失败 ⇒ 回滚（目标不留半套，含空掉的父目录）；
6. `fork_sidecars` **复制**（非移动）；删除经 `delete` 清产物 + 不留空壳目录；
   （F5 2026-10-13：`drop_sidecars` 已删——同一批产物只能有一条清理路径）
7. `delete()` = 产物全清（缺口②：WAL 孤儿 + `.state/`）；
8. **登记制零改动**：临时注册一个新家族 ⇒ fork / copy / drop 三入口自动覆盖；
9. **构造单源**：`make_session_store` 装扫描器；裸 `FileSessionStore` 不装
   （= 历史行为——平台零约定，靠依赖倒置注入）。

运行：`python tests/test_session_sidecars.py`
"""

import hashlib
import os
import shutil
import sys
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402
from deeparche.tests.support.context_fixture import write_event_session

from deeparche.orch.session import (  # noqa: E402
    FileSessionStore,
    SessionEntry,
    copy_session_entries,
)
from deeparche.orch.session_lock import SessionLease  # noqa: E402
from deeparche.product.orch.session_store import (  # noqa: E402
    clear_sidecars,
    fork_sidecars,
    install_default_sidecars,
    make_session_store,
    register_sidecar,
)
from deeparche.product.tools._state import (  # noqa: E402
    session_state_dir,
    session_tool_state,
)


def _tmp(tag: str) -> str:
    return scratch_path(f"sidecar_{tag}_")


def _write(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _snapshot_files(root: Path) -> dict:
    out: dict = {}
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        try:
            data = p.read_bytes()
        except PermissionError:
            data = None          # Windows 活跃 OS 锁文件不可读；只比名字/大小
        out[p.relative_to(root).as_posix()] = (p.stat().st_size, data)
    return out


# ---- 1) 扁平产物：rel == 文件名（历史语义逐字一致）----

def test_flat_rel_is_filename():
    d = _tmp("flat")
    store = make_session_store(d)
    write_event_session(store, "s1", "sys", [{"role": "user", "content": "m"}])
    entries = store.session_entries("s1")
    assert entries, "会话本体应有条目（session.meta.json + session.db）"
    assert {e.rel for e in entries} == {
        "s1/session.meta.json", "s1/session.db"}, entries
    assert {e.rel for e in entries} == {
        e.relative_to(store.sessions_dir).as_posix()
        for e in store.session_files("s1")}, "session_files 应仍是同一集合"
    assert store.session_entries("no-such") == []
    print("✅ 会话产物 rel = <sid>/...（session.meta.json + session.db）")


# ---- 2) `.state/`：按目录枚举 + 不造空目录 + 跳过临时文件 ----

def test_state_dir_enumeration():
    d = _tmp("state")
    store = make_session_store(d)
    write_event_session(store, "s1", "sys", [{"role": "user", "content": "m"}])
    # 未写状态 ⇒ 无条目，且**不造**空目录（否则凭空多一个条目）
    assert not session_state_dir(d, "s1").exists()
    assert not any(".state" in e.rel for e in store.session_entries("s1"))
    # 任意工具（**不登记**）写了状态 ⇒ 自动被携带（⇒ 新增工具零登记）
    session_tool_state(d, "s1", tool="todo").write("todo", {"seq": 1})
    session_tool_state(d, "s1", tool="brand_new_tool").write("brand_new_tool", {"x": 1})
    rels = [e.rel for e in store.session_entries("s1")]
    assert "s1/.state/todo.json" in rels, rels
    assert "s1/.state/brand_new_tool.json" in rels, rels
    assert not any(r.startswith("s1.state/") for r in rels), rels
    # 原子写的临时文件（点开头）不是产物
    _write(session_state_dir(d, "s1") / ".todo.json.abcd.tmp")
    assert not any(e.rel.endswith(".tmp") for e in store.session_entries("s1"))
    # **嵌套**条目（F6 2026-10-13）：此前只 `iterdir()` 一层 ⇒ 嵌套产物在
    # fork / 跨工作区复制 / 删除时被**静默漏掉**（"按目录枚举"只对扁平条目成立）
    _write(session_state_dir(d, "s1") / "sub" / "deep.json", b'{"x": 1}')
    _write(session_state_dir(d, "s1") / ".hidden" / "h.json", b'{"y": 2}')
    rels2 = [e.rel for e in store.session_entries("s1")]
    assert "s1/.state/sub/deep.json" in rels2, rels2
    assert not any("/.hidden/" in r for r in rels2), rels2   # 点开头目录整体跳过
    print("✅ .state/ 按目录**递归**枚举（新增工具零登记 + 嵌套不漏 + 跳过临时/隐藏）")


# ---- 3) 跨工作区复制：带上 `.state/` + 字节一致 + 原会话保留 ----

def test_copy_carries_state():
    a, b = _tmp("cpA"), _tmp("cpB")
    src = make_session_store(a)
    write_event_session(src, "s1", "sys", [{"role": "user", "content": "m"}])
    session_tool_state(a, "s1", tool="goal").write("goal", {"id": "g1"})

    dst = make_session_store(b)
    result = src.copy_to("s1", dst)
    assert result["ok"], result
    rels = [rel for rel, _ in result["copied"]]
    assert "s1/.state/goal.json" in rels, rels
    for rel, digest in result["copied"]:
        assert hashlib.sha256((Path(b) / rel).read_bytes()).hexdigest() == digest, rel
    assert session_tool_state(b, "s1", tool="goal").read("goal") == {"id": "g1"}
    # 原会话保留（复制非移动）
    assert src.load_window("s1") is not None
    assert session_tool_state(a, "s1", tool="goal").read("goal") is not None
    print("✅ 跨工作区复制带上 .state/（缺口①修复）+ sha256 一致 + 原会话保留")


# ---- 4) move 语义 + 不覆盖 ----

def test_move_and_no_overwrite():
    a, b = _tmp("mvA"), _tmp("mvB")
    src = make_session_store(a)
    write_event_session(src, "s1", "sys", [{"role": "user", "content": "m"}])
    session_tool_state(a, "s1", tool="todo").write("todo", {"seq": 1})
    dst = make_session_store(b)
    # 目标已有同名旁路产物（会话目录内）⇒ 拒绝（不覆盖、零写入）
    _write(Path(b) / "s1" / ".state" / "todo.json", b"{}")
    result = src.copy_to("s1", dst)
    assert result["ok"] is False and result["reason"] == "exists", result
    assert not (Path(b) / "s1" / "session.meta.json").exists(), "拒绝时不得写入会话文件"
    assert not (Path(b) / "s1" / "session.db").exists(), "拒绝时不得写入会话文件"
    assert (Path(b) / "s1" / ".state" / "todo.json").read_bytes() == b"{}"
    assert session_tool_state(a, "s1", tool="todo").read("todo") == {"seq": 1}
    # 清目标 ⇒ 显式移动（源 .state 一并移除，不留会话目录空壳）
    shutil.rmtree(Path(b) / "s1", ignore_errors=True)
    moved = src.copy_to("s1", dst, move=True)
    assert moved["ok"] and moved["moved"], moved
    assert not (Path(a) / "s1" / ".state").exists(), "--move 后源旁路产物应移除"
    assert not (Path(a) / "s1").exists(), "--move 后源会话目录不留孤儿"
    print("✅ 目标同名 ⇒ 拒绝（零写入）；--move ⇒ 源旁路产物一并移除")


# ---- 5) 回滚：目标不留半套 ----

def test_rollback_leaves_no_half():
    a, b = _tmp("rbA"), _tmp("rbB")
    _write(Path(a) / "s1.ext" / "aaa.json", b"ok")
    good = Path(a) / "s1.ext" / "aaa.json"
    missing = Path(a) / "s1.ext" / "zzz.json"          # 不存在 ⇒ 触发失败
    entries = [SessionEntry("s1.ext/aaa.json", good),
               SessionEntry("s1.ext/zzz.json", missing)]
    result = copy_session_entries(entries, Path(b))
    assert result["ok"] is False and result["reason"] == "io-error", result
    assert list(Path(b).iterdir()) == [], f"回滚应清空目标（含空掉的父目录）：{list(Path(b).iterdir())}"
    print("✅ 复制失败 ⇒ 回滚（目标不留半套，含空掉的父目录）")


# ---- 6) fork 复制（非移动）+ drop 清产物 ----

def test_fork_and_drop():
    d = _tmp("fd")
    make_session_store(d)                              # 登记产品自带家族
    session_tool_state(d, "s_old", tool="goal").write("goal", {"id": "g"})

    copied = fork_sidecars(d, "s_old", "s_new")
    assert copied == 1, copied
    assert session_tool_state(d, "s_new", tool="goal").read("goal") == {"id": "g"}
    assert session_tool_state(d, "s_old", tool="goal").read("goal") is not None, \
        "fork 应为复制而非移动（原会话保留）"
    assert fork_sidecars(d, "s_none", "s_x") == 0

    # 删除走**唯一**入口（F5 2026-10-13：不再有对称的 drop_sidecars——
    # 双路径清同一批破坏单源，且后者恒 0 ⇒ 提示语成死分支）
    store = make_session_store(d)
    assert store.delete("s_new") is True
    assert not session_state_dir(d, "s_new").exists(), "空目录应一并清掉（不留空壳）"
    assert store.delete("s_none") is False
    print("✅ fork_sidecars 复制（原会话保留）+ delete 清产物不留空壳")


# ---- 7) delete = 产物全清（缺口②：WAL 孤儿 + .state/）----

def test_delete_clears_all_artifacts():
    d = _tmp("del")
    store = make_session_store(d)
    write_event_session(store, "s1", "sys", [{"role": "user", "content": "m"}])
    session_tool_state(d, "s1", tool="todo").write("todo", {"seq": 1})

    assert store.delete("s1") is True
    assert store.session_entries("s1") == [], store.session_entries("s1")
    assert not session_state_dir(d, "s1").exists()
    assert store.delete("s1") is False, "重复删除 ⇒ False（语义不变）"
    print("✅ delete = 产物全清（WAL 孤儿 + .state/——缺口②修复）")


# ---- 8) 登记制零改动（本方案的核心承诺）----

class _ExtSidecar:
    """测试用假家族：`<sid>.ext/data.bin`（形态与 `.state/` 同类，但命名不同）。"""

    kind = "ext_probe"

    def entries(self, sessions_dir, session_id):
        path = Path(sessions_dir) / f"{session_id}.ext" / "data.bin"
        if not path.is_file():
            return []
        return [(f"{session_id}.ext/data.bin", path)]

    def fork_rel(self, rel, old_sid, new_sid):
        old, new = f"{old_sid}.ext", f"{new_sid}.ext"
        return new + rel[len(old):] if rel.startswith(old) else rel


def test_registry_is_zero_change_extension():
    """注册一个新家族 ⇒ copy / fork / drop 三入口**零改动**自动覆盖。"""
    a, b = _tmp("extA"), _tmp("extB")
    register_sidecar(_ExtSidecar())
    try:
        src = make_session_store(a)
        write_event_session(src, "s1", "sys", [{"role": "user", "content": "m"}])
        _write(Path(a) / "s1.ext" / "data.bin", b"\x00\x01")
        # ① 跨工作区复制
        dst = make_session_store(b)
        result = src.copy_to("s1", dst)
        assert result["ok"], result
        assert (Path(b) / "s1.ext" / "data.bin").read_bytes() == b"\x00\x01"
        # ② fork（换名由家族自持）
        assert fork_sidecars(a, "s1", "s2") == 1
        assert (Path(a) / "s2.ext" / "data.bin").read_bytes() == b"\x00\x01"
        assert (Path(a) / "s1.ext" / "data.bin").is_file(), "原会话保留"
        # ③ 删除（唯一入口——经 `session_entries` 收口）
        assert src.delete("s2") is True
        assert not (Path(a) / "s2.ext").exists()
    finally:
        clear_sidecars()
        install_default_sidecars()
    print("✅ 登记制：新家族 ⇒ copy/fork/delete 三入口零改动自动覆盖")


class _DupAndLockSidecar:
    """测试用脏家族：重复平台条目 + 试图携带 `.locks` / `supervisor`。"""

    kind = "dup_lock_probe"

    def entries(self, sessions_dir, session_id):
        root = Path(sessions_dir)
        return [
            (f"{session_id}/session.meta.json",
             root / session_id / "session.meta.json"),
            (f"{session_id}/.state/todo.json",
             session_state_dir(root, session_id) / "todo.json"),
            (".locks/locked/writer.lock", root / ".locks" / "locked" / "writer.lock"),
            ("supervisor/heartbeat.json", root / "supervisor" / "heartbeat.json"),
        ]

    def fork_rel(self, rel, old_sid, new_sid):
        return rel


def test_sidecar_dedup_and_excludes_locks_supervisor():
    d = _tmp("dedup")
    register_sidecar(_DupAndLockSidecar())
    try:
        store = make_session_store(d)
        write_event_session(store, "s1", "sys",
                            [{"role": "user", "content": "m"}])
        session_tool_state(d, "s1", tool="todo").write("todo", {"n": 1})
        _write(Path(d) / ".locks" / "locked" / "writer.lock", b"lock")
        _write(Path(d) / "supervisor" / "heartbeat.json", b"{}")
        entries = store.session_entries("s1")
        rels = [e.rel for e in entries]
        assert rels.count("s1/session.meta.json") == 1, rels
        assert rels.count("s1/.state/todo.json") == 1, rels
        assert not any(r.startswith(".locks/") for r in rels), rels
        assert not any(r.startswith("supervisor/") for r in rels), rels
        meta_entry = next(e for e in entries if e.rel == "s1/session.meta.json")
        assert meta_entry.path == Path(d) / "s1" / "session.meta.json"
    finally:
        clear_sidecars()
        install_default_sidecars()
    print("✅ sidecar_entries 与 SqliteSessionStore 去重；不携带 .locks/supervisor")


def test_complete_tree_copy_move_delete_and_locks():
    """attachments/uploads/.state 完整覆盖；copy/move/delete 不触碰 .locks/supervisor。"""
    work_a = Path(_tmp("treeA"))
    sessions_a = work_a / ".deeparche" / "sessions"
    store_a = make_session_store(sessions_a)
    write_event_session(store_a, "s1", "sys",
                        [{"role": "user", "content": "m"}])
    session_tool_state(sessions_a, "s1", tool="todo").write("todo", {"n": 1})
    uploads = sessions_a / "s1" / "attachments" / "uploads" / "att-1"
    _write(uploads / "notes.txt", b"hello")
    lease = SessionLease.acquire(sessions_a, "other-session")
    try:
        supervisor = work_a / ".deeparche" / "supervisor" / "heartbeat.json"
        _write(supervisor, b'{"pid": 1}')
        locks = sessions_a / ".locks"
        lock_before = _snapshot_files(locks)
        entries = {e.rel for e in store_a.session_entries("s1")}
        assert {
            "s1/session.meta.json",
            "s1/session.db",
            "s1/attachments/uploads/att-1/notes.txt",
            "s1/.state/todo.json",
        } <= entries, entries
        assert not any(r.startswith((".locks/", "supervisor/"))
                       for r in entries), entries

        work_b = Path(_tmp("treeB"))
        sessions_b = work_b / ".deeparche" / "sessions"
        store_b = make_session_store(sessions_b)
        copied = store_a.copy_to("s1", store_b)
        assert copied["ok"], copied
        assert (sessions_b / "s1" / ".state" / "todo.json").is_file()
        assert (sessions_b / "s1" / "attachments" / "uploads" / "att-1"
                / "notes.txt").read_bytes() == b"hello"
        assert not (sessions_b / ".locks").exists(), "copy 不得复制 .locks"
        assert not (work_b / ".deeparche" / "supervisor").exists()
        source_win = store_a.load_window("s1")
        assert source_win is not None, "copy 保留源"
        source_win["event_archive"].close()

        work_c = Path(_tmp("treeC"))
        sessions_c = work_c / ".deeparche" / "sessions"
        store_c = make_session_store(sessions_c)
        moved = store_a.copy_to("s1", store_c, move=True)
        assert moved["ok"] and moved["moved"], moved
        assert not (sessions_a / "s1").exists(), "move 后源会话目录无孤儿"
        assert (sessions_c / "s1" / ".state" / "todo.json").is_file()
        assert (sessions_c / "s1" / "attachments" / "uploads" / "att-1"
                / "notes.txt").read_bytes() == b"hello"
        lock_after = _snapshot_files(locks)
        assert lock_after == lock_before, (lock_before, lock_after)
        assert supervisor.read_bytes() == b'{"pid": 1}'

        target_lease = SessionLease.acquire(sessions_b, "s1")
        try:
            target_locks = sessions_b / ".locks"
            target_before = _snapshot_files(target_locks)
            assert store_b.delete("s1") is True
            assert not (sessions_b / "s1").exists()
            assert store_b.session_entries("s1") == []
            target_after = _snapshot_files(target_locks)
            assert target_after == target_before, "delete 不得触碰 .locks"
        finally:
            target_lease.release()
    finally:
        lease.release()
    print("✅ 物理操作完整覆盖 attachments/uploads/.state；不触碰 .locks/supervisor")


def test_new_runtime_ignores_old_sibling_state():
    """新运行时不得自动读取旧 `<sessions>/<sid>.state`（Phase 3 迁移）。"""
    sessions = Path(_tmp("legacy_state"))
    store = make_session_store(sessions)
    write_event_session(store, "s1", "sys",
                        [{"role": "user", "content": "m"}])
    old_state = sessions / "s1.state"
    _write(old_state / "todo.json", b'{"data":{"old":1}}')
    assert session_state_dir(sessions, "s1") == sessions / "s1" / ".state"
    st = session_tool_state(sessions, "s1", tool="todo")
    assert st.read("todo") is None, "不应读取旧 sibling .state"
    st.write("todo", {"new": 2})
    assert (sessions / "s1" / ".state" / "todo.json").is_file()
    assert (old_state / "todo.json").read_bytes() == b'{"data":{"old":1}}'
    rels = {e.rel for e in store.session_entries("s1")}
    assert "s1/.state/todo.json" in rels, rels
    assert not any(r.startswith("s1.state/") for r in rels), rels
    assert fork_sidecars(sessions, "s1", "s2") == 1
    assert (sessions / "s2" / ".state" / "todo.json").is_file()
    assert not (sessions / "s2.state").exists()
    assert [m.session_id for m in store.list_sessions()] == ["s1"]
    print("✅ 新运行时忽略旧 sibling .state（不读/不复制；列表仍可用）")


# ---- 9) 构造单源的意义（依赖倒置）----

def test_factory_wires_carrying():
    """`make_session_store` 装扫描器；裸 `FileSessionStore` 不装（= 历史行为）。"""
    d = _tmp("bare")
    store = make_session_store(d)
    assert store._extra_entries is not None, "工厂应装上旁路产物扫描器"
    bare = FileSessionStore(Path(d))
    assert bare._extra_entries is None, "裸构造 = 零约定（不猜任何产品目录）"
    assert bare.session_files("s1") == [], "裸构造看不到声明产物（行为不变）"
    print("✅ 构造单源：工厂装扫描器；裸构造零约定（行为不变）")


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
        print(f"\n会话旁路产物测试: {len(fns) - failed}/{len(fns)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n会话旁路产物测试全部通过 ✅（{len(fns)} 项）")
