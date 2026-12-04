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


# ---- 1) 扁平产物：rel == 文件名（历史语义逐字一致）----

def test_flat_rel_is_filename():
    d = _tmp("flat")
    store = make_session_store(d)
    write_event_session(store, "s1", "sys", [{"role": "user", "content": "m"}])
    entries = store.session_entries("s1")
    assert entries, "会话本体应有条目（events + session.json）"
    assert {e.rel for e in entries} == {"s1/events.jsonl", "s1/session.json"}, entries
    assert {e.rel for e in entries} == {
        e.relative_to(store.sessions_dir).as_posix()
        for e in store.session_files("s1")}, "session_files 应仍是同一集合"
    assert store.session_entries("no-such") == []
    print("✅ 扁平产物 rel == 文件名（session_files 语义不变）")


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
    assert "s1.state/todo.json" in rels, rels
    assert "s1.state/brand_new_tool.json" in rels, rels
    # 原子写的临时文件（点开头）不是产物
    _write(session_state_dir(d, "s1") / ".todo.json.abcd.tmp")
    assert not any(e.rel.endswith(".tmp") for e in store.session_entries("s1"))
    # **嵌套**条目（F6 2026-10-13）：此前只 `iterdir()` 一层 ⇒ 嵌套产物在
    # fork / 跨工作区复制 / 删除时被**静默漏掉**（"按目录枚举"只对扁平条目成立）
    _write(session_state_dir(d, "s1") / "sub" / "deep.json", b'{"x": 1}')
    _write(session_state_dir(d, "s1") / ".hidden" / "h.json", b'{"y": 2}')
    rels2 = [e.rel for e in store.session_entries("s1")]
    assert "s1.state/sub/deep.json" in rels2, rels2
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
    assert "s1.state/goal.json" in rels, rels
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
    # 目标已有同名旁路产物 ⇒ 拒绝（不覆盖、零写入）
    _write(Path(b) / "s1.state" / "todo.json", b"{}")
    result = src.copy_to("s1", dst)
    assert result["ok"] is False and result["reason"] == "exists", result
    assert not (Path(b) / "s1.json").exists(), "拒绝时不得写入任何文件"
    assert session_tool_state(a, "s1", tool="todo").read("todo") == {"seq": 1}
    # 清目标 ⇒ 显式移动（源旁路产物一并移除）
    shutil.rmtree(Path(b) / "s1.state")
    for p in sorted(Path(b).glob("s1*")):
        p.unlink()
    moved = src.copy_to("s1", dst, move=True)
    assert moved["ok"] and moved["moved"], moved
    assert not (Path(a) / "s1.state").exists(), "--move 后源旁路产物应移除"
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
