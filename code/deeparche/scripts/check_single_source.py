#!/usr/bin/env python3
"""**能力单源 / 面接线覆盖**守卫（2026-10-13——A2-b 防回潮）。

背景（为什么需要机械守卫）：本轮 A1–A4 的共同缺陷形态是
**"实现齐全，只在某一面被显式调用"** ⇒ 其它面静默失效（服务面的后台结果
永久丢失、能力快照从不写、续跑永不发生）。这类缺陷**修好之后极易回潮**——
新增/移动一个调用点、或把某面的接线删掉，功能就再次静默失效，而**测试未必红**
（缺的是"哪两面都该调"这个事实的机械判据）。

判据（逐条可实测；AST 判定——不做文本正则，避免注释/文档字符串误伤）

  S1 **装配单源**：`startup_sync`（能力快照的启动同步）**只允许**在
     `product/orch/assembly.py` 被**调用**（`capabilities.py` 是它的定义处——
     定义不是调用，本判据自然不判它）。出现第二个调用点 ⇒ 红：
     "某面漏了装配"会变成"两面各调一次"的漂移形态。

  S2 **回合边界刷新覆盖**：`flush_turn_boundary` 必须被**三面**调用
     （`product/cli/repl.py` 交互面 · `product/cli/tasks.py` 脚本面 ·
     `product/api/runtime.py` 服务面）。缺任一面 ⇒ 红（该面的后台结果
     会永久丢失——正是 2026-10-13 修掉的缺陷）。

  S3 **续跑驱动覆盖**：`next_turn_input` 必须被**两面**调用
     （`product/cli/repl.py` + `product/api/runtime.py`）。缺任一面 ⇒ 红
     （该面永不续跑）。

  S4 **ctx 规模取值单源**：`product/**` **不得**读取 `last_ctx_input`
     ——该字段是 `CostTracker` 的内部量。上下文规模（ctx）在展示层只能经
     `CostTracker.format_full`（`/cost`）/ `format_summary`（成本行）取得。
     背景（2026-10-16 审计 F2）：P0-2 修掉了"`/cost` 取累计、成本行取单次"
     的**同屏两个数**，但**未加机械守卫** ⇒ 下次新增渲染点仍可能从别处
     （`turn_usage` / 消息体）自行推导 ctx，缺陷原样复现。

豁免：`tests/**`、`examples/**`、`scripts/**`（测试替身/示例/守卫自身）
不参与 S1/S2/S3/S4 扫描——它们**本来就不是产品面的接线点**。

用法：
    python scripts/check_single_source.py     # 退出码 0=全绿 / 1=违规
挂接：`run_all_tests.py` 自动纳入 `scripts/check_*.py`。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
PKG_ROOT = _HERE.parents[1]              # code/deeparche
PRODUCT = PKG_ROOT / "product"

#: S1 —— 装配单源：这些文件**允许**调用 `startup_sync`（其余 product 面 ⇒ 红）
S1_ALLOWED_CALLERS = {"product/orch/assembly.py"}
S1_NAME = "startup_sync"

#: S2 —— 回合边界刷新：这些面**必须**调用 `flush_turn_boundary`
S2_REQUIRED_CALLERS = {
    "product/cli/repl.py",
    "product/cli/tasks.py",
    "product/api/runtime.py",
}
S2_NAME = "flush_turn_boundary"

#: S3 —— 续跑驱动件：这些面**必须**调用 `next_turn_input`
S3_REQUIRED_CALLERS = {
    "product/cli/repl.py",
    "product/api/runtime.py",
}
S3_NAME = "next_turn_input"

#: S4 —— ctx 规模取值单源：这些属性名**不得**出现在 product 面
#: （展示层读 ctx 只允许经 `CostTracker.format_full` / `format_summary`）
S4_FORBIDDEN_ATTRS = {"last_ctx_input"}


def _called_names(tree: ast.AST) -> set[str]:
    """收集模块内**被调用**的符号名（`f()` 与 `mod.f()` 两种形态）。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
    return names


def _attr_names(tree: ast.AST) -> set[str]:
    """收集模块内出现的**属性名**（`x.y` 的 `y`——读/写都算）。

    用于 S4：对内部字段的**任何**触及都视为越界（展示层没有理由写它，
    读它则绕过 formatter ⇒ 同一缺陷形态）。
    """
    return {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}


def _scan() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """扫描 `product/**/*.py` ⇒ (调用名→文件集, 属性名→文件集)。"""
    callers: dict[str, set[str]] = {}
    attrs: dict[str, set[str]] = {}
    if not PRODUCT.is_dir():
        return callers, attrs
    for path in sorted(PRODUCT.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        rel = path.relative_to(PKG_ROOT).as_posix()
        for name in _called_names(tree):
            callers.setdefault(name, set()).add(rel)
        for name in _attr_names(tree):
            attrs.setdefault(name, set()).add(rel)
    return callers, attrs


def main() -> int:
    callers, attrs = _scan()
    problems: list[str] = []

    # S1 装配单源：调用点必须 ⊆ 白名单
    got = callers.get(S1_NAME, set())
    extra = sorted(got - S1_ALLOWED_CALLERS)
    if extra:
        problems.append(
            f"S1 装配单源破坏：`{S1_NAME}` 只允许在 "
            f"{sorted(S1_ALLOWED_CALLERS)} 调用，实际多出 {extra}"
            f"（第二接线点 ⇒ 面漂移风险）")

    # S2/S3 面覆盖：必须 ⊇ 必需面
    for name, required in ((S2_NAME, S2_REQUIRED_CALLERS),
                           (S3_NAME, S3_REQUIRED_CALLERS)):
        missing = sorted(required - callers.get(name, set()))
        if missing:
            problems.append(
                f"面接线缺失：`{name}` 未被 {missing} 调用 ⇒ 该面的功能会"
                f"静默失效（已调用面：{sorted(callers.get(name, set()))}）")

    # S4 ctx 规模取值单源：禁止面不得触及内部字段
    for name in sorted(S4_FORBIDDEN_ATTRS):
        hit = sorted(attrs.get(name, set()))
        if hit:
            problems.append(
                f"S4 ctx 取值单源破坏：`{name}` 是 CostTracker 内部字段，"
                f"不得在 product 面直接取用（实际出现于 {hit}）——"
                f"展示 ctx 请经 `format_full` / `format_summary`")

    if problems:
        print("❌ 能力单源/面接线覆盖守卫失败：")
        for p in problems:
            print(f"  - {p}")
        return 1

    print("✅ 能力单源/面接线覆盖守卫通过"
          f"（S1 装配单源 · S2 三面刷新 · S3 两面续跑驱动 · S4 ctx 取值单源）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
