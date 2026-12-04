#!/usr/bin/env python3
"""临时文件/目录**落点显式化**守卫（2026-10-10——同类缺陷根治的二道防线）。

为什么需要它（实测事故）：`builtin/mcp.py::_StderrTail` 用
`tempfile.TemporaryFile(...)` **未给 `dir=`**，其落点由 `tempfile.gettempdir()` 决定；
而 Windows 上该候选链**末端是 `os.getcwd()`** ⇒ 一旦 `TEMP` 对该进程不可用，
临时的 `tmp*` 文件就落进**进程工作目录**（实测：仓库根出现被锁定的 `tmpel3ejpif`）。

判据（AST，不做文本正则——注释/字符串不误伤）：包内凡调用
`tempfile.{TemporaryFile, NamedTemporaryFile, mkstemp, mkdtemp, TemporaryDirectory}`
**未显式给 `dir=`** ⇒ 红。显式给变量/表达式亦算合规（落点由调用方给定）。

例外与边界：
- `tests/**`：测试有单源夹具（`scratch_path`/`temp_root`）负责钉扎，本守卫只扫
  平台/产品层（`core` / `llm` / `orch` / `builtin` / `product`），避免与夹具的
  既定纪律重复执法；
- `dir=` 存在即放行（含 `dir=some_var`）——守卫只强制"显式"，不判定具体路径。

用法：python scripts/check_temp_dir_source.py [--root <目录>]
退出码：0 = 无违规；1 = 有违规（逐条打印 文件:行）。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SCAN_SUBDIRS = ("core", "llm", "orch", "builtin", "product")
CALLS = {"TemporaryFile", "NamedTemporaryFile", "mkstemp", "mkdtemp",
         "TemporaryDirectory"}


def _violations(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError) as exc:
        return [f"{path}: 解析失败（{type(exc).__name__}）"]
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else (
            fn.id if isinstance(fn, ast.Name) else "")
        if name not in CALLS:
            continue
        if any(kw.arg == "dir" for kw in node.keywords):
            continue
        out.append(f"{path}:{node.lineno}: {name}(...) 未显式给 dir= "
                   f"⇒ 落点可能回退 cwd（请显式指定暂存目录）")
    return out


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(__file__).resolve().parent.parent
    if "--root" in args:
        root = Path(args[args.index("--root") + 1]).resolve()
    findings: list[str] = []
    scanned = 0
    for sub in SCAN_SUBDIRS:
        base = root / sub
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            scanned += 1
            findings.extend(_violations(path))
    if findings:
        print(f"❌ 临时落点未显式化 {len(findings)} 处（必须显式 dir=）")
        for line in findings:
            print(f"  {line}")
        return 1
    print(f"✅ 临时落点均已显式化（扫 {scanned} 个文件——无裸 tempfile 创建）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
