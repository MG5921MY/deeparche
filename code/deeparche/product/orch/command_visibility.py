"""命令展示可见性策略（产品展示投影——2026-12-01 OUT-000566）。

职责：
- 解析/持有 `[display.commands]` 的 `default` + `overrides`；
- 提供唯一判定 `visibility_for(command, direction)`；
- 提供产品展示视图的 `filter_records` / `filter_messages`。

边界：
- 只决定"面向用户的展示数据里是否包含 command input/output"；
- 不读写 EventLog，不修改 `DisplayProjector` / `TranscriptRecord.visible`；
- 不改变模型上下文 / `conversation_count`；
- `overrides` 以命令全名精确匹配；未注册命令的 override 保持 dormant
  （不生效、不阻塞）；
- 非法 level 在构造/配置解析期 fail-visible。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterable, Mapping

#: 命令可见性级别（default 与 overrides 共用）。
BOTH = "both"
INPUT = "input"
OUTPUT = "output"
NONE = "none"
VISIBILITY_LEVELS = (BOTH, INPUT, OUTPUT, NONE)
DEFAULT_VISIBILITY = BOTH

#: 命令记录方向（sys_command payload / legacy message 的 `direction`/`kind`）。
DIRECTIONS = (INPUT, OUTPUT)


def _validate_level(value: Any, where: str) -> str:
    """可见性级别校验（非法值 fail-visible，不静默回退）。"""
    if not isinstance(value, str):
        raise ValueError(
            f"{where} 期望字符串（{'/'.join(VISIBILITY_LEVELS)}），"
            f"实际 {type(value).__name__}: {value!r}")
    if value not in VISIBILITY_LEVELS:
        raise ValueError(
            f"{where} 只能是 {'/'.join(VISIBILITY_LEVELS)}，实际 {value!r}")
    return value


@dataclass(frozen=True)
class CommandVisibilityPolicy:
    """命令展示可见性策略（不可变；产品展示投影的唯一规则源）。

    Args:
        default: 未命中 overrides 的命令使用的基线级别。
        overrides: `命令全名 -> 级别`（精确匹配；未知命令保持 dormant）。
    """

    default: str = DEFAULT_VISIBILITY
    overrides: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        default = _validate_level(self.default, "[display.commands].default")
        raw = self.overrides or {}
        if not isinstance(raw, Mapping):
            raise ValueError(
                "[display.commands].overrides 必须是键值表，"
                f"实际 {type(raw).__name__}: {raw!r}")
        normalized: dict[str, str] = {}
        for name, level in raw.items():
            if not isinstance(name, str) or not name:
                raise ValueError(
                    "[display.commands].overrides 的命令名必须是非空字符串，"
                    f"实际 {type(name).__name__}: {name!r}")
            normalized[name] = _validate_level(
                level, f"[display.commands].overrides.{name}")
        object.__setattr__(self, "default", default)
        object.__setattr__(self, "overrides", MappingProxyType(normalized))

    def level_for(self, command: str) -> str:
        """命令的可见性级别（精确匹配；未命中 → default）。"""
        return self.overrides.get(str(command or ""), self.default)

    def visibility_for(self, command: str, direction: str) -> bool:
        """该命令在该方向（input/output）是否进入产品展示视图。"""
        if direction == INPUT:
            return self.level_for(command) in (BOTH, INPUT)
        if direction == OUTPUT:
            return self.level_for(command) in (BOTH, OUTPUT)
        raise ValueError(
            f"命令可见性方向只能是 {'/'.join(DIRECTIONS)}，实际 {direction!r}")


def filter_records(records: Iterable[Any],
                   policy: CommandVisibilityPolicy | None) -> list[Any]:
    """过滤中性 transcript records 中的 `sys_command`（不修改原记录）。

    output 记录若未携带命令名，则按 `call_id` 与本批 input 配对；
    配对不到时按 default 基线处理（不猜测具体命令）。
    """
    items = list(records)
    if policy is None:
        return items
    out: list[Any] = []
    command_by_call: dict[str, str] = {}
    for rec in items:
        if getattr(rec, "kind", "") != "sys_command":
            out.append(rec)
            continue
        payload = getattr(rec, "payload", None) or {}
        direction = str(payload.get("direction") or INPUT)
        command = str(payload.get("command") or "")
        call_id = str(payload.get("call_id") or "")
        if direction == INPUT and command and call_id:
            command_by_call[call_id] = command
        elif direction == OUTPUT and not command and call_id:
            command = command_by_call.get(call_id, "")
        if policy.visibility_for(command, direction):
            out.append(rec)
    return out


def filter_messages(messages: Iterable[Any],
                    policy: CommandVisibilityPolicy | None) -> list[Any]:
    """过滤 legacy 展示消息中的 `role="command"`（不修改原消息）。"""
    items = list(messages)
    if policy is None:
        return items
    out: list[Any] = []
    command_by_call: dict[str, str] = {}
    for msg in items:
        if not isinstance(msg, Mapping) or msg.get("role") != "command":
            out.append(msg)
            continue
        direction = str(msg.get("kind") or INPUT)
        command = str(msg.get("command_name") or "")
        call_id = str(msg.get("call_id") or "")
        if direction == INPUT and command and call_id:
            command_by_call[call_id] = command
        elif direction == OUTPUT and not command and call_id:
            command = command_by_call.get(call_id, "")
        if policy.visibility_for(command, direction):
            out.append(msg)
    return out


__all__ = [
    "BOTH", "INPUT", "OUTPUT", "NONE", "VISIBILITY_LEVELS",
    "DEFAULT_VISIBILITY", "DIRECTIONS", "CommandVisibilityPolicy",
    "filter_records", "filter_messages",
]
