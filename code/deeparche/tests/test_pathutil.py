"""跨盘安全路径工具测试（2026-10-12）。

缺陷背景（实测）：`os.path.relpath` 在 Windows 上**跨盘抛 `ValueError`**
（`path is on mount 'C:', start on mount 'E:'`）⇒ `file_edit` 写 `C:\\…` 而工作区在
`E:\\…` 时**被拒**（不是策略拒绝，是异常）。全仓 9 处 `relpath` 同类风险。

本测试锁定 `core/pathutil.py` 的"**不抛**"契约 + `_check_readonly` 的回归。

运行：`python tests/test_pathutil.py`
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.builtin.file_tools import is_within, safe_relpath  # noqa: E402


def test_safe_relpath_same_drive():
    """同盘 ⇒ 正常相对路径（语义与 `os.path.relpath` 一致）。"""
    if os.name == "nt":
        root, target = r"E:\a", r"E:\a\b\c"
    else:
        root, target = "/a", "/a/b/c"
    got = safe_relpath(target, root)
    assert got == os.path.join("b", "c"), got
    assert got == os.path.relpath(target, root), "同盘应与 os.path.relpath 逐字一致"
    print(f"✅ safe_relpath 同盘正常（{got}）")


def test_safe_relpath_cross_drive_never_raises():
    """**跨盘 ⇒ 不抛**，回退绝对路径（Windows 才有跨盘语义）。"""
    if os.name != "nt":
        print("ℹ️ 非 Windows——跨盘语义不适用，跳过")
        return
    got = safe_relpath(r"C:\Users\x\a.txt", r"E:\work")
    assert os.path.isabs(got), got
    assert got.lower().startswith("c:"), got
    print(f"✅ safe_relpath 跨盘不抛（回退绝对路径：{got}）")


def test_is_within():
    """包含性判定：在内 True / 在外 False / **跨盘 False 且不抛**。"""
    if os.name == "nt":
        root, inside, outside = r"E:\work", r"E:\work\sub\a.txt", r"E:\other\a.txt"
        cross = r"C:\Users\x\a.txt"
    else:
        root, inside, outside = "/work", "/work/sub/a.txt", "/other/a.txt"
        cross = None
    assert is_within(inside, root) is True
    assert is_within(outside, root) is False
    assert is_within(root, root) is True
    if cross:
        assert is_within(cross, root) is False, "跨盘应判 False（且不抛）"
    print("✅ is_within（内/外/根自身/跨盘 False）")


def test_check_readonly_cross_drive_regression():
    """**回归**：`_check_readonly` 跨盘不再抛（此前 `file_edit` 被拒的根因）。

    同时确认同盘只读保护**仍然生效**（修复不得削弱原有防护）。
    """
    from deeparche.builtin.file_tools import _check_readonly

    if os.name == "nt":
        # 跨盘：不得抛（此前抛 ValueError ⇒ 工具被拒）
        _check_readonly(r"E:\work", r"C:\Users\x\a.txt", "C:/Users/x/a.txt",
                        (".git", ".env"))
        print("✅ _check_readonly 跨盘不抛（file_edit 跨盘可写）")
    # 同盘只读命中 ⇒ 必须仍拒绝（原有防护不削弱）
    sep = os.sep
    ro_root = "E:" + sep + "work" if os.name == "nt" else "/work"
    ro_file = ro_root + sep + ".env"
    try:
        _check_readonly(ro_root, ro_file, ".env", (".env",))
        raise AssertionError("同盘只读路径应被拒绝（防护被削弱）")
    except PermissionError:
        print("✅ _check_readonly 同盘只读仍拒绝（防护未削弱）")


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
        print(f"路径工具测试: {len(fns) - failed}/{len(fns)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"路径工具测试全部通过 ✅（{len(fns)} 项）")
