#!/usr/bin/env python3
"""ignore 规则单源回归（2026-10-03——ignore 语义补齐 + 显式绕过）。

覆盖：
1. 基本模式（命中条目**及其下内容**——`node_modules` 亦命中 `src/node_modules/a.js`）；
2. `**` 跨层（`a/**/b.py` 命中 `a/b.py` / `a/x/b.py` / `a/x/y/b.py`）；
3. 前导 `/` 锚定（`/build` 只命中根层，不命中 `src/build/...`）；
4. 目录语义（`dist/` 命中 `dist/out.js`）；
5. 否定（`!keep.log` 恢复——**最后匹配生效**）；
6. 字符类（`[abc].txt`）；
7. `load_ignore_rules` 从工作区文件加载（含否定叠加）；
8. `IgnoreRules.empty()` 全放行（`no_ignore` 的实现基础）；
9. **工具层**：`file_grep` 默认遵守 `.gitignore`；`no_ignore=true` 时能搜到被忽略文件；
10. **点号开头条目**（`.tmp` / `.env` / `.idea/`）生效——回归 `lstrip` 缺陷。

运行：python tests/test_ignore_rules.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401,E402

from deeparche.builtin.file_io import FidelityError  # noqa: E402
from deeparche.builtin.file_tools import register_file_tools  # noqa: E402
from deeparche.builtin.ignore_rules import IgnoreRules, load_ignore_rules  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402


def test_basic_and_directory_semantics():
    """基本模式命中条目及其下内容（目录整体忽略语义）。"""
    rules = IgnoreRules.from_patterns([("node_modules", False)])
    assert rules.is_ignored("node_modules/a.js"), rules
    assert rules.is_ignored("src/node_modules/a.js"), rules
    assert not rules.is_ignored("src/app.js"), rules
    print("✅ 基本/目录语义：命中条目及其下内容")


def test_double_star_crosses_levels():
    """`**` 跨层（前导/中间/尾）。"""
    rules = IgnoreRules.from_patterns([("a/**/b.py", False), ("logs/**", False)])
    for p in ("a/b.py", "a/x/b.py", "a/x/y/b.py"):
        assert rules.is_ignored(p), p
    assert not rules.is_ignored("a/x/c.py"), rules
    assert rules.is_ignored("logs/2026/01.txt"), rules
    print("✅ `**`：前导/中间/尾三形态跨层")


def test_leading_slash_anchors():
    """前导 `/` 锚定到工作区根。"""
    rules = IgnoreRules.from_patterns([("/build", False)])
    assert rules.is_ignored("build/out.js"), rules
    assert not rules.is_ignored("src/build/out.js"), rules
    print("✅ 前导锚定：`/build` 不误伤 `src/build/`")


def test_negation_last_match_wins():
    """否定 `!` 恢复，且**最后匹配生效**。"""
    rules = IgnoreRules.from_patterns([("*.log", False), ("!keep.log", True)])
    assert rules.is_ignored("a.log"), rules
    assert not rules.is_ignored("keep.log"), rules
    print("✅ 否定：最后匹配生效")


def test_char_class_and_dir_suffix():
    """字符类与目录尾斜杠。"""
    rules = IgnoreRules.from_patterns([("dist/", False), ("[abc].txt", False)])
    assert rules.is_ignored("dist/out.js"), rules
    assert rules.is_ignored("x/a.txt"), rules
    assert not rules.is_ignored("x/d.txt"), rules
    print("✅ 字符类 + 目录尾斜杠")


def test_load_from_workdir_and_empty():
    """从工作区加载（含否定叠加）；`empty()` 全放行。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / ".gitignore").write_text("build/\n!build/keep.txt\n*.tmp\n",
                                            encoding="utf-8")
        rules = load_ignore_rules(t)
        assert rules.is_ignored("build/x.js"), rules
        assert not rules.is_ignored("build/keep.txt"), rules
        assert rules.is_ignored("a/b.tmp"), rules
        assert not rules.is_ignored("src/main.py"), rules
    empty = IgnoreRules.empty()
    assert empty.patterns == 0
    for p in ("build/x", "node_modules/y", "a.tmp"):
        assert not empty.is_ignored(p), p
    print("✅ 工作区加载 + empty() 全放行（no_ignore 基础）")


def test_dot_prefixed_entries():
    """点号开头的条目必须生效（回归：`lstrip("./")` 曾把 `.tmp` 剥成 `tmp`）。

    `.gitignore` 里点号开头是**主流写法**（`.env` / `.tmp/` / `.idea/` …）；
    此前 `is_ignored` 用 `lstrip("./")`（按**字符集**剥离）⇒ 前导点被吃掉 ⇒
    这些规则**静默失效**（实测：`code_index` 因此在本仓库扫出 63 万块而非 5.8 千块）。
    """
    rules = IgnoreRules.from_patterns(
        [(".tmp", False), (".env", False), (".idea/", False)])
    for p in (".tmp", ".tmp/scratch/x.py", ".env", ".idea/workspace.xml",
              "a/.tmp/x.py", "./.tmp/x.py"):
        assert rules.is_ignored(p), (p, rules)
    # 反向：无点号的同名条目**不得**被误伤
    for p in ("tmp", "env", "idea/x", "src/main.py"):
        assert not rules.is_ignored(p), (p, rules)
    print("✅ 点号开头条目生效（含 `./` 前缀与反向不误伤）")


def test_ignore_file_encoding_fidelity():
    """ignore 文件本身走 file_io 编码策略：声明可用 / 未声明 fail-visible。"""
    with tempfile.TemporaryDirectory() as t:
        ws = Path(t)
        (ws / ".gitignore").write_bytes("忽略/\n".encode("gbk"))
        (ws / "忽略").mkdir()
        (ws / "忽略" / "secret.py").write_text("needle\n", encoding="utf-8")
        (ws / "open.py").write_text("needle\n", encoding="utf-8")

        # 已声明 GBK ⇒ 规则生效（与搜索目标共用同一编码策略）。
        rules = load_ignore_rules(t, text_encodings=("gbk",))
        assert rules.is_ignored("忽略/secret.py"), rules

        # 未声明/非法 codec ⇒ fail-visible（不得静默变成空规则）。
        for encodings, exc_type in (((), FidelityError),
                                    (("no-such-codec",), ValueError)):
            try:
                load_ignore_rules(t, text_encodings=encodings)
            except exc_type:
                pass
            else:
                raise AssertionError(
                    f"ignore 编码非法应 fail-visible: {encodings!r}")

        # 工具装配同样 fail-visible，且装配前不暴露任何工具。
        reg_bad = ToolRegistry()
        try:
            register_file_tools(reg_bad, t)
        except FidelityError:
            pass
        else:
            raise AssertionError("坏 ignore 文件不应被静默放宽")
        assert not reg_bad.names, reg_bad.names

        # 声明后规则生效：被 ignore 的文件不出现在搜索结果。
        reg = ToolRegistry()
        register_file_tools(reg, t, file_config={"text_encodings": ["gbk"]})
        out = reg.execute("file_grep", {"path": ".", "pattern": "needle"})
        assert "open.py" in out, out
        assert "忽略" not in out, out
        print("✅ ignore 编码：声明后生效；未声明/非法 codec fail-visible（不暴露）")


def test_ignore_file_binary_fail_visible():
    """含 NUL 的 ignore 文件 ⇒ 二进制可见失败（不读替换字符）。"""
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / ".gitignore").write_bytes(b"secret/\x00\n")
        try:
            load_ignore_rules(t)
        except FidelityError as exc:
            assert "二进制" in str(exc), exc
        else:
            raise AssertionError("二进制 ignore 文件应 fail-visible")
        print("✅ ignore 编码：二进制文件 fail-visible")


def test_tool_layer_default_and_no_ignore():
    """工具层：默认遵守 .gitignore；`no_ignore=true` 可搜到被忽略文件。"""
    with tempfile.TemporaryDirectory() as t:
        ws = Path(t)
        (ws / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
        (ws / "ignored_dir").mkdir()
        (ws / "ignored_dir" / "a.py").write_text("needle\n", encoding="utf-8")
        (ws / "open.py").write_text("needle\n", encoding="utf-8")
        reg = ToolRegistry()
        register_file_tools(reg, str(ws))

        default = reg.execute("file_grep", {"path": ".", "pattern": "needle"})
        assert "open.py" in default, default
        assert "ignored_dir" not in default, default      # 默认遵守 ignore

        forced = reg.execute("file_grep", {"path": ".", "pattern": "needle",
                                          "no_ignore": True})
        assert "ignored_dir/a.py" in forced, forced       # 显式绕过 ⇒ 可见
        print("✅ 工具层：默认遵守 ignore + no_ignore 显式绕过")


if __name__ == "__main__":
    tests = [
        test_basic_and_directory_semantics,
        test_double_star_crosses_levels,
        test_leading_slash_anchors,
        test_negation_last_match_wins,
        test_char_class_and_dir_suffix,
        test_load_from_workdir_and_empty,
        test_dot_prefixed_entries,
        test_ignore_file_encoding_fidelity,
        test_ignore_file_binary_fail_visible,
        test_tool_layer_default_and_no_ignore,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"❌ {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{'全部通过' if not failed else f'{failed} 项失败'} —— {len(tests)} 项")
    sys.exit(1 if failed else 0)
