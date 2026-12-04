"""hot_reload —— 工具面热重载 pack（P4 2026-12-02——D7 product:hot_reload）。

只注册薄工具：管理器由装配期 `HotReloadManager` 创建并 `attach` 到注册表；
pack 加载顺序与 manager attach 顺序无关。`/reload` 命令是全局 always-on
（`product/api/commands.py::register_commands`），**不在本包**。
"""

from __future__ import annotations

from deeparche.product.tools.hot_reload_tool import register_hot_reload_tool


def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    """注册 `hot_reload` 工具（仅工具；命令由全局命令装配点注册）。"""
    register_hot_reload_tool(registry)
