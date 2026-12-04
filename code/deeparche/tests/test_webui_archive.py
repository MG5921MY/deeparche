#!/usr/bin/env python3
"""WebUI 展示偏好归档守卫（OUT-000137）。

锁定：
  A1 `/font` 不再是业务命令，命令参数源不再声明字体候选；
  A2 `product/orch/webui_prefs.py` 已移入 `code/archived/webui/`；
  A3 archived server 只在归档包内导入 `webui_prefs`；
  A4 examples/CONTRACT/__init__ 不再把 `/font` 或 `[webui]` 当 active 面；
  A5 active `product/` 不再 import/引用 `webui_prefs`。

公开树（无私有 `.tasks` 且不导出 `code/archived/`）显式走 public 分支：
A2/A3 的**归档存在性/归档源码**检查打印 SKIP；A1/A4/A5 仍完整检查。
私有树继续执行全部断言（不弱化）。
"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

CODE = Path(code_dir)
PKG = CODE / "deeparche"
REPO = CODE.parent
ARCHIVE = REPO / "code" / "archived" / "webui"
#: 公开树判据：私有 `.tasks` 不随公开面导出；归档面也明确不导出。
PUBLIC_MODE = not (Path(os.environ.get("DACH_REPO_ROOT") or REPO) / ".tasks").is_dir()


def test_font_command_and_args_removed():
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.orch.command_args import SOURCES, STATIC_ARGS

    reg = ToolRegistry()
    register_commands(reg)
    names = [spec.name for spec in reg.list_commands()]
    assert "/font" not in names, names
    assert reg.find_command("/font") is None
    assert "font_args" not in SOURCES and "font_sizes" not in SOURCES
    assert "font_args" not in STATIC_ARGS and "font_sizes" not in STATIC_ARGS
    print("✅ A1 /font 命令与参数候选已移除")


def test_prefs_files_moved_to_archive():
    assert not (PKG / "product" / "orch" / "webui_prefs.py").exists()
    if PUBLIC_MODE:
        print("⏭️ SKIP: 公开树不导出 code/archived（A2 归档存在性检查）")
        return
    assert (ARCHIVE / "webui_prefs.py").is_file()
    assert (ARCHIVE / "tests" / "test_font_prefs.py").is_file()
    print("✅ A2 webui_prefs 与测试已移入 archived WebUI")


def test_archived_server_uses_archived_import():
    if PUBLIC_MODE:
        print("⏭️ SKIP: 公开树不导出 code/archived（A3 归档源码检查）")
        return
    server = (ARCHIVE / "server.py").read_text(encoding="utf-8")
    assert "from . import webui_prefs as prefs" in server
    assert "from deeparche.product.orch import webui_prefs" not in server
    print("✅ A3 archived server 只使用归档内部 webui_prefs")


def test_examples_contract_init_clean():
    example = (PKG / "examples" / "config" / "deeparche.example.toml").read_text(
        encoding="utf-8")
    assert "[webui]" not in example
    assert "/font" not in example
    contract = (PKG / "CONTRACT.md").read_text(encoding="utf-8")
    assert "/font" not in contract
    init = (PKG / "__init__.py").read_text(encoding="utf-8")
    assert "/font" not in init
    assert "[webui]" not in init
    print("✅ A4 examples/CONTRACT/__init__ 无 active /font 与 [webui]")


def test_active_product_has_no_prefs_reference():
    offenders = []
    for py in sorted((PKG / "product").rglob("*.py")):
        if "webui_prefs" in py.read_text(encoding="utf-8"):
            offenders.append(str(py.relative_to(REPO)))
    assert not offenders, f"active product 仍有 webui_prefs 引用: {offenders}"
    print("✅ A5 active product 无 webui_prefs 引用")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_font_command_and_args_removed,
        test_prefs_files_moved_to_archive,
        test_archived_server_uses_archived_import,
        test_examples_contract_init_clean,
        test_active_product_has_no_prefs_reference,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nWebUI 归档守卫: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nWebUI 归档守卫全部通过 ✅（{len(tests)} 项）")
