#!/usr/bin/env python3
"""扩展契约文档守卫（2026-10-11）。

性质：`code/deeparche/docs/extending.md` 是**扩展面的唯一权威文本**（工具包 / hooks /
智能体预设 / 权限 / 命令 / Skills / MCP / 子代理 …）。它必须与**代码的真实行为**一致——
否则会像本轮审计发现的 `workspace_scaffold` 一样烂在测试盲区里（模板陈旧半年无人发现）。

判据（双向锁）：
- **机制存在**：文档陈述的机制在代码里**真的存在**（`sys.path` 注入窗口、entry 按文件加载、
  静态装配期注册红线、tool 的 `entry` 必填策略）——防止文档编造；
- **文档不漏**：代码级约定（不加 `__init__.py` / 包内裸名导入 / 命名禁忌 / 写盘 ≠ 立即生效）
  在文档里有明确条目——被删即红；
- **键清单齐全**：文档的 `tool.toml` 键段列全 loader 认识的四个键（name/description/entry/enabled）。

运行：python tests/test_extend_contract_doc.py
"""

import os
import re
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

_DOC = os.path.join(code_dir, "deeparche", "docs", "extending.md")
_LOADER = os.path.join(code_dir, "deeparche", "product", "orch", "tools_loader.py")
_MANIFEST = os.path.join(code_dir, "deeparche", "product", "manifest", "loader.py")

#: loader 认识的 tool.toml 键（`product/manifest/loader.py` 的键表）
_TOOL_KEYS = ("name", "description", "entry", "enabled")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_mechanisms_exist_in_code():
    """文档陈述的机制必须在代码里真实存在（否则文档在编造）。"""
    loader = _read(_LOADER)
    assert "sys.path.insert(0, pkg_dir)" in loader, \
        "文档称「加载窗口把包目录插入 sys.path」⇒ tools_loader 里必须真有该机制"
    assert "spec_from_file_location" in loader, \
        "文档称「entry 按文件路径加载（非包导入）」⇒ 代码必须如此"
    assert "运行期动态注册禁止" in loader, \
        "缓存红线（静态装配期注册）必须在代码里可查"
    manifest = _read(_MANIFEST)
    assert '_ENTRY_REQUIRED = {"tool": True' in manifest, \
        "文档称「kind=tool 的 entry 必填」⇒ manifest loader 必须有该策略"
    print("✅ 机制存在（sys.path 窗口 / 文件加载 / 静态注册红线 / entry 必填策略）")


def test_doc_declares_code_level_conventions():
    """代码级约定必须写在权威文档里（被删即红——本轮审计的教训）。"""
    doc = _read(_DOC)
    required = {
        "register 契约": "register(registry, *, work_dir, tools_config=None)",
        "不加 __init__.py": "__init__.py",
        "包内裸名导入（sys.path 窗口）": "sys.path",
        "命名禁忌": "cmd.py",
        "静态装配期注册红线": "运行期动态注册禁止",
        "生效时机（写盘 ≠ 立即生效）": "写盘 ≠ 立即生效",
    }
    missing = [name for name, needle in required.items() if needle not in doc]
    assert not missing, f"extending.md 缺代码级约定条目: {missing}"
    print(f"✅ 文档含全部代码级约定（{len(required)} 项）")


def test_doc_tool_keys_complete():
    """文档的 tool.toml 键段必须列全 loader 认识的四个键。"""
    doc = _read(_DOC)
    m = re.search(r"\*\*`tool\.toml` 键\*\*：(.+?)(?=\n2\. )", doc, re.S)
    assert m, "extending.md 必须有一段专门的 `tool.toml` 键清单（§1 第 1 条）"
    seg = m.group(1)
    missing = [k for k in _TOOL_KEYS if f"`{k}`" not in seg]
    assert not missing, f"键清单缺: {missing}\n片段: {seg[:200]}"
    print(f"✅ 文档键清单齐全（{', '.join(_TOOL_KEYS)}）")


def test_manifest_key_table_is_single_source():
    """manifest loader 的键表（单源）必须列出四个键——文档与它对齐。"""
    manifest = _read(_MANIFEST)
    missing = [k for k in _TOOL_KEYS if f"`{k}`" not in manifest]
    assert not missing, f"manifest loader 键表缺: {missing}"
    print("✅ manifest 键表单源（四键齐）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_mechanisms_exist_in_code,
        test_doc_declares_code_level_conventions,
        test_doc_tool_keys_complete,
        test_manifest_key_table_is_single_source,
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
    print()
    if failed:
        print(f"扩展契约文档守卫失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"扩展契约文档守卫全部通过 ✅（{len(tests)} 项）")
