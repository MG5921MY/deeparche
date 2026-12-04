#!/usr/bin/env python3
"""内部工具 public_name 冲突守卫（0.44.0 D）。

枚举产品 packs（`product/tools/packs`）与 agent 级内部工具包
（`product/agents/*/tools`）的 manifest 声明（tool.toml [tool].tools），
校验 namespace/local 与 public_name 唯一性；发现 internal/internal 重名
exit != 0。运行期 warning 不能替代本 CI/ L1 守卫。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterable

from deeparche.product.manifest import ScanRoot, discover_manifests
from deeparche.product.tools.namespace import (
    PRIORITY_INTERNAL, build_unit_from_pack,
)

CODE_DIR = Path(__file__).resolve().parent.parent
PACKS_DIR = CODE_DIR / "product" / "tools" / "packs"
AGENTS_DIR = CODE_DIR / "product" / "agents"


def _scan_roots(packs_dir: Path, agents_dir: Path) -> Iterable[tuple[Path, str]]:
    """内部工具扫描根：产品 packs 优先，其次各 agent 的 tools 目录。"""
    yield packs_dir, "product_packs"
    if not agents_dir.is_dir():
        return
    for tools_dir in sorted(
            path for path in agents_dir.glob("*/tools") if path.is_dir()):
        yield tools_dir, f"agent_tools/{tools_dir.parent.name}"


def collect_units(packs_dir: Path = PACKS_DIR,
                  agents_dir: Path = AGENTS_DIR):
    units = []
    for root_dir, source_prefix in _scan_roots(packs_dir, agents_dir):
        for pack in discover_manifests(
                "tool", [ScanRoot(root_dir, "builtin")],
                name_must_equal_dir=True, on_error="raise"):
            units.append(build_unit_from_pack(
                pack, source=f"{source_prefix}/{pack.name}",
                priority=PRIORITY_INTERNAL))
    return units


def find_conflicts(units) -> list[str]:
    errors: list[str] = []
    tools: dict[str, str] = {}
    commands: dict[str, str] = {}
    for unit in units:
        try:
            unit.validate()
        except ValueError as exc:
            errors.append(f"{unit.namespace}: manifest 非法: {exc}")
            continue
        if unit.prefix:
            errors.append(
                f"内部包 {unit.source} 不得使用 prefix=true（必须 flat）")
        if any("__" in name for name in unit.public_names):
            errors.append(
                f"内部包 {unit.source} final name 不得含 __: {unit.public_names}")
        for name in unit.public_names:
            if name in tools:
                errors.append(
                    f"internal/internal 工具冲突: {name} "
                    f"({tools[name]} vs {unit.source})")
            else:
                tools[name] = unit.source
        for command in unit.commands:
            if command in commands:
                errors.append(
                    f"internal/internal 命令冲突: {command} "
                    f"({commands[command]} vs {unit.source})")
            else:
                commands[command] = unit.source
    return errors


def main() -> int:
    try:
        units = collect_units()
    except Exception as exc:  # noqa: BLE001
        print(f"ERR 工具冲突守卫无法枚举内部单元: {exc}", file=sys.stderr)
        return 2
    errors = find_conflicts(units)
    if errors:
        for err in errors:
            print(f"ERR {err}", file=sys.stderr)
        return 1
    print(f"OK 内部工具 public_name 无冲突（{len(units)} 个单元）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
