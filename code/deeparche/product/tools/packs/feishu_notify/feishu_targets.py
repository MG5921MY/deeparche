"""飞书命名目标（pack 自持；唯一配置源 `[tools.feishu_notify.targets.*]`）。

- `enabled=false` 不出现在列表/不可发送；
- `default_target` 必须是 enabled target；
- target 名称是模型可见面；原始 ID 不返回给模型（命令 discover 除外）；
- `${VAR}` 由 `resolve_env_ref` 解析；缺失 → 空串（发送时可见错误）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from feishu_client import resolve_env_ref
from feishu_transport import FeishuError

#: 仅用于**诊断**缺失环境变量名；取值解析仍由 resolve_env_ref 单源负责。
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


@dataclass(frozen=True)
class Target:
    name: str
    kind: str                 # chat | user
    id: str                   # 已解析；空 = 环境变量缺失
    raw_id: str
    label: str
    description: str = ""
    tags: tuple[str, ...] = ()
    enabled: bool = True

    @property
    def ready(self) -> bool:
        return bool(self.id)

    @property
    def missing_env_key(self) -> str:
        """未解析时可供行动的 `${VAR}` 变量名；其他情况返回空串。

        只暴露变量名，不暴露 raw ID；非 `${VAR}` 形式的未解析由调用方显示
        通用 "missing id"。
        """
        if self.id:
            return ""
        match = _ENV_REF_RE.fullmatch((self.raw_id or "").strip())
        return match.group(1) if match else ""

    @property
    def receive_id_type(self) -> str:
        return "chat_id" if self.kind == "chat" else "open_id"

    def masked_id(self) -> str:
        if not self.id:
            return "(未解析)"
        if len(self.id) <= 6:
            return self.id
        return f"{self.id[:3]}…{self.id[-3:]}"


def parse_targets(cfg: dict) -> dict[str, Target]:
    raw = cfg.get("targets")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise FeishuError("[tools.feishu_notify.targets] 必须是配置表")
    targets: dict[str, Target] = {}
    for name, table in raw.items():
        if not isinstance(table, dict):
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}] 必须是配置表")
        kind = str(table.get("kind") or "").strip().lower()
        if kind not in ("chat", "user"):
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}].kind 必须是 "
                f"chat/user；实际 {kind!r}")
        raw_id = table.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}].id 必须是非空字符串")
        label = table.get("label")
        if not isinstance(label, str) or not label.strip():
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}].label 必须是非空字符串")
        description = table.get("description") or ""
        if not isinstance(description, str):
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}].description 必须是字符串")
        tags_raw = table.get("tags") or []
        if not isinstance(tags_raw, list) or not all(
                isinstance(t, str) for t in tags_raw):
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}].tags 必须是字符串数组")
        enabled = table.get("enabled", True)
        if not isinstance(enabled, bool):
            raise FeishuError(
                f"[tools.feishu_notify.targets.{name}].enabled 必须是布尔值")
        targets[str(name)] = Target(
            name=str(name), kind=kind, id=resolve_env_ref(raw_id),
            raw_id=raw_id.strip(), label=label.strip(),
            description=description.strip(), tags=tuple(tags_raw),
            enabled=enabled)
    default = str(cfg.get("default_target") or "").strip()
    if default:
        hit = targets.get(default)
        if hit is None:
            raise FeishuError(
                f"default_target={default!r} 不存在于 "
                f"[tools.feishu_notify.targets]")
        if not hit.enabled:
            raise FeishuError(
                f"default_target={default!r} 必须是 enabled target")
    return targets


def enabled_targets(cfg: dict) -> list[Target]:
    return [t for t in parse_targets(cfg).values() if t.enabled]


def resolve_target(cfg: dict, name: str = "") -> Target:
    targets = parse_targets(cfg)
    wanted = str(name or "").strip() or str(cfg.get("default_target") or "").strip()
    if not wanted:
        raise FeishuError(
            "未指定 target，且未配置 [tools.feishu_notify].default_target")
    hit = targets.get(wanted)
    if hit is None:
        raise FeishuError(f"未知 target：{wanted!r}")
    if not hit.enabled:
        raise FeishuError(f"target {wanted!r} 已禁用（enabled=false）")
    if not hit.id:
        if hit.missing_env_key:
            raise FeishuError(
                f"target {wanted!r} 的 id 未解析："
                f"{hit.missing_env_key} 未设置")
        raise FeishuError(
            f"target {wanted!r} 的 id 未解析：请检查 "
            f"[tools.feishu_notify.targets.{wanted}].id")
    return hit


def resolve_destination(cfg: dict, *, target: str = "", chat_id: str = "",
                        open_id: str = "") -> tuple[str, str, str, Target | None]:
    """target / chat_id / open_id 三选一 → (receive_id, type, name, Target)。"""
    t = str(target or "").strip()
    c = str(chat_id or "").strip()
    o = str(open_id or "").strip()
    if t and (c or o):
        raise FeishuError("target 与 chat_id/open_id 互斥——请只给一个")
    if c and o:
        raise FeishuError("chat_id 与 open_id 互斥——请只给一个")
    if t:
        hit = resolve_target(cfg, t)
        return hit.id, hit.receive_id_type, hit.name, hit
    if c:
        return c, "chat_id", "", None
    if o:
        return o, "open_id", "", None
    hit = resolve_target(cfg, "")
    return hit.id, hit.receive_id_type, hit.name, hit


def format_targets(cfg: dict) -> list[str]:
    default = str(cfg.get("default_target") or "").strip()
    lines: list[str] = []
    for target in enabled_targets(cfg):
        tags = ",".join(target.tags)
        desc = target.description or "-"
        marker = "default" if target.name == default else ""
        if target.ready:
            status = "ready"
        elif target.missing_env_key:
            status = f"missing {target.missing_env_key}"
        else:
            status = "missing id"
        lines.append(
            f"{target.name} | {target.kind} | {target.label} | {desc} | "
            f"{tags or '-'} | {status} | {marker or '-'}")
    return lines
