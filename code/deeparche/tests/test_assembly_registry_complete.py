#!/usr/bin/env python3
"""装配链**登记完整性**守卫（2026-10-20 审计收尾）：两处"未来遗漏"的机械判据。

## 要解决什么

矩阵式守卫（`test_model_state_matrix.py`）是**枚举式**的——它只覆盖被枚举到的
变更点与持有者。两类"未来遗漏"它抓不到：

1. **新增派生持有者**（`ModelState` 加一个字段）却没加判据 ⇒ 矩阵永远不会红；
2. **新增变更点**（又一处自己调单点函数/自己写状态）却没进矩阵 ⇒ 同上。

本文件用**自动枚举 + 与登记表比对**把这两类关掉：

- **① 字段 ↔ 判据覆盖**（反射）：`dataclasses.fields(ModelState)` 必须**恰好**等于
  `JUDGED_FIELDS ∪ NO_JUDGE_FIELDS`（后者每条必须写理由）——新增字段未归类即红；
- **② 调用点 ↔ 登记表**（AST）：扫 `product/`，收集「调用 `resolve_model_state` /
  `apply_to_components` / `write_command_state` 的 (文件, 函数)」集合，必须**恰好**等于
  下方的 `MUTATION_POINTS` 登记表——新增调用点未登记、或登记项已消失，双向都红。

**这不是"自动猜该有哪些变更点"**（无判据、必然变噪音），而是"不登记就红"：
登记一行成本极低，忘记登记立刻可见。
"""

import ast
import sys
from dataclasses import fields
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.product.orch.model_state import ModelState  # noqa: E402
from deeparche.tests._model_state_checks import (  # noqa: E402
    JUDGED_FIELDS,
    NO_JUDGE_FIELDS,
)

PKG = Path(code_dir) / "deeparche"
API_NAMES = {"resolve_model_state", "apply_to_components", "write_command_state"}

#: 变更点登记表（调用单点函数的位置）。新增一处就加一行；删除就删一行。
MUTATION_POINTS = {
    ("product/orch/actions/agent.py", "_switch_provider_model"),
    ("product/orch/actions/agent.py", "cmd_agent"),
    ("product/orch/actions/agent.py", "cmd_resume"),
    ("product/orch/restore.py", "restore_llm_settings"),
}


def test_every_model_state_field_is_classified():
    """① `ModelState` 每个字段都必须归类（判据 or 显式不需要判据+理由）。"""
    names = {f.name for f in fields(ModelState)}
    overlap = JUDGED_FIELDS & set(NO_JUDGE_FIELDS)
    assert not overlap, f"字段同时被归入两类：{sorted(overlap)}"
    classified = JUDGED_FIELDS | set(NO_JUDGE_FIELDS)
    missing = names - classified
    assert not missing, (
        f"`ModelState` 新增字段未归类：{sorted(missing)}——"
        f"要么在 tests/_model_state_checks.py 加判据并登记 JUDGED_FIELDS，"
        f"要么写进 NO_JUDGE_FIELDS 并给理由")
    stale = classified - names
    assert not stale, f"归类表里的字段在 ModelState 已不存在：{sorted(stale)}"
    for field_name, why in NO_JUDGE_FIELDS.items():
        assert why.strip(), f"NO_JUDGE_FIELDS[{field_name!r}] 必须写理由"
    print(f"✅ ModelState {len(names)} 个字段全部归类（判据 {len(JUDGED_FIELDS)} / "
          f"无需判据 {len(NO_JUDGE_FIELDS)}）")


def _collect_call_sites() -> set[tuple[str, str]]:
    """扫 `product/`：返回调用单点函数的 (相对文件, 最内层函数名) 集合。"""
    found: set[tuple[str, str]] = set()
    base = PKG / "product"
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(PKG).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue

        def walk(node: ast.AST, scope: str) -> None:
            for child in ast.iter_child_nodes(node):
                name = scope
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = child.name
                if isinstance(child, ast.Call):
                    fn = child.func
                    callee = (fn.attr if isinstance(fn, ast.Attribute)
                              else fn.id if isinstance(fn, ast.Name) else "")
                    if callee in API_NAMES:
                        found.add((rel, scope or "<module>"))
                walk(child, name)

        walk(tree, "")
    return found


def test_mutation_points_match_registry():
    """② 实际调用点集合必须恰好等于登记表（双向）。"""
    actual = _collect_call_sites()
    missing = MUTATION_POINTS - actual
    unregistered = actual - MUTATION_POINTS
    assert not unregistered, (
        f"发现**未登记**的模型变更点：{sorted(unregistered)}——"
        f"请在 MUTATION_POINTS 登记，并确认它在矩阵/切换用例里被覆盖")
    assert not missing, (
        f"登记表里的变更点已不存在：{sorted(missing)}——请从 MUTATION_POINTS 删除")
    print(f"✅ 模型变更点 {len(actual)} 处，与登记表完全一致")


if __name__ == "__main__":
    setup_stdout()
    test_every_model_state_field_is_classified()
    test_mutation_points_match_registry()
    print("\n登记完整性守卫全部通过 ✅")
