#!/usr/bin/env python3
"""不弹窗守卫：闸门/发行链里的每个子进程调用必须带 `creationflags`。

## 为什么需要

`[事实]` W3-7（2026-10-06 用户实测）：`run_all_tests.py` 把 139 个检查各起一个
Python 子进程、多路并行 ⇒ **一次全量跑出上百个闪烁的控制台窗口**，系统无法交互
（用户被迫终止所有 py 进程）。当次修复只给 `run_all_tests.py` 的 2 处加了
`CREATE_NO_WINDOW`。

`[事实]` **2026-10-19 用户反馈"又出来了"**：修复只覆盖了**闸门自己**的 spawn，
而**套件/检查脚本内部**的 spawn（`test_cli_process` / `test_import_isolation` /
`test_mcp` / `check_lint` 等 10 处）从未带标志——父进程无控制台时，
Windows 会为每个这样的子进程**分配新的控制台窗口** ⇒ 闪烁复现。

⇒ 判据必须是**机械的**：不能靠"记得加"。本守卫把"闸门/发行链涉及的每个
`subprocess` 调用都带 `creationflags`"变成可执行断言。

## 判据

扫描**闸门与发行链实际执行的文件**（自维护——新增 `test_*.py` / `check_*.py`
自动纳入）：`tests/test_*.py` + `scripts/check_*.py` + `scripts/run_all_tests.py`
+ `scripts/build_dists.py`。

对每个 `subprocess.run/Popen/call/check_output` 调用：必须出现 `creationflags=`
关键字；否则**红**。确需豁免的调用在同一行或紧邻上一行写
`# no-window-exempt: <理由>`（**必须给理由**——空理由视为未豁免）。

为什么用"必须带关键字"而不是"值必须是 NO_WINDOW_FLAGS"：有些调用需要
**叠加**别的标志（如 `CREATE_NEW_PROCESS_GROUP`）或传非平凡表达式；
本守卫只保证"**作者想过这件事**"，值的正确性由 `core.environment.NO_WINDOW_FLAGS`
单源 + 代码评审保证。

退出码：0 = 通过；1 = 存在缺标志的调用。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent          # code/deeparche
TESTS = CODE_DIR / "tests"
SCRIPTS = CODE_DIR / "scripts"

#: 闸门与发行链实际执行的文件（自维护：新增 test_*/check_* 自动纳入）
EXTRA = ("run_all_tests.py", "build_dists.py")

_SPAWN_ATTRS = ("run", "Popen", "call", "check_call", "check_output")


def target_files() -> list[Path]:
    out = sorted(TESTS.glob("test_*.py")) + sorted(SCRIPTS.glob("check_*.py"))
    out += [SCRIPTS / n for n in EXTRA]
    return [p for p in out if p.is_file()]


def _is_spawn(node: ast.Call) -> bool:
    f = node.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        return f.value.id == "subprocess" and f.attr in _SPAWN_ATTRS
    return False


def _exempt(lines: list[str], lineno: int) -> bool:
    """同一行或紧邻上一行有 `# no-window-exempt: <非空理由>`。"""
    for i in (lineno - 1, lineno - 2):
        if 0 <= i < len(lines):
            line = lines[i]
            if "no-window-exempt" in line:
                reason = line.split("no-window-exempt", 1)[1].lstrip(":： ").strip()
                return bool(reason)
    return False


def main() -> int:
    missing: list[str] = []
    checked = 0
    for path in target_files():
        src = path.read_text(encoding="utf-8")
        lines = src.splitlines()
        try:
            tree = ast.parse(src)
        except SyntaxError as exc:
            print(f"❌ {path.name} 语法错误: {exc}")
            return 1
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _is_spawn(node)):
                continue
            checked += 1
            if any(kw.arg == "creationflags" for kw in node.keywords):
                continue
            if _exempt(lines, node.lineno):
                continue
            missing.append(f"{path.name}:{node.lineno}")

    print(f"  扫描 {len(target_files())} 个文件 / {checked} 处 subprocess 调用")
    if missing:
        print(f"❌ 缺 creationflags（父进程无控制台时会弹控制台窗口）: "
              f"{', '.join(missing)}")
        print("   处置：① 加 `creationflags=NO_WINDOW_FLAGS`"
              "（`from deeparche.core.environment import NO_WINDOW_FLAGS`）；"
              "② 确需可见控制台 ⇒ 同行/上一行写 "
              "`# no-window-exempt: <理由>`。")
        return 1
    print("✅ 不弹窗守卫通过（闸门/发行链的每个 subprocess 调用都带 creationflags）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
