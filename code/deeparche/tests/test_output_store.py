# -*- coding: utf-8 -*-
"""统一工具输出落盘（builtin/output_store）单元测试（2026-09-13）。

覆盖：预算语义（0=不限/未超预算原样）、落盘内容与命名、引用文案与预算约束、
未配置/写失败的可见截断回退、工具名净化、并发命名唯一、原子写无残留。
"""
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

# 跨平台路径（Windows/WSL 通用——基于 __file__ 相对定位）
sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.builtin.output_store import store_output, store_preview


def test_budget_semantics():
    """预算语义：0=不限原样；未超预算原样；超预算才落盘。"""
    text = "x" * 5000
    assert store_preview(text, "t", None, 0) == text            # 0 = 不限
    assert store_preview(text, "t", "/nonexistent", 20000) == text  # 未超
    print("✅ 预算语义（0=不限/未超原样）")


def test_store_and_preview():
    """超预算：全量落盘 + 预览 + 路径引用；总长 ≤ 预算。"""
    work = tempfile.mkdtemp(prefix="ostore_")
    try:
        dump = os.path.join(work, ".deeparche", "tmp")
        text = "A" * 30000
        r = store_preview(text, "grep", dump, 20000, work)
        assert "完整内容已保存" in r and "read/grep" in r
        assert "file_read" not in r and "file_grep" not in r, r
        assert len(r) <= 20000, f"预览+引用应 ≤ 预算: {len(r)}"
        files = sorted(Path(dump).glob("grep-*.txt"))
        assert len(files) == 1, files
        assert files[0].name.startswith("grep-") and files[0].suffix == ".txt"
        assert files[0].read_text(encoding="utf-8") == text
        # 无临时文件残留（原子写）
        assert not list(Path(dump).glob("*.tmp-*")), "原子写不应残留临时文件"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 落盘 + 预览 + 引用（≤ 预算/命名/原子写）")


def test_fallback_visible():
    """未配置目录 / 写失败 → 可见截断标记（不静默、不阻断）。"""
    text = "B" * 30000
    r = store_preview(text, "t", None, 20000)
    assert r.endswith("... [truncated]") and len(r) == 20000 + len("\n... [truncated]")
    # 写失败：dump_dir 指向一个已存在的文件（无法建目录）
    work = tempfile.mkdtemp(prefix="ostore_")
    try:
        bad = os.path.join(work, "not-a-dir")
        Path(bad).write_text("x", encoding="utf-8")
        assert store_output(text, "t", bad) is None
        r2 = store_preview(text, "t", bad, 20000)
        assert r2.endswith("... [truncated]"), r2[-60:]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 失败回退（可见截断）")


def test_name_sanitize_and_concurrency():
    """工具名净化 + 并发命名唯一（线程安全）。"""
    work = tempfile.mkdtemp(prefix="ostore_")
    try:
        dump = os.path.join(work, "tmp")
        path = store_output("x", "mcp/browser EVIL", dump)
        assert path is not None
        name = os.path.basename(path)
        assert name.startswith("mcp-browser-evil-"), name
        results: list[str] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            p = store_output(f"content-{i}", "conc", dump)
            with lock:
                results.append(p or "")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert all(results) and len(set(results)) == 20, results
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 工具名净化 + 并发命名唯一")


if __name__ == "__main__":
    setup_stdout()
    test_budget_semantics()
    test_store_and_preview()
    test_fallback_visible()
    test_name_sanitize_and_concurrency()
    print("✅ 统一输出落盘测试全部通过")
