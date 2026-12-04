"""公共 API 契约快照构建（Phase 0 2026-10-21）。

只记录**公共**成员签名；任何签名变化必须在评审中显式更新快照：
    python scripts/gen_contracts_snapshot.py --update
"""

from __future__ import annotations

import dataclasses
import inspect
import json
from pathlib import Path


def _public_members(cls: type) -> dict:
    out: dict[str, str] = {}
    for name in sorted(dir(cls)):
        if name.startswith("_"):
            continue
        attr = inspect.getattr_static(cls, name)
        if isinstance(attr, property):
            out[name] = "property"
        elif callable(attr):
            try:
                out[name] = str(inspect.signature(attr))
            except (TypeError, ValueError):
                out[name] = "callable"
    return out


def build_snapshot() -> dict:
    from deeparche.core.context import ContextManager
    from deeparche.llm.client import LLMClient
    from deeparche.orch.service import events as ev
    from deeparche.product.api import ProductRuntime

    display_event = ev.DisplayEvent
    constants = {k: v for k, v in sorted(vars(ev).items())
                 if k.startswith("TYPE_") and isinstance(v, str)}
    return {
        "version": 1,
        "ports": {
            "ContextPort": _public_members(ContextManager),
            "DisplayPort": {
                "DisplayEvent": [f.name for f in dataclasses.fields(display_event)],
                "constants": constants,
            },
            "RuntimePort": _public_members(ProductRuntime),
            "LLMPort": _public_members(LLMClient),
        },
    }


def snapshot_path() -> Path:
    return Path(__file__).parent.parent / "tests" / "contracts_snapshot.json"


def dump_snapshot() -> str:
    return json.dumps(build_snapshot(), ensure_ascii=False, indent=2,
                      sort_keys=True) + "\n"
