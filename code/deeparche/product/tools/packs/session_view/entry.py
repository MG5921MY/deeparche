"""session_view 产品工具包入口（PLAN-000531）。"""

from __future__ import annotations

from deeparche.product.tools.session_view_tool import register_session_view_tool


def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    register_session_view_tool(
        registry, work_dir=work_dir, tools_config=tools_config)
