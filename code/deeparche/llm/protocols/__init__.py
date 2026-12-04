"""LLM 协议策略注册表（Phase 2 2026-10-21）。"""

from __future__ import annotations

from typing import Any

_REGISTRY: dict[str, Any] = {}


def register_protocol(name: str):
    def deco(cls):
        _REGISTRY[name] = cls
        return cls
    return deco


def get_strategy(name: str):
    if name not in _REGISTRY:
        raise ValueError(f"未注册的 LLM 协议: {name!r}（已注册: {sorted(_REGISTRY)}）")
    return _REGISTRY[name]


def protocol_names() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


from deeparche.llm.protocols import compatible as _compatible  # noqa: E402,F401
from deeparche.llm.protocols import claude as _claude  # noqa: E402,F401
from deeparche.llm.protocols import responses as _responses  # noqa: E402,F401
