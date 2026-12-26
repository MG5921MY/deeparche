#!/usr/bin/env python3
"""测试**自洽性**守卫：测试不得从 cwd 读真实配置（2026-10-19——防回归）。

## 为什么需要它

仓库根 `.deeparche/` 是 **gitignore 的本机运行状态**（本机实例里有
`[permissions].rules` 中的写面 deny、
reviewer 关闭、MCP 配置等）。任何测试只要写

    make_checker(os.getcwd(), ...)      # work_dir 缺省即 cwd
    make_checker(str(Path.cwd()), ...)

就会把**开发机的权限配置**读进断言 ⇒

1. 结果取决于"谁在哪台机器上跑"（不可复现，违反台账 R5）；
2. 实测代价：2026-10-19 一次 17 项"失败"里有 7 项纯由此产生（本机 deny 写面
   ⇒ `shell_execute` 被直接拒绝 ⇒ `confirm_handler` 不可达）；
3. 更隐蔽：闸门 `run_all_tests.py` 把子进程 cwd 换成 scratch 的 `cwd/` 并隔离
   用户配置 ⇒ 这类失败**在闸门里是绿的**（台账 R8），于是长期无人发现。

判据（AST，不做文本正则——注释/字符串不误伤）：`tests/**` 里下列**读配置**的
函数，其 work-dir 实参（第一位置实参或 `work_dir=` 关键字）是 cwd 表达式即判红：

- `make_checker` / `default_safety_checker` / `build_rules`
- `load_permission_config` / `permission_sources` / `permission_write_target`
- `load_config` / `assemble_session` / `SystemModelCallService`

cwd 表达式 = `os.getcwd()` / `Path.cwd()` / `os.curdir` / 字面量 `"."`。

**为什么不覆盖全部 `work_dir=` 调用**（2026-10-19 实测）：把判据扩到"任何调用的
`work_dir=` 是 cwd"会再报 11 处（`register_shell_tool` / `SkillManager` /
`build_sandbox` / `CommandContext` 等，分布在 8 个文件）——它们是**状态/路径基准**
（shell 执行目录、技能目录、沙箱根）而非配置读取，属另一批收口范围；本守卫只
锁已经治理完的"读配置"一类，避免把未治理项变成红灯噪音。

## 合规写法

自造夹具值，别读仓库：

    wd = scratch_path("xxx_wd_")                       # 单源临时根下
    write_config(wd, "permissions.toml", "[approval]\\ntool_confirmation = true\\n")
    make_checker(wd, require_approval=True, include_user=False)

`include_user=False` 表示"只认项目本地级"——配合 scratch 目录即为**空配置**
（全部走内置默认），断言完全自持。

## 例外

同一行或上一行写 `# hermetic-ok: <理由>` 即放行（用于确实要测"真实 cwd 解析"
的用例，如 `test_workdir_resolve.py`——它断言的正是 `os.getcwd()` 原样返回）。

用法：python scripts/check_tests_hermetic.py [--root <目录>]
退出码：0 = 无违规；1 = 有违规（逐条打印 文件:行）。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

#: 读配置的函数名（**按第一位置实参 / `work_dir=` 关键字判定**）
CONFIG_CALLS = {
    "make_checker",
    "default_safety_checker",
    "build_rules",
    "load_permission_config",
    "permission_sources",
    "permission_write_target",
    "load_config",
    "assemble_session",
    "SystemModelCallService",
}

#: 视为"work-dir 实参"的关键字名
WORK_KWARGS = {"work_dir", "workdir"}

OPT_OUT = "# hermetic-ok:"


def _is_cwd_expr(node: ast.AST) -> bool:
    """`os.getcwd()` / `Path.cwd()` / `os.curdir` / `"."`"""
    if isinstance(node, ast.Call):
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else (
            fn.id if isinstance(fn, ast.Name) else "")
        return name in {"getcwd", "cwd"} and not node.args
    if isinstance(node, ast.Attribute):
        return node.attr == "curdir"
    return isinstance(node, ast.Constant) and node.value == "."


def _call_name(node: ast.Call) -> str:
    fn = node.func
    if isinstance(fn, ast.Attribute):
        return fn.attr
    if isinstance(fn, ast.Name):
        return fn.id
    return ""


def _violations(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return [f"{path}: 解析失败（{exc.__class__.__name__}）"]
    lines = text.splitlines()
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name not in CONFIG_CALLS:
            continue
        target = node.args[0] if node.args else None
        for kw in node.keywords:
            if kw.arg in WORK_KWARGS:
                target = kw.value
        if target is None or not _is_cwd_expr(target):
            continue
        # 例外：本行或上一行写了 opt-out 注释
        window = lines[max(0, node.lineno - 2): node.lineno]
        if any(OPT_OUT in ln for ln in window):
            continue
        out.append(
            f"{path}:{node.lineno}: {name}(...) 用 cwd 当配置工作区 "
            f"⇒ 会读开发机 .deeparche/（改用 scratch_path + include_user=False）")
    return out


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(__file__).resolve().parent.parent
    if "--root" in args:
        root = Path(args[args.index("--root") + 1]).resolve()
    tests = root / "tests"
    if not tests.is_dir():
        print(f"⚠ 未找到测试目录：{tests}")
        return 0
    findings: list[str] = []
    scanned = 0
    for path in sorted(tests.rglob("*.py")):
        scanned += 1
        findings.extend(_violations(path))
    if findings:
        print(f"❌ 测试从 cwd 读真实配置 {len(findings)} 处（必须自造夹具值）")
        for line in findings:
            print(f"  {line}")
        return 1
    print(f"✅ 测试配置自洽（扫 {scanned} 个文件——无 cwd 配置依赖）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
