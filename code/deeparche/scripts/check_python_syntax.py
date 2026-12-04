"""check_python_syntax —— 解释器契约 + 全量语法闸门（2026-10-09）。

## 为什么需要它

`test_subagent_depends_on.py` 曾在 **CPython 3.11** 下直接 `SyntaxError`：
其 f-string 替换字段内含反斜杠——该写法自 **3.12（PEP 701）** 起才合法。
而本仓 `pyproject.toml` 声明 **`requires-python = ">=3.10"`**（并带
`tomli; python_version < "3.11"` 回退器）⇒ 该文件**违反自身契约**，
且因为它在测试列表里属"导入即失败"，等于**一条从未生效的防线**。

## 契约（本脚本机械固化）

1. **运行闸门的解释器必须落在 `requires-python` 内**；
2. **语法必须以 `.python-version` 钉住的解释器为基准验证**——因为"能否在旧版本上
   解析"只能由旧版本的解析器回答。若在更新的解释器上运行，本脚本**默认失败**
   （避免"在新解释器上全绿"被误当作契约成立）；确需如此时用
   `DACH_ALLOW_NEWER_PY=1` 显式降级为**可见告警**（并明确写出"未在基准版本验证"）。
3. **包内每个 `.py` 都要能解析**——不只测试列表里那些。此前语法错误只会在
   某个文件被当测试执行时才暴露；本检查一次扫全。

## 已知边界（诚实标注）

`ast.parse(..., feature_version=(3,10))` **拦不住** f-string 反斜杠这类
PEP 701 放宽（实测：同一文件在 `feature_version=(3,10)` 下仍解析通过）。
它只覆盖**语法层被版本 gate 住**的构造（如 `match` 在 <3.10）。
⇒ f-string 一类只能靠"**在基准解释器上真编译**"（第 2 条）发现。

用法（cwd=仓库根或包目录均可）：
    <py> code/deeparche/scripts/check_python_syntax.py
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent          # code/deeparche
REPO = PKG.parent.parent
SKIP_DIRS = {"__pycache__", "archived", ".ruff_cache", ".pytest_cache"}


def _declared_requires_python() -> str:
    """读 pyproject 的 requires-python（缺失则返回空串——不猜）。"""
    pyproj = REPO / "pyproject.toml"
    try:
        text = pyproj.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r'^\s*requires-python\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return m.group(1).strip() if m else ""


def _pinned_python() -> tuple[int, int] | None:
    """读 .python-version（uv 钉住的开发解释器）；无法解析返回 None。"""
    try:
        raw = (REPO / ".python-version").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    m = re.match(r"(\d+)\.(\d+)", raw)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _min_supported(req: str) -> tuple[int, int] | None:
    """从 `>=3.10` 之类取最低支持版本。"""
    m = re.search(r">=\s*(\d+)\.(\d+)", req or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _iter_py() -> list[Path]:
    out: list[Path] = []
    for cur, dirs, files in os.walk(PKG):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith(".py"):
                out.append(Path(cur) / f)
    return sorted(out)


def main() -> int:
    cur = sys.version_info[:2]
    req = _declared_requires_python()
    floor = _min_supported(req)
    pinned = _pinned_python()
    print(f"解释器: {sys.version.split()[0]}（{cur[0]}.{cur[1]}）")
    print(f"声明:   requires-python = {req or '<未声明>'}"
          f"{'（最低 %d.%d）' % floor if floor else ''}")
    print(f"基准:   .python-version = {'.'.join(map(str, pinned)) if pinned else '<缺失>'}")

    problems: list[str] = []

    # 契约 1：解释器不得低于最低支持版本
    if floor and cur < floor:
        problems.append(f"解释器 {cur[0]}.{cur[1]} 低于声明最低 {floor[0]}.{floor[1]}")

    # 契约 2：语法基准
    newer = bool(pinned and cur > pinned)
    if newer:
        if os.environ.get("DACH_ALLOW_NEWER_PY", "").strip() in ("1", "true", "yes"):
            print(f"⚠ 在 {cur[0]}.{cur[1]} 上运行（基准 {pinned[0]}.{pinned[1]}）——"
                  f"**未在基准版本验证语法**（DACH_ALLOW_NEWER_PY 显式降级）")
        else:
            problems.append(
                f"在 {cur[0]}.{cur[1]} 上运行，而基准是 {pinned[0]}.{pinned[1]}——"
                "新解释器无法回答「能否在旧版本解析」；"
                f"请用基准解释器跑闸门，或用 DACH_ALLOW_NEWER_PY=1 显式降级")

    # 契约 3：全量语法 + feature_version 双口径
    files = _iter_py()
    syntax_bad: list[str] = []
    fv_bad: list[str] = []
    for p in files:
        src = p.read_text(encoding="utf-8", errors="replace")
        rel = p.relative_to(PKG).as_posix()
        try:
            compile(src, str(p), "exec")            # 当前解释器：真编译
        except SyntaxError as exc:
            syntax_bad.append(f"{rel}:{exc.lineno} {exc.msg}")
        if floor:
            try:
                ast.parse(src, filename=str(p), feature_version=floor)
            except SyntaxError as exc:
                fv_bad.append(f"{rel}:{exc.lineno} {exc.msg}")

    print(f"扫描:   {len(files)} 个 .py")
    if syntax_bad:
        print(f"❌ 语法错误（当前解释器）{len(syntax_bad)} 处:")
        for s in syntax_bad[:15]:
            print(f"    {s}")
        problems.append(f"{len(syntax_bad)} 处语法错误")
    else:
        print("✅ 全部 .py 在当前解释器下可编译")
    if fv_bad:
        print(f"❌ feature_version({floor[0]}.{floor[1]}) 无法解析 {len(fv_bad)} 处:")
        for s in fv_bad[:15]:
            print(f"    {s}")
        problems.append(f"{len(fv_bad)} 处在最低版本语法下不可解析")
    elif floor:
        print(f"✅ 全部 .py 可用 feature_version({floor[0]}.{floor[1]}) 解析"
              f"（注：PEP 701 一类放宽不在此覆盖，靠契约 2 的基准编译兜底）")

    if problems:
        print("❌ 解释器契约未满足: " + "；".join(problems))
        return 1
    print("✅ 解释器契约满足（声明 / 基准 / 全量语法）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
