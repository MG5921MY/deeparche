"""请求投影历史清理（请求体预算 / 历史媒体 / 历史工具结果）。

设计边界（PLAN-000073 / OUT-000092）：
- **只清理模型请求投影**：EventLog 原始 turn payload 永不被改写；
- 清理规则以 `sys_context_cleanup` 事件持久化，`sys_context_restore` 撤销；
- 手动与自动（`on_413` / `older_than_turns`）共用同一 selector / plan /
  overlay / 事件；
- 当前用户回合与当前工具批次是**硬保护**，不暴露为配置；
- 不新增 provider/model 请求体或媒体总量配置键；413 由供应商响应检测，
  本地 serialized bytes 只用于判断清理是否真的产生了字节进展。

本模块保持 core 纯净：只依赖 `core.types` / `core.media`，不读 TOML，
不 import 产品层。
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import warnings
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from deeparche.core.media import b64_size_bytes
from deeparche.core.types import Part, Turn

#: 控制事件（`sys_` 前缀——与 LLM 协议 role/type 隔离）。
KIND_CLEANUP = "sys_context_cleanup"
KIND_CLEANUP_RESTORE = "sys_context_restore"

#: 清理类别（配置值名称；`tool_results` 不是 `tools`——避免与工具 schema 混淆；
#: `reasoning` 只清历史投影，整块省略，不产生占位文本）。
CATEGORIES: tuple[str, ...] = ("media", "tool_results", "reasoning")
AUTO_MODES: tuple[str, ...] = ("off", "on_413", "older_than_turns")
SCOPES: tuple[str, ...] = ("before_current", "older_than_turns")

MEDIA_PLACEHOLDER_PREFIX = "[media omitted:"
TOOL_PLACEHOLDER_PREFIX = "[tool result cleaned:"
#: reasoning 整块删除（Claude 签名 thinking 残缺块会 400）：不插入任何可见占位。
REASONING_PLACEHOLDER = ""

#: 413 清理后至少降低 5% 才允许重试一次（PLAN-000073 §10.2）。
MIN_RETRY_REDUCTION = 0.95


def _plain(value: Any) -> Any:
    """冻结事件结构 → 普通 dict/list（本模块不 import context 的私有 helper）。"""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _normalize_categories(values: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        if text not in CATEGORIES:
            raise ValueError(
                f"未知清理类别 {text!r}——只能是 {list(CATEGORIES)}")
        if text not in out:
            out.append(text)
    return tuple(out)


@dataclass(frozen=True)
class CleanupSettings:
    """`[context.cleanup]` 的 core 侧表示（产品层解析 TOML 后传入）。

    core 默认 `enabled=False`（平台零约定）；产品配置默认开启并采用
    `auto_mode=on_413`（PLAN-000073 的推荐默认）。
    """

    enabled: bool = False
    #: 手动清理白名单默认三类；auto 仍只有 media（reasoning 不默认自动清理）。
    manual_categories: tuple[str, ...] = (
        "media", "tool_results", "reasoning")
    auto_mode: str = "on_413"
    auto_categories: tuple[str, ...] = ("media",)
    auto_older_than_turns: int = 12

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "manual_categories",
            _normalize_categories(self.manual_categories))
        object.__setattr__(
            self, "auto_categories",
            _normalize_categories(self.auto_categories))
        if self.auto_mode not in AUTO_MODES:
            raise ValueError(
                f"未知 auto_mode {self.auto_mode!r}——只能是 {list(AUTO_MODES)}")
        if self.auto_older_than_turns < 0:
            raise ValueError("auto_older_than_turns 必须 >= 0")

    @classmethod
    def disabled(cls) -> "CleanupSettings":
        return cls(enabled=False)


@dataclass(frozen=True)
class CleanupRule:
    """持久化清理规则（事件 payload 的一部分）。"""

    op_id: str
    categories: tuple[str, ...]
    scope: str
    older_than_turns: int = 0
    reason: str = "manual"
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "categories": list(self.categories),
            "scope": self.scope,
            "older_than_turns": int(self.older_than_turns),
            "reason": self.reason,
            "created_at": float(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CleanupRule":
        return cls(
            op_id=str(data.get("op_id") or ""),
            categories=_normalize_categories(data.get("categories") or ()),
            scope=str(data.get("scope") or ""),
            older_than_turns=int(data.get("older_than_turns") or 0),
            reason=str(data.get("reason") or "manual"),
            created_at=float(data.get("created_at") or 0.0),
        )


@dataclass(frozen=True)
class CleanupTarget:
    """精确到 `event_id + part_index` 的清理目标（原 turn 的 part 下标）。"""

    event_id: str
    part_index: int
    category: str
    reason: str
    original_bytes: int
    placeholder: str
    media_id: str = ""
    mime_type: str = ""
    media_path: str = ""
    tool_name: str = ""
    tool_call_id: str = ""
    original_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "part_index": int(self.part_index),
            "category": self.category,
            "reason": self.reason,
            "original_bytes": int(self.original_bytes),
            "placeholder": self.placeholder,
            "media_id": self.media_id,
            "mime_type": self.mime_type,
            "media_path": self.media_path,
            "tool_name": self.tool_name,
            "tool_call_id": self.tool_call_id,
            "original_chars": int(self.original_chars),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CleanupTarget":
        category = str(data.get("category") or "")
        if category not in CATEGORIES:
            raise ValueError(f"未知清理目标类别 {category!r}")
        return cls(
            event_id=str(data.get("event_id") or ""),
            part_index=int(data.get("part_index") or 0),
            category=category,
            reason=str(data.get("reason") or ""),
            original_bytes=int(data.get("original_bytes") or 0),
            placeholder=str(data.get("placeholder") or ""),
            media_id=str(data.get("media_id") or ""),
            mime_type=str(data.get("mime_type") or ""),
            media_path=str(data.get("media_path") or ""),
            tool_name=str(data.get("tool_name") or ""),
            tool_call_id=str(data.get("tool_call_id") or ""),
            original_chars=int(data.get("original_chars") or 0),
        )


@dataclass
class CleanupPlan:
    """一次清理的完整计划/事实（手动 preview 不落事件；apply 落事件）。"""

    op_id: str
    rule: CleanupRule
    targets: list[CleanupTarget] = field(default_factory=list)
    before_bytes: int = 0
    after_bytes: int = 0
    placeholders: dict[str, str] = field(default_factory=dict)
    cache_cold: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "rule": self.rule.to_dict(),
            "targets": [target.to_dict() for target in self.targets],
            "before_bytes": int(self.before_bytes),
            "after_bytes": int(self.after_bytes),
            "placeholders": dict(self.placeholders),
            "cache_cold": bool(self.cache_cold),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CleanupPlan":
        return cls(
            op_id=str(data.get("op_id") or ""),
            rule=CleanupRule.from_dict(data.get("rule") or {}),
            targets=[
                CleanupTarget.from_dict(item)
                for item in (data.get("targets") or [])
            ],
            before_bytes=int(data.get("before_bytes") or 0),
            after_bytes=int(data.get("after_bytes") or 0),
            placeholders={
                str(k): str(v)
                for k, v in (data.get("placeholders") or {}).items()
            },
            cache_cold=bool(data.get("cache_cold")),
            note=str(data.get("note") or ""),
        )


def target_key(target: CleanupTarget) -> str:
    """目标唯一键（event_id + 原 part 下标 + 类别）。"""
    return f"{target.event_id}:{target.part_index}:{target.category}"


def plan_event_payload(plan: CleanupPlan) -> dict[str, Any]:
    return plan.to_dict()


def restore_event_payload(op_id: str) -> dict[str, Any]:
    return {"op_id": str(op_id)}


def active_plans_from_events(events: Sequence[Any]) -> list[CleanupPlan]:
    """从事件日志重放 active cleanup plans（reset/revert/restore 裁剪）。

    事件结构：`ConversationEvent`（有 `.kind`/`.payload`/`.event_id`）或
    同形 dict；本函数不依赖 context 的私有类型。
    """
    plans: list[tuple[int, CleanupPlan]] = []
    index_of: dict[str, int] = {}
    for i, ev in enumerate(events):
        eid = str(getattr(ev, "event_id", "") or
                  (ev.get("event_id") if isinstance(ev, Mapping) else "") or "")
        if eid:
            index_of[eid] = i
    for i, ev in enumerate(events):
        kind = str(getattr(ev, "kind", "") or
                   (ev.get("kind") if isinstance(ev, Mapping) else "") or "")
        payload = getattr(ev, "payload", None)
        if payload is None and isinstance(ev, Mapping):
            payload = ev.get("payload")
        payload = _plain(payload or {})
        if kind == "sys_reset":
            plans.clear()
            continue
        if kind in ("sys_revert", "sys_branch"):
            target = payload.get("target_event_id")
            if target is None:
                plans.clear()
            else:
                tid = str(target)
                if tid in index_of:
                    cutoff = index_of[tid]
                    plans = [(idx, plan) for idx, plan in plans
                             if idx <= cutoff]
                else:
                    # 目标不在当前日志：无法判断分支——保守清空（不应用未知规则）。
                    plans.clear()
            continue
        if kind == KIND_CLEANUP:
            try:
                plan = CleanupPlan.from_dict(payload)
            except Exception as exc:  # noqa: BLE001
                warnings.warn(
                    f"[cleanup] 忽略损坏的 {KIND_CLEANUP} 事件 {i}: {exc}",
                    RuntimeWarning)
                continue
            if not plan.op_id:
                continue
            plans = [(idx, old) for idx, old in plans
                     if old.op_id != plan.op_id]
            plans.append((i, plan))
            continue
        if kind == KIND_CLEANUP_RESTORE:
            op_id = str(payload.get("op_id") or "")
            if op_id:
                plans = [(idx, plan) for idx, plan in plans
                         if plan.op_id != op_id]
    plans.sort(key=lambda item: item[0])
    return [plan for _idx, plan in plans]


def measure_serialized_payload_bytes(payload: Any) -> int:
    """最终标准 payload 的 UTF-8 字节数（**只用于 413 后判断进展/预览**）。

    输入可为 `RequestView`（system/tools/messages）或同形 dict。不包含 HTTP
    headers；adapter 有更精确 wire serializer 时可在上层替换，本函数是
    可测试的一致近似值。
    """
    if isinstance(payload, Mapping):
        data: Any = payload
    else:
        # `RequestView.messages` 已含 system 消息；不再额外加入 view.system
        # （否则 system 会被重复计入 body 字节）。
        data = {
            "tools": getattr(payload, "tools", []),
            "messages": getattr(payload, "messages", []),
        }
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                     sort_keys=True, default=str)
    return len(raw.encode("utf-8"))


def _media_source(part: Part) -> str:
    return str(part.media_base64 or part.media_url or "")


def _media_digest(part: Part) -> str:
    return hashlib.sha256(_media_source(part).encode("utf-8")).hexdigest()


def _media_bytes(part: Part) -> int:
    if part.media_base64:
        return b64_size_bytes(part.media_base64)
    return len((part.media_url or "").encode("utf-8"))


def _media_placeholder(part: Part, *, media_id: str, reason: str) -> str:
    return (
        f"{MEDIA_PLACEHOLDER_PREFIX} id={media_id} "
        f"mime={part.mime_type or 'unknown'} bytes={_media_bytes(part)} "
        f"path={part.media_path or '-'} reason={reason}]"
    )


def _tool_placeholder(part: Part, *, reason: str) -> str:
    return (
        f"{TOOL_PLACEHOLDER_PREFIX} tool={part.tool_name or '-'} "
        f"call_id={part.tool_call_id or '-'} "
        f"original_chars={len(part.tool_result or '')} path=- "
        f"reason={reason}]"
    )


def _is_cleaned_media(part: Part) -> bool:
    return (part.type == "text"
            and str(part.text or "").startswith(MEDIA_PLACEHOLDER_PREFIX))


def _is_cleaned_tool(part: Part) -> bool:
    return (part.type == "tool_result"
            and str(part.tool_result or "").startswith(TOOL_PLACEHOLDER_PREFIX))


def _eligible_end(turns: Sequence[Turn], user_indices: Sequence[int],
                  scope: str, older_than_turns: int) -> int:
    if not user_indices:
        return 0
    if scope == "before_current":
        return int(user_indices[-1])
    if scope == "older_than_turns":
        n = int(older_than_turns or 0)
        if n <= 0:
            return int(user_indices[-1])
        if len(user_indices) <= n:
            return 0
        return int(user_indices[-n])
    raise ValueError(f"未知清理范围 {scope!r}——只能是 {list(SCOPES)}")


@dataclass
class ContextCleanupService:
    """纯选择/覆盖逻辑（无事件写入；事件与字节测量由 ContextManager 负责）。"""

    settings: CleanupSettings

    def plan(self, *, turns: Sequence[Turn], delivered_ids: set[str],
             user_turn_indices: Sequence[int], existing_targets: set[str],
             categories: Sequence[str], scope: str,
             older_than_turns: int = 0,
             reason: str = "manual") -> list[CleanupTarget]:
        cats = _normalize_categories(categories)
        if not cats:
            return []
        if scope not in SCOPES:
            raise ValueError(
                f"未知清理范围 {scope!r}——只能是 {list(SCOPES)}")
        end = _eligible_end(turns, user_turn_indices, scope, older_than_turns)
        media_entries: list[tuple[int, int, Part]] = []
        tool_entries: list[tuple[int, int, Part]] = []
        reasoning_entries: list[tuple[int, int, Part]] = []
        for i in range(end):
            turn = turns[i]
            eid = str(turn.event_id or "")
            if not eid or eid not in delivered_ids:
                continue
            for j, part in enumerate(turn.parts):
                key_media = f"{eid}:{j}:media"
                key_tool = f"{eid}:{j}:tool_results"
                key_reasoning = f"{eid}:{j}:reasoning"
                if part.media_url or part.media_base64:
                    if key_media in existing_targets or _is_cleaned_media(part):
                        continue
                    if "media" in cats:
                        media_entries.append((i, j, part))
                elif part.type == "tool_result":
                    if key_tool in existing_targets or _is_cleaned_tool(part):
                        continue
                    if "tool_results" in cats:
                        tool_entries.append((i, j, part))
                elif part.type == "reasoning":
                    if key_reasoning in existing_targets:
                        continue
                    if "reasoning" in cats:
                        reasoning_entries.append((i, j, part))

        targets: list[CleanupTarget] = []
        if "media" in cats and media_entries:
            groups: dict[str, list[tuple[int, int, Part]]] = {}
            for i, j, part in media_entries:
                groups.setdefault(_media_digest(part), []).append((i, j, part))
            dedup: list[tuple[int, int, Part, str]] = []
            kept: list[tuple[int, int, Part, str]] = []
            for digest, group in groups.items():
                group.sort(key=lambda item: (item[0], item[1]))
                if len(group) > 1:
                    for i, j, part in group[:-1]:
                        dedup.append((i, j, part, digest))
                i, j, part = group[-1]
                kept.append((i, j, part, digest))
            for i, j, part, digest in sorted(
                    dedup, key=lambda item: (item[0], item[1])):
                targets.append(CleanupTarget(
                    event_id=str(turns[i].event_id or ""),
                    part_index=j,
                    category="media",
                    reason="dedup",
                    original_bytes=_media_bytes(part),
                    placeholder=_media_placeholder(
                        part, media_id=digest[:12], reason="dedup"),
                    media_id=digest[:12],
                    mime_type=str(part.mime_type or ""),
                    media_path=str(part.media_path or ""),
                ))
            for i, j, part, digest in sorted(
                    kept, key=lambda item: (item[0], item[1])):
                targets.append(CleanupTarget(
                    event_id=str(turns[i].event_id or ""),
                    part_index=j,
                    category="media",
                    reason=reason,
                    original_bytes=_media_bytes(part),
                    placeholder=_media_placeholder(
                        part, media_id=digest[:12], reason=reason),
                    media_id=digest[:12],
                    mime_type=str(part.mime_type or ""),
                    media_path=str(part.media_path or ""),
                ))
        for i, j, part in sorted(tool_entries, key=lambda item: (item[0], item[1])):
            targets.append(CleanupTarget(
                event_id=str(turns[i].event_id or ""),
                part_index=j,
                category="tool_results",
                reason=reason,
                original_bytes=len((part.tool_result or "").encode("utf-8")),
                placeholder=_tool_placeholder(part, reason=reason),
                tool_name=str(part.tool_name or ""),
                tool_call_id=str(part.tool_call_id or ""),
                original_chars=len(part.tool_result or ""),
            ))
        for i, j, part in sorted(
                reasoning_entries, key=lambda item: (item[0], item[1])):
            targets.append(CleanupTarget(
                event_id=str(turns[i].event_id or ""),
                part_index=j,
                category="reasoning",
                reason=reason,
                original_bytes=len((part.text or "").encode("utf-8")),
                placeholder=REASONING_PLACEHOLDER,
                original_chars=len(part.text or ""),
            ))
        # 去重（防御：同一目标不得出现两次）
        unique: list[CleanupTarget] = []
        seen: set[str] = set()
        for target in targets:
            key = target_key(target)
            if key in seen:
                continue
            seen.add(key)
            unique.append(target)
        return unique


class _TurnEdit:
    """单 Turn 的 copy-on-write 编辑（保留原 part 下标映射）。"""

    def __init__(self, turn: Turn) -> None:
        self.turn = copy.copy(turn)
        self.original_parts = list(turn.parts)
        self.parts = list(turn.parts)

    def current_index(self, part: Part) -> int | None:
        for i, candidate in enumerate(self.parts):
            if candidate is part:
                return i
        return None

    def find_original(self, index: int) -> Part | None:
        if 0 <= index < len(self.original_parts):
            return self.original_parts[index]
        return None


def apply_cleanup_overlay(
        turns: Sequence[Turn],
        plans: Sequence[CleanupPlan],
) -> list[Turn]:
    """在 **copy** 上应用 active cleanup plans；原始 Turn/Part 零修改。"""
    active = [plan for plan in plans if plan.targets]
    if not active:
        return list(turns)
    by_event: dict[str, int] = {}
    for i, turn in enumerate(turns):
        if turn.event_id:
            by_event.setdefault(str(turn.event_id), i)
    edits: dict[int, _TurnEdit] = {}

    def edit_for(event_id: str) -> _TurnEdit | None:
        idx = by_event.get(str(event_id))
        if idx is None:
            return None
        edit = edits.get(idx)
        if edit is None:
            edit = _TurnEdit(turns[idx])
            edits[idx] = edit
        return edit

    def tool_index(edit: _TurnEdit, target: CleanupTarget) -> int | None:
        part = edit.find_original(target.part_index)
        if part is not None:
            idx = edit.current_index(part)
            if idx is not None:
                current = edit.parts[idx]
                if (current.type == "tool_result"
                        and (not target.tool_call_id
                             or current.tool_call_id == target.tool_call_id)):
                    return idx
        if target.tool_call_id:
            return next((i for i, p in enumerate(edit.parts)
                         if p.type == "tool_result"
                         and p.tool_call_id == target.tool_call_id), None)
        return next((i for i, p in enumerate(edit.parts)
                     if p.type == "tool_result"), None)

    def media_matches(p: Part, target: CleanupTarget) -> bool:
        # 用便宜的稳定字段（path/mime/原始字节）识别目标，避免每次请求
        # 对大 base64 重新 sha256。media_id 只在 plan 阶段用于去重/占位。
        if target.media_path and str(p.media_path or "") != target.media_path:
            return False
        if target.mime_type and str(p.mime_type or "") != target.mime_type:
            return False
        if target.original_bytes and _media_bytes(p) != target.original_bytes:
            return False
        return True

    def media_index(edit: _TurnEdit, target: CleanupTarget) -> int | None:
        part = edit.find_original(target.part_index)
        if part is not None:
            idx = edit.current_index(part)
            if idx is not None:
                current = edit.parts[idx]
                if (current.media_url or current.media_base64) \
                        and media_matches(current, target):
                    return idx
        has_identity = bool(
            target.media_path or target.mime_type or target.original_bytes)
        if has_identity:
            return next((i for i, p in enumerate(edit.parts)
                         if (p.media_url or p.media_base64)
                         and media_matches(p, target)), None)
        # 旧事件没有稳定字段：只在原 part 缺失时退回首块（兼容旧规则）。
        return next((i for i, p in enumerate(edit.parts)
                     if p.media_url or p.media_base64), None)

    def reasoning_index(edit: _TurnEdit, target: CleanupTarget) -> int | None:
        part = edit.find_original(target.part_index)
        if part is None or part.type != "reasoning":
            return None
        return edit.current_index(part)

    # 先删除完整 reasoning Part（签名 thinking 整块省略，不保留空签名/半块）。
    for plan in active:
        for target in plan.targets:
            if target.category != "reasoning":
                continue
            edit = edit_for(target.event_id)
            if edit is None:
                continue
            idx = reasoning_index(edit, target)
            if idx is None:
                continue
            if edit.parts[idx].type != "reasoning":
                continue
            del edit.parts[idx]

    # 先处理 tool_result（媒体占位会追加到同一 tool 消息的内容尾部）。
    for plan in active:
        for target in plan.targets:
            if target.category != "tool_results":
                continue
            edit = edit_for(target.event_id)
            if edit is None:
                continue
            idx = tool_index(edit, target)
            if idx is None:
                continue
            current = edit.parts[idx]
            if current.type != "tool_result" or _is_cleaned_tool(current):
                continue
            new_part = copy.copy(current)
            new_part.tool_result = target.placeholder
            edit.parts[idx] = new_part

    # 再处理 media（tool 消息的占位追加到已清理/原 tool_result 内容后）。
    for plan in active:
        for target in plan.targets:
            if target.category != "media":
                continue
            edit = edit_for(target.event_id)
            if edit is None:
                continue
            idx = media_index(edit, target)
            if idx is None:
                continue
            current = edit.parts[idx]
            if not (current.media_url or current.media_base64):
                continue
            if edit.turn.role == "tool":
                tr_idx = next((i for i, p in enumerate(edit.parts)
                               if p.type == "tool_result"), None)
                if tr_idx is not None:
                    tr = edit.parts[tr_idx]
                    new_tr = copy.copy(tr)
                    old = new_tr.tool_result or ""
                    new_tr.tool_result = (
                        f"{old}\n\n{target.placeholder}".strip()
                        if old else target.placeholder)
                    edit.parts[tr_idx] = new_tr
                    del edit.parts[idx]
                    continue
            edit.parts[idx] = Part(type="text", text=target.placeholder)

    out = list(turns)
    for idx, edit in edits.items():
        edit.turn.parts = edit.parts
        out[idx] = edit.turn
    return out


def cleanup_plan_summary(plan: CleanupPlan) -> dict[str, Any]:
    """命令/状态展示用的稳定摘要（不含大段原文）。"""
    return {
        "op_id": plan.op_id,
        "categories": list(plan.rule.categories),
        "scope": plan.rule.scope,
        "older_than_turns": plan.rule.older_than_turns,
        "reason": plan.rule.reason,
        "created_at": plan.rule.created_at,
        "targets": len(plan.targets),
        "before_bytes": plan.before_bytes,
        "after_bytes": plan.after_bytes,
        "cache_cold": plan.cache_cold,
    }


def make_op_id() -> str:
    return f"cln-{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:6]}"
