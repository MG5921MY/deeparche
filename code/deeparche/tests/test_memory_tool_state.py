#!/usr/bin/env python3
"""memory 工具（三 scope）落盘接线测试——session/project/global roots + 生命周期。

覆盖（PLAN-000526 / OUT-000891）：
- 产品接线（`register_product_tools(session_id_getter=...)`）⇒ 会话级
  `ToolStateStore(tool="memory")` key=`memory`，文件
  `<sessions>/<sid>/.state/memory.json`（builtin 不拼路径）；
- project record `<workdir>/.deeparche/memory/memory.json` + docs
  `<workdir>/.deeparche/memory/documents/`；global record
  `<user_root>/.deeparche/global/memory/memory.json` + docs；HOME=workdir 不重叠；
- 信封 `schema="memory/v1"`；跨工具实例可读（落盘持久）；
- fork / copy / delete 由会话旁路产物（`.state/`）携带；
- FileLock + 进程内锁 + 原子 RMW（并发/跨进程无丢更新；锁超时可见）；
- 损坏状态/锁超时 fail-visible；旧 recall 配置键忽略无告警；
- memory note 静态（两工具/三平面/不自动注入）；watcher 只监视 project documents/。

运行：python tests/test_memory_tool_state.py
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config,
    scratch_path,
    setup_stdout,
)

from deeparche.builtin.memory_tool import (  # noqa: E402
    StateStoreRecordBackend,
    register_memory_tool,
)
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.core.file_lock import FileLock  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.orch import paths  # noqa: E402
from deeparche.product.orch.instructions import (  # noqa: E402
    WorkspaceContextState,
    render_memory_note,
)
from deeparche.product.orch.session_store import (  # noqa: E402
    fork_session_state,
    make_session_store,
)
from deeparche.product.tools._state import (  # noqa: E402
    session_state_dir,
    session_state_getter,
)
from deeparche.product.tools.registry import register_product_tools  # noqa: E402
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402


def _tool_for(sessions, sid_of):
    reg = ToolRegistry()
    getter = session_state_getter(sessions, sid_of, tool="memory")
    register_memory_tool(reg, record_backends={
        "session": StateStoreRecordBackend(getter)})
    return reg.get("memory").fn


def _product_tool(work_dir, *, sid_of=lambda: None):
    reg = ToolRegistry()
    register_product_tools(
        reg, work_dir, tools_config={"product_packs": False},
        permission_rules=[], session_id_getter=sid_of)
    return reg


def test_state_file_path_and_envelope():
    """落盘 = `<sid>/.state/memory.json`（信封 memory/v1）；跨实例可读。"""
    sessions = scratch_path("mem_state_")
    sid = "s_mem1"
    fn = _tool_for(sessions, lambda: sid)
    out = fn(action="save", scope="session", title="标题", body="needle body")
    assert "已保存记忆" in out, out
    state_dir = session_state_dir(sessions, sid)
    path = state_dir / "memory.json"
    assert path.is_file(), list(state_dir.iterdir())
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema"] == "memory/v1", raw
    assert isinstance(raw["updated_at"], float), raw
    entry = next(iter(raw["data"]["entries"].values()))
    assert entry["body"] == "needle body" and entry["revision"] == 1, entry
    assert raw["data"]["seq"] == 1, raw["data"]
    # 新工具实例（同会话 getter）读回同一份状态
    fn2 = _tool_for(sessions, lambda: sid)
    text = fn2(action="read", scope="session", id=entry["id"])
    assert "needle body" in text and "revision: 1" in text, text
    print("✅ memory 落盘 .state/memory.json（memory/v1 信封 + 跨实例可读）")


def test_product_wiring_uses_session_state():
    """产品注册器 `session_id_getter` ⇒ memory 走会话状态（非内存）。"""
    work = scratch_path("mem_product_")
    sid = "s_wire1"
    reg = _product_tool(work, sid_of=lambda: sid)
    assert reg.has("memory") and reg.has("memory_docs"), reg.names
    fn = reg.get("memory").fn
    assert "已保存记忆" in fn(action="save", scope="session", body="wired needle")
    path = (paths.sessions_dir(work) / sid / ".state" / "memory.json")
    assert path.is_file(), path
    print("✅ product 接线 memory ⇒ 会话 .state/memory.json（非内存）")


def test_fork_carries_memory():
    """`fork_session_state` 复制 `.state/memory.json`（原会话保留）。"""
    sessions = scratch_path("mem_fork_")
    make_session_store(sessions)
    fn = _tool_for(sessions, lambda: "s_old")
    out = fn(action="save", scope="session", body="fork needle")
    assert "已保存记忆" in out
    copied = fork_session_state(sessions, "s_old", "s_new")
    assert copied >= 1, copied
    fn_new = _tool_for(sessions, lambda: "s_new")
    assert "fork needle" in fn_new(action="search", query="needle")
    fn_old = _tool_for(sessions, lambda: "s_old")
    assert "fork needle" in fn_old(action="search", query="needle")
    print("✅ fork 携带 memory.json（复制非移动）")


def test_copy_and_delete_carry_memory():
    """跨工作区 copy 带上 memory.json；delete 清 `.state/` 不留空壳。"""
    src_dir = scratch_path("mem_copy_src_")
    dst_dir = scratch_path("mem_copy_dst_")
    src = make_session_store(src_dir)
    write_event_session(src, "s1", "SYS", [{"role": "user", "content": "m"}])
    fn = _tool_for(src_dir, lambda: "s1")
    assert "已保存记忆" in fn(action="save", scope="session", body="copy needle")
    dst = make_session_store(dst_dir)
    result = src.copy_to("s1", dst)
    assert result["ok"], result
    rels = [rel for rel, _digest in result["copied"]]
    assert "s1/.state/memory.json" in rels, rels
    fn_dst = _tool_for(dst_dir, lambda: "s1")
    assert "copy needle" in fn_dst(action="search", query="needle")
    assert dst.delete("s1") is True
    assert not session_state_dir(dst_dir, "s1").exists(), "删除后不留 .state 空壳"
    print("✅ copy 携带 memory.json + delete 清 .state（不留空壳）")


def test_project_global_roots_and_docs_wiring():
    """project/global roots 单源：record memory.json + documents/；HOME=workdir 不重叠。"""
    with scoped_user_config(prefix="mem_roots_home_") as home_str:
        home = Path(home_str)
        # HOME 作为 workdir：project 与 global 仍不重叠（各自独立分支）
        reg = _product_tool(home, sid_of=lambda: "s_home")
        fn = reg.get("memory").fn
        mdocs = reg.get("memory_docs").fn
        assert "已保存记忆" in fn(action="save", scope="project",
                                body="project needle")
        assert "已保存记忆" in fn(action="save", scope="global",
                                body="global needle")
        assert "已保存记忆" in fn(action="save", scope="session",
                                body="session needle")
        p_record = paths.memory_record_path(home)
        g_record = paths.global_memory_record_path()
        s_record = paths.sessions_dir(home) / "s_home" / ".state" / "memory.json"
        assert p_record == home / ".deeparche" / "memory" / "memory.json"
        assert g_record == home / ".deeparche" / "global" / "memory" / "memory.json"
        assert p_record.is_file() and g_record.is_file() and s_record.is_file()
        for path in (p_record, g_record, s_record):
            raw = json.loads(path.read_text(encoding="utf-8"))
            assert raw["schema"] == "memory/v1", raw
        p_root = paths.memory_dir(home)
        g_root = paths.global_memory_dir()
        assert p_root != g_root
        assert g_root.resolve() != p_root.resolve()
        assert g_root.resolve() not in p_root.resolve().parents
        assert p_root.resolve() not in g_root.resolve().parents
        assert paths.memory_lock_path(home).is_file()
        assert paths.global_memory_lock_path().is_file()
        # docs roots + memory_docs 搜读
        p_docs = paths.memory_docs_dir(home)
        g_docs = paths.global_memory_docs_dir()
        assert p_docs == home / ".deeparche" / "memory" / "documents"
        assert g_docs == home / ".deeparche" / "global" / "memory" / "documents"
        p_docs.mkdir(parents=True, exist_ok=True)
        g_docs.mkdir(parents=True, exist_ok=True)
        (p_docs / "p.md").write_text("docs needle project", encoding="utf-8")
        (g_docs / "g.md").write_text("docs needle global", encoding="utf-8")
        out = mdocs(action="search", query="docs needle")
        assert "scope=project" in out and "p.md" in out, out
        assert "scope=global" in out and "g.md" in out, out
        assert "docs needle project" in mdocs(
            action="read", scope="project", path="p.md")
        print("✅ project/global roots + documents/ 注入（HOME=workdir 不重叠）")


def _spawn_project_save_worker(work_dir: str, tag: str,
                              count: int) -> subprocess.Popen:
    script = (
        "import sys\n"
        "from deeparche.core.tools import ToolRegistry\n"
        "from deeparche.product.tools.registry import register_product_tools\n"
        "work, tag, count = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "reg = ToolRegistry()\n"
        "register_product_tools(reg, work, "
        "tools_config={'product_packs': False}, permission_rules=[], "
        "session_id_getter=None)\n"
        "fn = reg.get('memory').fn\n"
        "for i in range(count):\n"
        "    out = fn(action='save', scope='project', "
        "body=f'{tag}-{i} shared-rmw')\n"
        "    assert '已保存记忆' in out, out\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = code_dir + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUTF8"] = "1"
    return subprocess.Popen(
        [sys.executable, "-c", script, str(work_dir), tag, str(count)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", env=env,
        creationflags=NO_WINDOW_FLAGS)


def test_project_concurrent_rmw_threads_and_processes():
    """FileLock + 进程内锁 + 原子 RMW：跨实例线程/跨进程并发 save 无丢更新。"""
    work = scratch_path("mem_rmw_")
    regs = [_product_tool(work), _product_tool(work)]
    ids: list[str] = []
    guard = threading.Lock()

    def worker(idx: int, i: int) -> None:
        fn = regs[idx].get("memory").fn
        out = fn(action="save", scope="project", body=f"t{idx}-{i} thread-rmw")
        with guard:
            ids.append(out)

    threads = [threading.Thread(target=worker, args=(i % 2, i))
               for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ids) == 16 and all("已保存记忆" in x for x in ids), ids
    procs = [_spawn_project_save_worker(work, f"p{i}", 3) for i in range(2)]
    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, f"worker failed: {out}\n{err}"
    raw = json.loads(paths.memory_record_path(work).read_text(encoding="utf-8"))
    entries = raw["data"]["entries"]
    assert len(entries) == 16 + 6, len(entries)
    assert raw["data"]["seq"] == 16 + 6, raw["data"]
    fn = regs[0].get("memory").fn
    out = fn(action="search", scope="project", query="shared-rmw", limit=0)
    for i in range(2):
        for j in range(3):
            assert f"p{i}-{j}" in out, (i, j, out)
    print("✅ project 并发 RMW（16 线程 × 2 实例 + 2 进程）无丢更新")


def test_project_corrupt_and_lock_timeout_fail_visible():
    """project 损坏/锁超时可见报错，不覆盖原文件；释放后恢复。"""
    work = scratch_path("mem_fail_")
    reg = _product_tool(work)
    fn = reg.get("memory").fn
    assert "已保存记忆" in fn(action="save", scope="project", body="ok needle")
    record = paths.memory_record_path(work)
    lock_path = paths.memory_lock_path(work)
    holder = FileLock(lock_path, timeout=1.0).acquire()
    try:
        started = time.monotonic()
        out = fn(action="save", scope="project", body="blocked")
        elapsed = time.monotonic() - started
        assert "错误" in out and ("锁" in out or "写入失败" in out), out
        assert elapsed < 10.0, f"锁等待必须有界: {elapsed:.2f}s"
    finally:
        holder.release()
    assert "已保存记忆" in fn(action="save", scope="project", body="after release")
    # 损坏文件：读取/写入都可见失败，原文件字节不变
    record.write_text("{not-json", encoding="utf-8")
    before = record.read_bytes()
    out = fn(action="save", scope="project", body="must not overwrite")
    assert "错误" in out and ("读取失败" in out or "格式" in out), out
    assert record.read_bytes() == before, "损坏状态不得被覆盖"
    # 旧 recall 配置键按未知键忽略，无告警（不产生旧 limits/行为）
    from deeparche.product.orch.config import load_config
    from deeparche.product.tools.registry import build_tool_limits
    import warnings
    with scoped_user_config(prefix="mem_old_cfg_"):
        cfg_work = scratch_path("mem_old_cfg_work_")
        (Path(cfg_work) / ".deeparche").mkdir(parents=True, exist_ok=True)
        (Path(cfg_work) / ".deeparche" / "deeparche.toml").write_text(
            "[tools.recall]\nmax_hits = 7\nsnippet_chars = 123\n"
            "file_max_bytes = 99\nfooter_reserve = 11\n",
            encoding="utf-8")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cfg = load_config(cfg_work)
            lim = build_tool_limits(cfg.get("tools") or {})
        assert not [w for w in caught
                    if "recall" in str(w.message).lower()], \
            [str(w.message) for w in caught]
        assert not hasattr(lim, "recall_max_hits")
        assert (lim.memory_search_limit, lim.memory_snippet_chars,
                lim.memory_docs_file_max_bytes,
                lim.memory_footer_reserve) == (
            10, 400, 2 * 1024 * 1024, 512)
    print("✅ 损坏/锁超时 fail-visible + 旧 recall 配置键忽略无告警")


def test_memory_note_static_and_watcher_scope():
    """memory note 静态（两工具/三平面/不自动注入）；watcher 只监视 documents/。"""
    fn = _tool_for(scratch_path("mem_note_"), lambda: "s_note")
    marker = "NOTE-MARKER-55621"
    assert "已保存记忆" in fn(action="save", scope="session", body=marker)
    note = render_memory_note(
        Path(".deeparche") / "memory",
        global_memory_dir=Path(".deeparche") / "global" / "memory")
    assert "memory 工具" in note and "memory_docs" in note, note
    assert "search" in note and "save" in note, note
    assert "session" in note and "project" in note and "global" in note, note
    assert "不自动注入" in note, note
    assert "项目全局记忆" not in note, note
    assert "手工" in note and "documents" in note, note
    assert marker not in note, "记忆正文不得进入 note"
    docs_dir = Path(".deeparche") / "memory" / "documents"
    state = WorkspaceContextState(
        work_dir=".", files=[], memory_docs_dir=docs_dir, memory_note=note)
    text = state.text()
    assert marker not in text, "工作区上下文不得自动注入记忆正文"
    assert state.watch_paths() == [docs_dir], state.watch_paths()
    assert paths.memory_docs_dir(Path(".")) == docs_dir
    # watcher 行为：record 变化/旧 project 文档不提醒；documents/*.md 提醒
    import tempfile
    from deeparche.orch.watcher import FileWatcher
    work = Path(tempfile.mkdtemp(prefix="mem_watch_"))
    docs = paths.memory_docs_dir(work)
    docs.mkdir(parents=True)
    record = paths.memory_record_path(work)
    record.write_text("{}", encoding="utf-8")
    watcher = FileWatcher(paths=[docs], context=None)
    old_dir = paths.memory_dir(work) / "project"
    old_dir.mkdir(parents=True)
    (old_dir / "old.md").write_text("old note", encoding="utf-8")
    record.write_text('{"changed": true}', encoding="utf-8")
    assert watcher.before_llm_call(None, [{"role": "user",
                                           "content": "hi"}]) is None
    new_doc = docs / "new.md"
    new_doc.write_text("SECRET-DOC-BODY", encoding="utf-8")
    msgs = [{"role": "user", "content": "hi"}]
    out = watcher.before_llm_call(None, msgs)
    assert out is not None and len(out) == len(msgs) + 1, out
    reminder = out[-1]["content"]
    assert "new.md" in reminder and "SECRET-DOC-BODY" not in reminder, reminder
    print("✅ memory note 静态（两工具/三平面/手工迁移）+ watcher 仅 documents/")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_state_file_path_and_envelope,
        test_product_wiring_uses_session_state,
        test_fork_carries_memory,
        test_copy_and_delete_carry_memory,
        test_project_global_roots_and_docs_wiring,
        test_project_concurrent_rmw_threads_and_processes,
        test_project_corrupt_and_lock_timeout_fail_visible,
        test_memory_note_static_and_watcher_scope,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nmemory 状态测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nmemory 状态测试全部通过 ✅（{len(tests)} 项）")
