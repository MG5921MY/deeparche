#!/usr/bin/env python3
"""memory 工具（会话记忆）落盘接线测试——`.state/memory.json` + 生命周期。

覆盖（PLAN-000483 / OUT-000821）：
- 产品接线（`register_product_tools(session_id_getter=...)`）⇒ 会话级
  `ToolStateStore(tool="memory")` key=`memory`，文件
  `<sessions>/<sid>/.state/memory.json`（builtin 不拼路径）；
- 信封 `schema="memory/v1"`；跨工具实例可读（落盘持久）；
- fork / copy / delete 由会话旁路产物（`.state/`）携带；
- memory note 静态（只说明主动查询，不含记忆正文）；不自动注入。

运行：python tests/test_memory_tool_state.py
"""

import json
import os
import sys
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.builtin.memory_tool import register_memory_tool  # noqa: E402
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
    register_memory_tool(reg, state_getter=getter)
    return reg.get("memory").fn


def test_state_file_path_and_envelope():
    """落盘 = `<sid>/.state/memory.json`（信封 memory/v1）；跨实例可读。"""
    sessions = scratch_path("mem_state_")
    sid = "s_mem1"
    fn = _tool_for(sessions, lambda: sid)
    out = fn(action="save", title="标题", body="needle body")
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
    text = fn2(action="read", id=entry["id"])
    assert "needle body" in text and "revision: 1" in text, text
    print("✅ memory 落盘 .state/memory.json（memory/v1 信封 + 跨实例可读）")


def test_product_wiring_uses_session_state():
    """产品注册器 `session_id_getter` ⇒ memory 走会话状态（非内存）。"""
    work = scratch_path("mem_product_")
    sid = "s_wire1"
    reg = ToolRegistry()
    register_product_tools(
        reg, work, tools_config={"product_packs": False},
        permission_rules=[], session_id_getter=lambda: sid)
    assert reg.has("memory"), reg.names
    fn = reg.get("memory").fn
    assert "已保存记忆" in fn(action="save", body="wired needle")
    path = (paths.sessions_dir(work) / sid / ".state" / "memory.json")
    assert path.is_file(), path
    print("✅ product 接线 memory ⇒ 会话 .state/memory.json（非内存）")


def test_fork_carries_memory():
    """`fork_session_state` 复制 `.state/memory.json`（原会话保留）。"""
    sessions = scratch_path("mem_fork_")
    make_session_store(sessions)
    fn = _tool_for(sessions, lambda: "s_old")
    out = fn(action="save", body="fork needle")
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
    assert "已保存记忆" in fn(action="save", body="copy needle")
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


def test_memory_note_static_without_body():
    """memory note 静态：只说明主动查询；保存内容不进入 note/上下文。"""
    fn = _tool_for(scratch_path("mem_note_"), lambda: "s_note")
    marker = "NOTE-MARKER-55621"
    assert "已保存记忆" in fn(action="save", body=marker)
    note = render_memory_note(Path(".deeparche") / "memory")
    assert "memory 工具" in note, note
    assert "search" in note and "save" in note, note
    assert marker not in note, "记忆正文不得进入 note"
    assert "不自动注入" in note, note
    state = WorkspaceContextState(
        work_dir=".", files=[], memory_dir=Path(".deeparche") / "memory",
        memory_note=note)
    text = state.text()
    assert marker not in text, "工作区上下文不得自动注入记忆正文"
    print("✅ memory note 静态（主动查询说明；正文不自动注入）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_state_file_path_and_envelope,
        test_product_wiring_uses_session_state,
        test_fork_carries_memory,
        test_copy_and_delete_carry_memory,
        test_memory_note_static_without_body,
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
