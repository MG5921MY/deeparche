#!/usr/bin/env python3
"""文件工具原子写测试（F13 2026-09-16——file_write/file_edit 半截文件防护）。

覆盖：
- 写入/编辑往返（内容正确 + 无临时文件残留）；
- 替换失败（os.replace 抛错）→ 原文件保持完整 + 临时文件清理。

运行：python tests/test_file_atomic.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402


def _register(tmp: str):
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.file_tools import register_file_tools
    reg = ToolRegistry()
    register_file_tools(reg, work_dir=tmp)
    return reg


def _leftovers(folder: Path) -> list:
    return [p.name for p in folder.iterdir() if ".tmp-" in p.name]


def test_write_edit_roundtrip_no_leftovers():
    """写入 + 编辑往返；目录无 .tmp- 残留。"""
    tmp = tempfile.mkdtemp(prefix="f13_")
    reg = _register(tmp)
    out = reg.execute("file_write", {"path": "a.txt", "content": "line1\nline2\n"})
    assert "Wrote" in out, out
    out2 = reg.execute("file_edit", {"path": "a.txt",
                                     "old_string": "line2", "new_string": "L2"})
    assert "Replaced" in out2, out2
    text = (Path(tmp) / "a.txt").read_text(encoding="utf-8")
    assert text.replace("\r\n", "\n") == "line1\nL2\n", repr(text)
    assert not _leftovers(Path(tmp)), f"不应有临时文件: {_leftovers(Path(tmp))}"
    print("✅ 写入/编辑往返（内容正确 + 无残留）")


def test_replace_failure_keeps_original():
    """os.replace 失败 → 原文件完整 + 临时文件被清理（原子性防线）。"""
    import deeparche.builtin.file_tools as ft

    tmp = tempfile.mkdtemp(prefix="f13b_")
    reg = _register(tmp)
    target = Path(tmp) / "b.txt"
    target.write_text("原始内容\n", encoding="utf-8")

    orig_replace = os.replace

    def _boom(src, dst):
        raise OSError("模拟替换失败")

    ft.os.replace = _boom
    try:
        try:
            reg.execute("file_edit", {"path": "b.txt",
                                      "old_string": "原始内容", "new_string": "新内容"})
            assert False, "替换失败应上抛"
        except Exception as exc:
            assert "替换失败" in str(exc) or "Error editing" in str(exc), str(exc)
    finally:
        ft.os.replace = orig_replace
    assert target.read_text(encoding="utf-8") == "原始内容\n", "原文件必须保持完整"
    assert not _leftovers(Path(tmp)), f"临时文件应清理: {_leftovers(Path(tmp))}"
    print("✅ 替换失败 → 原文件完整 + 临时清理")


if __name__ == "__main__":
    tests = [test_write_edit_roundtrip_no_leftovers,
             test_replace_failure_keeps_original]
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
        print(f"\n文件工具原子写: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n文件工具原子写全部通过 ✅（{len(tests)} 项）")
