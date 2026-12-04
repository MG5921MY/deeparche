#!/usr/bin/env python3
"""产品工具能力对等守卫（OUT-000148）。

对 `builtin.register_generic_tools` 与 `product.register_product_tools` 的
**交集工具**逐项比较：产品注册不得丢失工具、参数、描述或削弱安全/执行元数据。

允许 product 额外增加 recall / persistent / hot_reload / packs。
不调用真实网络/子进程；同一临时 work_dir、同一归一化 tools_config。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.core.tools import ToolDef, ToolRegistry  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402


# 比较字段：名称/描述/参数 + 安全与执行元数据。fn/cancel_factory 是闭包身份，
# 不属于能力契约；process_entry 是执行元数据，照比。
COMPARE_FIELDS = (
    "description",
    "parameters",
    "read_only",
    "writes_local",
    "network_access",
    "executes_code",
    "risk_level",
    "scope",
    "path_args",
    "permission",
    "resource_args",
    "background",
    "run_mode",
    "process_entry",
    "schema_hints",
)


def _build_registries(work: str):
    from deeparche.builtin.registry import register_generic_tools
    from deeparche.product.tools.registry import (
        build_tool_limits,
        build_websearch_provider,
        product_tools_config,
        register_product_tools,
        resolve_dump_dir,
    )

    base = {"file": {}}
    normalized = dict(base)
    normalized["file"] = product_tools_config(base)
    limits = build_tool_limits(normalized)
    dump_dir = resolve_dump_dir(normalized, work)
    websearch = build_websearch_provider(normalized, limits)

    direct = ToolRegistry()
    register_generic_tools(
        direct, work,
        tools_config=normalized,
        websearch_provider=websearch,
        media_exts=None,
        sandbox_runner=None,
        dump_dir=dump_dir,
        limits=limits,
        state_getter=None,
        process_owner=None,
    )

    product = ToolRegistry()
    register_product_tools(
        product, work,
        tools_config=base,
        media_exts=None,
        sandbox_runner=None,
        dump_dir=dump_dir,
        limits=limits,
        persistent_context_getter=None,
        emit=None,
        session_id_getter=None,
        process_owner=None,
    )
    return direct, product


def test_product_registration_preserves_direct_capabilities():
    """交集工具必须完全对等；产品可额外增加工具，但不得缩水。"""
    work = tempfile.mkdtemp(prefix="tools_parity_")
    direct, product = _build_registries(work)
    direct_names = direct.names
    product_names = set(product.names)

    missing = [name for name in direct_names if name not in product_names]
    assert not missing, f"产品注册丢失工具: {missing}"

    problems: list[str] = []
    for name in direct_names:
        d = direct.get(name)
        p = product.get(name)
        assert isinstance(d, ToolDef) and isinstance(p, ToolDef)
        for field in COMPARE_FIELDS:
            dv = getattr(d, field)
            pv = getattr(p, field)
            if dv != pv:
                problems.append(f"{name}.{field}: direct={dv!r} product={pv!r}")
        # 不比较闭包身份；只保证 direct 有取消能力时 product 不丢失。
        # product 可以新增取消能力（superset），但不能让 direct 的能力消失。
        if d.cancel_factory is not None:
            assert p.cancel_factory is not None, (
                f"{name}.cancel_factory: direct 有取消能力，product 丢失"
            )
    assert not problems, "产品工具能力缩水/漂移：\n" + "\n".join(problems)

    extras = sorted(product_names - set(direct_names))
    print(f"✅ 产品工具能力对等：交集 {len(direct_names)} 个；"
          f"产品额外 {len(extras)} 个（{', '.join(extras) or '无'}）")


if __name__ == "__main__":
    setup_stdout()
    test_product_registration_preserves_direct_capabilities()
    print("\n产品工具能力对等守卫通过 ✅")
