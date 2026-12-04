"""前端配置组合适配（API 稳定面薄包装——2026-11-17 OUT-000308）。

CLI 等展示层只消费**组合后的生效值**；组合语义单源仍在
`product.orch.config_compose`（本模块不重复实现任何合并规则）。
"""

from __future__ import annotations

from deeparche.product.orch.config_compose import (
    AgentDirectorySettings,
    InstructionSettings,
    resolve_agent_directory_settings,
    resolve_instruction_settings,
    resolve_media_exts,
)

__all__ = [
    "AgentDirectorySettings",
    "InstructionSettings",
    "resolve_agent_directory_settings",
    "resolve_instruction_settings",
    "resolve_media_exts",
]
