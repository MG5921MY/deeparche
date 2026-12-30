"""
上下文管理模块（缓存友好的对话历史 + 消息序列化）

设计原理：
- 缓存友好：ContextManager 确保系统消息字节级稳定
- 注入机制：一次性注入 + 持久化注入（动态内容不影响缓存前缀）
- 历史控制：**不做估算裁剪**（路线 B 2026-09-13——估算退出决策主路径）；
  上下文预算由真实 usage 驱动的压缩负责（core/compaction 单轨）
- 序列化出口经 assert_tool_pairing 保证协议不变量（tool 配对连续——只断言不修复）

核心组件：
- ContextManager：缓存友好的上下文管理器（system 字节固定 + 注入机制）
- assert_tool_pairing：assistant.tool_calls ↔ tool 响应不变量断言（唯一出口）

缓存友好设计原则（参考 Reasonix + Kilo + MiMo-Code）：
- 系统消息在构造时固定，会话内字节级一致
- 动态内容（记忆/规则/Skill）作为用户消息前缀注入
- 永不修改系统消息，保护缓存前缀
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
import warnings
from contextlib import contextmanager
from types import MappingProxyType
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from deeparche.core.compaction import (COMPACTION_KIND,
                                       COMPACTION_STAGE_PERSIST,
                                       COMPACTION_STAGE_PROJECTION,
                                       SCHEMA_STATUS_EXACT,
                                       SCHEMA_STATUS_SOFT_FALLBACK,
                                       inflight_start,
                                       normalize_compaction_source)
from deeparche.core.errors import TOOL_CANCELLED
from deeparche.core.event_window import (DEFAULT_PAGE_LIMIT, ContextWindow,
                                         ContextWindowCheckpoint,
                                         ContextWindowError)
from deeparche.core.media import b64_size_bytes  # F5 2026-09-16 单源（b64 字节估算）
from deeparche.core.request_cleanup import (
    KIND_CLEANUP,
    KIND_CLEANUP_RESTORE,
    CleanupPlan,
    CleanupRule,
    CleanupSettings,
    ContextCleanupService,
    active_plans_from_events,
    apply_cleanup_overlay,
    cleanup_plan_summary,
    make_op_id,
    measure_serialized_payload_bytes,
    plan_event_payload,
    restore_event_payload,
    target_key,
)
from deeparche.core.types import Part, Turn


#: `build_messages` 接受的 Turn.role —— **= LLM 协议 role 集**（底座只序列化
#: 协议 role）。出现其它 role ⇒ 说明**映射缺失**（存储 role 须先经产品映射
#: 表），故直接报错而非静默透传。
TURN_ROLES = frozenset({"system", "user", "assistant", "tool"})

#: 回合中止时补写的 tool 结果文本（单一源；模型可见、语义明确）。
#: 只用于"已发出 tool_calls、但结果未及落盘"的终止路径——正常完成零写入。
TOOL_ABORTED_TEXT = "Error: 工具调用在回合结束前被中断（未执行完成）"

#: persistent 条目 id 形态（uuid4().hex 截断——跨 checkpoint/resume 稳定）。
_PERSISTENT_ID_LEN = 12
_PERSISTENT_ID_CHARS = frozenset("0123456789abcdef")


def _is_persistent_id(value: Any) -> bool:
    """checkpoint 恢复的 id 只接受生成形态；缺失/损坏由调用方重生成。"""
    return (isinstance(value, str)
            and len(value) == _PERSISTENT_ID_LEN
            and all(ch in _PERSISTENT_ID_CHARS for ch in value))


def restore_persistent_entries(
        context: ContextManager,
        entries: Sequence[Mapping[str, Any]] | None) -> None:
    """统一恢复 checkpoint persistent 注入（主会话/子代理/from_branch 共用）。

    合法 entry id 原样复用（跨 resume 稳定）；缺失/损坏由
    `inject_persistent` 重新生成。顺序/文本/level/managed_by 与 checkpoint
    一致；空文本/非 mapping 条目跳过（不写事件，只重建模型前缀）。
    """
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        text = str(entry.get("text") or "")
        if not text:
            continue
        context.inject_persistent(
            text, level=str(entry.get("level") or "user"),
            managed_by=str(entry.get("managed_by") or ""),
            entry_id=entry.get("id"))


class ToolBatchError(RuntimeError):
    """工具批次生命周期错误（open 嵌套/未知 id 写入/上下文 degraded）。"""


class RecoveryRequired(ToolBatchError):
    """历史已插队（assistant 后出现 user/assistant）——必须先显式 recovery。"""


@dataclass(frozen=True)
class ToolBatch:
    """从事件投影派生的工具批次状态（load/restart 可重建，不依赖临时字段）。"""

    anchor_event_id: str
    calls: tuple[tuple[str, str], ...]
    results: frozenset[str]
    state: str  # open | closed | corrupt

    @property
    def missing(self) -> tuple[str, ...]:
        done = self.results
        return tuple(cid for cid, _ in self.calls if cid not in done)


@dataclass(frozen=True)
class BatchView:
    """工具批次的一次线性扫描结果（`scan_tool_batches` 唯一输出）。"""

    anchor: int
    calls: tuple[tuple[str, str], ...]
    results: tuple[tuple[int, str], ...]
    late: tuple[int, ...]
    duplicates: tuple[int, ...]
    unknown: tuple[tuple[int, str], ...]
    boundary: int | None

    @property
    def state(self) -> str:
        """纯派生状态（不被扫描时机冻结）。"""
        if self.unknown or self.duplicates or self.late:
            return "corrupt"
        if self.missing:
            return "corrupt" if self.boundary is not None else "open"
        return "closed"

    @property
    def call_ids(self) -> frozenset[str]:
        return frozenset(cid for cid, _ in self.calls)

    @property
    def result_ids(self) -> frozenset[str]:
        return frozenset(cid for _, cid in self.results)

    @property
    def missing(self) -> tuple[str, ...]:
        done = self.result_ids
        return tuple(cid for cid, _ in self.calls if cid not in done)


def scan_tool_batches(turns: list[Turn]) -> list[BatchView]:
    """一次线性扫描所有工具批次（唯一扫描器）。

    归属规则：
    - 每个 assistant(tool_calls) 开启自己的批次；
    - 结果按 call_id 归 owner；当前批次缺失 id 的结果才是正常结果；
    - 后续批次的正常结果不会污染前一批次；
    - 非连续位置（user/assistant 后）的已知结果记为 late；
    - 完全不属于任何 calls 的结果记为当前批次的 unknown（无当前批次时由
      recovery 按 orphan 处理）。
    """
    batches: list[dict] = []
    current: dict | None = None
    owner_by_cid: dict[str, dict] = {}

    for i, turn in enumerate(turns):
        if turn.role == "assistant" and turn.has_tool_calls:
            # 新批次开始同时结束上一批（boundary 由事实派生，不冻结 state）
            if current is not None and current["boundary"] is None:
                current["boundary"] = i
            calls: list[tuple[str, str]] = []
            seen: set[str] = set()
            for tc in turn.tool_calls:
                cid = str(tc.get("id") or "")
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                calls.append((cid, str(tc.get("name") or "")))
            current = {
                "anchor": i, "calls": calls,
                "call_ids": set(seen),
                "results": [], "result_ids": set(),
                "late": [], "duplicates": [], "unknown": [],
                "boundary": None,
            }
            for cid, _ in calls:
                owner_by_cid.setdefault(cid, current)
            batches.append(current)
            continue

        if turn.role == "tool":
            if current is None:
                # 无锚点 tool turn：recovery 以 orphan 处理，扫描不归属
                continue
            for part in turn.parts:
                if part.type != "tool_result" or not part.tool_call_id:
                    continue
                cid = str(part.tool_call_id)
                owner = (current if cid in current["call_ids"]
                         else owner_by_cid.get(cid))
                if owner is None:
                    current["unknown"].append((i, cid))
                    continue
                owner["results"].append((i, cid))
                if cid in owner["result_ids"]:
                    owner["duplicates"].append(i)
                else:
                    owner["result_ids"].add(cid)
                if owner is not current or owner["boundary"] is not None:
                    owner["late"].append(i)
            continue

        # user / assistant(text) 是批次边界（迟到结果由此识别）
        if current is not None and current["boundary"] is None:
            current["boundary"] = i

    return [
        BatchView(
            anchor=b["anchor"], calls=tuple(b["calls"]),
            results=tuple(b["results"]),
            late=tuple(sorted(set(b["late"]))),
            duplicates=tuple(sorted(set(b["duplicates"]))),
            unknown=tuple(b["unknown"]),
            boundary=b["boundary"],
        )
        for b in batches
    ]

#: 协议**已占用**的 role / 内容块名（OpenAI + Anthropic）。新增任何**内部存储
#: role 前必查**：不得与之相交（否则协议解析歧义）。底座只登记，不解释用途。
PROTOCOL_RESERVED_NAMES = frozenset({
    "system", "user", "assistant", "tool", "function", "developer",
    "function_call", "tool_use", "tool_result",
})


def assert_tool_pairing(messages: list[dict]) -> None:
    """协议不变量纯断言（C3 2026-10-21）——出网前只读校验，不修复。

    合法形状：assistant(tool_calls) 后紧跟其全部 tool 响应（按顺序），
    不允许 user/assistant 插队、孤立 tool、缺响应；失败直接抛错，让
    上下文构造缺陷在发送前可见，而不是静默改写历史字节。
    """
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        role = m.get("role")
        if role == "tool":
            raise ValueError(
                f"工具配对破裂：messages[{i}] 是孤立 tool 消息")
        if role == "assistant" and m.get("tool_calls"):
            calls = m["tool_calls"]
            expected = [tc.get("id") for tc in calls]
            # 后台工具完成顺序可能不同于发起顺序；不变量是“同一批内
            # 1:1 且连续”，不是响应顺序。投影保持 append 顺序（稳定）；
            # 缺失/插队/孤儿仍失败。
            batch = messages[i + 1:i + 1 + len(expected)]
            if len(batch) != len(expected):
                raise ValueError(
                    f"工具配对破裂：messages[{i}] 的 tool_calls 缺少响应")
            if any(m.get("role") != "tool" for m in batch):
                raise ValueError(
                    f"工具配对破裂：messages[{i}] 的 tool 批次被插队")
            got_ids = {m.get("tool_call_id") for m in batch}
            if got_ids != set(expected):
                raise ValueError(
                    f"工具配对破裂：响应 {sorted(got_ids)} != "
                    f"调用 {sorted(expected)}")
            i += 1 + len(expected)
            continue
        i += 1


# ============================================================
# Event Log + 纯投影（2026-10-21 C0/C1 底座）
# ============================================================
# 设计约束：
# - 事件 append-only；事件 payload 深拷贝，外部改 Turn 不影响 log。
# - build_messages 只读 projection；mark_sent=False 零副作用。
# - 所有 log 写入只发生在 add_* / inject / typed control / reclaim，经 TimelineWriter。


def _freeze(value: Any) -> Any:
    """递归冻结事件 payload（tuple + MappingProxyType）——读共享、不可写。"""
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value: Any) -> Any:
    """冻结结构 → 可 JSON 序列化的 dict/list。"""
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(v) for v in value]
    return value


@dataclass(frozen=True)
class ConversationEvent:
    """不可变会话事件（一条事件 = 一个 append 记录）。"""
    event_id: str
    seq: int
    kind: str
    payload: Mapping
    ts: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", _freeze(self.payload))

    def to_dict(self) -> dict:
        return {"event_id": self.event_id, "seq": self.seq,
                "kind": self.kind, "payload": _thaw(self.payload),
                "ts": self.ts}

    @classmethod
    def from_dict(cls, data: dict) -> "ConversationEvent":
        return cls(event_id=str(data["event_id"]), seq=int(data["seq"]),
                   kind=str(data["kind"]),
                   payload=data.get("payload") or {},
                   ts=str(data.get("ts") or ""))


class ConversationLog:
    """会话级 append-only 事件日志；不负责 IO。"""

    def __init__(self, events: list[ConversationEvent] | None = None) -> None:
        self._events: list[ConversationEvent] = list(events or [])
        self._next_seq = (self._events[-1].seq + 1) if self._events else 1
        self._lock = threading.RLock()

    @property
    def events(self) -> tuple[ConversationEvent, ...]:
        # payload 已在 append/构造时递归冻结——共享引用安全且 O(1)。
        with self._lock:
            return tuple(self._events)

    @property
    def version(self) -> tuple[int, str]:
        """O(1) 变更版本（长度 + 末事件 ID）——投影缓存失效键。"""
        with self._lock:
            if not self._events:
                return (0, "")
            return (len(self._events), self._events[-1].event_id)

    def _prepare(self, kind: str, payload: dict,
                 event_id: str | None = None) -> ConversationEvent:
        """只构建事件，不提交内存（供 EventJournal 写前日志）。"""
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1
            eid = event_id or f"evt-{seq:06d}-{uuid.uuid4().hex[:8]}"
            return ConversationEvent(
                event_id=eid,
                seq=seq,
                kind=kind,
                payload=_freeze(payload),
                ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )

    def _commit(self, ev: ConversationEvent) -> None:
        with self._lock:
            self._events.append(ev)

    def _append(self, kind: str, payload: dict,
                event_id: str | None = None) -> ConversationEvent:
        with self._lock:
            ev = self._prepare(kind, payload, event_id=event_id)
            self._commit(ev)
            return ev

    def retain_window(
            self, event_ids: set[str], *, through_seq: int,
            extras: Sequence[ConversationEvent] = (),
    ) -> None:
        """热窗口收敛：只保留窗口引用 + 边界之后的追加事件。

        `_next_seq` 保持不变——evict 只收缩模型工作集，不改变全局时间线
        坐标。`through_seq` 之后的事件属于窗口后的新回合，必须保留。
        """
        with self._lock:
            keep = set(event_ids)
            merged = {ev.event_id: ev for ev in self._events
                      if ev.event_id in keep
                      or int(ev.seq) > int(through_seq)}
            for ev in extras:
                if ev.event_id in keep:
                    merged.setdefault(ev.event_id, ev)
            self._events = sorted(
                merged.values(), key=lambda ev: (int(ev.seq), ev.event_id))

    def copy(self) -> "ConversationLog":
        with self._lock:
            return ConversationLog(list(self._events))


# ---------------------------------------------------------------------------
# System prompt spec（0.45.8——固定 section/order；system 单 owner）
# ---------------------------------------------------------------------------
#: 固定 section 键（唯一值域；产品只提供文本，不允许任意 registry/DSL）。
#: 0.46：workspace context（AGENTS/memory/global_rules）不再属于 system——
#: 由 ContextManager 以 user 通道注入（system 只保留身份/环境/工具指导）。
PROMPT_SECTION_KEYS: tuple[str, ...] = (
    "identity", "environment", "shell_notes", "recommended_tools",
    "tool_guidance",
)
#: 默认顺序——必须与 0.45.7 初始装配字节顺序一致（减少无谓纪元）。
DEFAULT_SECTION_ORDER: tuple[str, ...] = PROMPT_SECTION_KEYS


@dataclass(frozen=True)
class SystemPromptSpec:
    """system prompt 的固定 section/order 规格（纯数据；无模板引擎）。

    - sections 按 key 保存原文（空串 = 省略；render 不产生空行）；
    - order 只允许固定 key（见 `PROMPT_SECTION_KEYS`）；
    - identity 保存原始身份文本（用于 transition 判定/审计），不进 epoch。
    """

    sections: tuple[tuple[str, str], ...]
    order: tuple[str, ...] = DEFAULT_SECTION_ORDER
    identity: str = ""

    def __post_init__(self) -> None:
        keys = tuple(k for k, _ in self.sections)
        if len(keys) != len(set(keys)):
            raise ValueError("SystemPromptSpec sections 键重复")
        unknown = set(keys) - set(PROMPT_SECTION_KEYS)
        if unknown:
            raise ValueError(f"SystemPromptSpec 未知 section: {sorted(unknown)}")
        # 0.45.8：order 是**参与渲染的 section 顺序**（允许子集；不在 order
        # 的 section = 省略）。只约束值域/非空/无重复——不要求全量覆盖。
        if not self.order:
            raise ValueError("SystemPromptSpec order 不能为空")
        if len(self.order) != len(set(self.order)):
            raise ValueError("SystemPromptSpec order 键重复")
        if any(k not in PROMPT_SECTION_KEYS for k in self.order):
            raise ValueError(
                f"SystemPromptSpec order 含未知 key: "
                f"{sorted(set(self.order) - set(PROMPT_SECTION_KEYS))}")

    @classmethod
    def from_sections(cls, sections: Mapping[str, str], *,
                      identity: str | None = None,
                      order: Sequence[str] | None = None,
                      ) -> "SystemPromptSpec":
        """由 dict 构建（缺省 section = 空；未知 key 报错；order 可子集）。"""
        clean = {k: str(sections.get(k) or "") for k in PROMPT_SECTION_KEYS}
        return cls(
            sections=tuple((k, clean[k]) for k in PROMPT_SECTION_KEYS),
            order=(DEFAULT_SECTION_ORDER if order is None else tuple(order)),
            identity=str(sections.get("identity") or "") if identity is None
            else str(identity),
        )

    def with_section(self, key: str, text: str) -> "SystemPromptSpec":
        """返回替换单个 section 的新 spec（不原地改）。"""
        if key not in PROMPT_SECTION_KEYS:
            raise ValueError(f"未知 section: {key}")
        data = dict(self.sections)
        data[key] = str(text)
        return SystemPromptSpec(
            sections=tuple((k, data.get(k, "")) for k in PROMPT_SECTION_KEYS),
            order=self.order,
            identity=str(text) if key == "identity" else self.identity,
        )

    def with_order(self, order: Sequence[str]) -> "SystemPromptSpec":
        """返回替换 order 的新 spec（保留 sections/identity；order 校验由构造）。"""
        return SystemPromptSpec(
            sections=self.sections, order=tuple(order), identity=self.identity)

    def section(self, key: str) -> str:
        return dict(self.sections).get(key, "")

    def to_dict(self) -> dict:
        """JSON 友好序列化（会话索引持久化——0.45.8）。"""
        return {"sections": dict(self.sections),
                "order": list(self.order),
                "identity": self.identity}

    @classmethod
    def from_dict(cls, data: Mapping | None) -> "SystemPromptSpec | None":
        """从索引恢复（缺失/非法 → None；调用方决定 fail closed）。

        0.45.8：order 必须随 spec 持久化并原样读回（自定义顺序不得丢失）；
        缺失/非法 order ⇒ None（不回退默认——避免“静默换顺序”）。
        """
        if not isinstance(data, Mapping):
            return None
        sections = data.get("sections")
        if not isinstance(sections, Mapping):
            return None
        order = data.get("order")
        if not isinstance(order, (list, tuple)) or not order:
            return None
        try:
            return cls.from_sections(
                {str(k): str(v) for k, v in sections.items()},
                identity=str(data.get("identity") or ""),
                order=tuple(str(k) for k in order))
        except (TypeError, ValueError):
            return None

    @property
    def identity_hash(self) -> str:
        if not self.identity:
            return ""
        return hashlib.sha256(self.identity.encode("utf-8")).hexdigest()[:16]

    def render(self) -> str:
        """按 order 拼接非空 section（`\\n\\n` 连接；空 section 不产生空行）。"""
        data = dict(self.sections)
        parts = [text for key in self.order
                 if (text := data.get(key) or "").strip()]
        return "\n\n".join(parts)


@dataclass(frozen=True)
class Epoch:
    """不可变请求纪元：system + tools + 身份（R1 2026-10-21）。"""
    epoch_id: str
    system_prompt: str
    tools: tuple[dict, ...]

    @classmethod
    def create(cls, system_prompt: str, tools: list[dict] | tuple[dict, ...]) -> "Epoch":
        payload = {"system": system_prompt, "tools": list(tools)}
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
        eid = hashlib.sha256(raw).hexdigest()[:16]
        return cls(epoch_id=eid, system_prompt=system_prompt,
                   tools=tuple(copy.deepcopy(dict(x)) for x in tools))


@dataclass(frozen=True)
class ReasoningBlock:
    """协议中立的 reasoning 块（文本 + 不透明 provenance token）。"""
    text: str
    signature: str | None = None


@dataclass(frozen=True)
class ReasoningAttachment:
    """Reasoning 旁路：按 assistant 消息序号对齐（0-based，不含 system）。"""
    assistant_ordinal: int
    blocks: tuple[ReasoningBlock, ...]


@dataclass(frozen=True)
class RequestView:
    """Provider 请求的完整纯投影（system/tools/messages 同源）。

    `messages` 是通用标准结构（无供应商私有键）；`reasoning` 是协议中立的
    类型化旁路——只有需要 thinking 签名的 Adapter 消费，其余忽略。
    """
    system: str
    tools: list[dict]
    messages: list[dict]
    epoch_id: str
    event_ids: tuple[str, ...]
    reasoning: tuple[ReasoningAttachment, ...] = ()


class RequestProjector:
    """唯一请求投影入口：不读 messages_log、不写事件/水位。"""

    @staticmethod
    def project(system: str, tools: list[dict],
                turns: list[Turn], *, epoch_id: str = "") -> RequestView:
        messages = _serialize_turns(system, turns)
        attachments: list[ReasoningAttachment] = []
        assistant_ordinal = 0
        for turn in turns:
            if turn.role != "assistant":
                continue
            blocks = tuple(
                ReasoningBlock(text=part.text or "",
                               signature=part.thinking_signature)
                for part in turn.parts
                if part.type == "reasoning" and part.thinking_signature
            )
            if blocks:
                attachments.append(ReasoningAttachment(
                    assistant_ordinal=assistant_ordinal, blocks=blocks))
            assistant_ordinal += 1
        return RequestView(
            system=system, tools=list(tools), messages=messages,
            epoch_id=epoch_id,
            event_ids=tuple(t.event_id for t in turns if t.event_id),
            reasoning=tuple(attachments),
        )


def _serialize_turns(system_message: str, turns: list[Turn]) -> list[dict]:
    """Turn list → provider wire messages（纯函数；不消费注入/不推进水位）。"""
    result: list[dict] = []
    if system_message:
        result.append({"role": "system", "content": system_message})

    idx = 0
    total = len(turns)
    while idx < total:
        turn = turns[idx]
        if turn.role == "tool":
            pending_media: list[Part] = []
            pending_notes: list[str] = []
            while idx < total and turns[idx].role == "tool":
                t = turns[idx]
                for p in t.parts:
                    if p.type == "tool_result":
                        result.append({
                            "role": "tool",
                            "tool_call_id": p.tool_call_id,
                            "name": p.tool_name,
                            "content": p.tool_result or "",
                        })
                    elif p.media_url or p.media_base64:
                        pending_media.append(p)
                    elif p.type == "text" and p.text:
                        # 清理占位（工具媒体被替换为 text Part）——附在 tool
                        # 批次后的 user 消息里；正常 tool turn 不含 text Part。
                        pending_notes.append(str(p.text))
                idx += 1
            if pending_media or pending_notes:
                blocks: list[dict] = []
                if pending_media:
                    blocks.append({"type": "text",
                                   "text": "[Attached media from tool result]"})
                for note in pending_notes:
                    blocks.append({"type": "text", "text": note})
                for p in pending_media:
                    m: dict[str, Any] = {"type": "media"}
                    if p.media_url:
                        m["media_url"] = p.media_url
                    if p.media_base64:
                        m["media_base64"] = p.media_base64
                    if p.media_path:
                        m["media_path"] = p.media_path
                    if p.mime_type:
                        m["mime_type"] = p.mime_type
                    blocks.append(m)
                result.append({"role": "user", "content": blocks})
            continue
        if turn.role == "assistant":
            # 无 tool_calls：content 必须存在（保留 ""）；有 tool_calls：
            # 标准工具形状统一 null（空正文不发送 ""）。
            content = (turn.text or None) if turn.has_tool_calls else turn.text
            msg: dict[str, Any] = {"role": "assistant", "content": content}
            reasoning = turn.reasoning_text
            if reasoning or turn.has_tool_calls:
                msg["reasoning_content"] = reasoning
            if turn.has_tool_calls:
                msg["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc["arguments"],
                                                    ensure_ascii=False),
                        },
                    }
                    for tc in turn.tool_calls
                ]
            result.append(msg)
        elif turn.role == "user":
            media = [p for p in turn.parts
                     if p.media_url or p.media_base64]
            if media:
                blocks: list[dict] = []
                for p in turn.parts:
                    if p.type == "text":
                        blocks.append({"type": "text", "text": p.text or ""})
                    elif p.media_url or p.media_base64:
                        m: dict[str, Any] = {"type": "media"}
                        if p.media_url:
                            m["media_url"] = p.media_url
                        if p.media_base64:
                            m["media_base64"] = p.media_base64
                        if p.media_path:
                            m["media_path"] = p.media_path
                        if p.mime_type:
                            m["mime_type"] = p.mime_type
                        blocks.append(m)
                result.append({"role": "user", "content": blocks})
            else:
                result.append({"role": "user", "content": turn.text})
        else:
            raise ValueError(
                f"未映射的 Turn.role={turn.role!r}——build_messages 只序列化 "
                f"{sorted(TURN_ROLES)}；存储 role 须先经产品映射表")
        idx += 1
    # C3：发送前只做纯断言；缺陷必须暴露，不允许出网前改写历史。
    assert_tool_pairing(result)
    return result


def _has_unresolved_tool_batch(turns: list[Turn]) -> bool:
    """是否存在未完成 tool 批次（用于 notice anchor）。"""
    for i in range(len(turns) - 1, -1, -1):
        t = turns[i]
        if t.role == "assistant" and t.has_tool_calls:
            calls = {tc["id"] for tc in t.tool_calls}
            for later in turns[i + 1:]:
                if later.role == "tool":
                    for p in later.parts:
                        if p.type == "tool_result":
                            calls.discard(p.tool_call_id)
            return bool(calls)
    return False


class TimelineWriter:
    """会话时间线单写者（串行队列）——所有事件写入唯一入口。

    R4 2026-10-21：`ConversationLog._append` 的锁只保证底层原子；本类把
    “谁可以写”收敛为单对象/单队列，ContextManager 不再直接持有 log.append。
    """

    def __init__(self, log: ConversationLog | None = None) -> None:
        self._log = log or ConversationLog()
        self._lock = threading.RLock()
        self._journal = None
        # 内部提交观察者（产品运行时可绑定 live feed；不进入公共端口；
        # 在提交锁内串行通知，回调异常隔离，不得阻塞 writer 主体）。
        self._event_listeners: list[Callable[[ConversationEvent], None]] = []

    def _add_event_listener(
            self, listener: Callable[[ConversationEvent], None]) -> None:
        if not callable(listener):
            raise TypeError("event listener 必须 callable")
        with self._lock:
            if listener not in self._event_listeners:
                self._event_listeners.append(listener)

    def _remove_event_listener(
            self, listener: Callable[[ConversationEvent], None]) -> None:
        with self._lock:
            try:
                self._event_listeners.remove(listener)
            except ValueError:
                pass

    def _notify_committed_locked(self, events: Sequence[ConversationEvent]) -> None:
        listeners = tuple(self._event_listeners)
        if not listeners:
            return
        for ev in events:
            for listener in listeners:
                try:
                    listener(ev)
                except Exception:                   # noqa: BLE001 —— 隔离
                    pass

    def attach_journal(self, journal, *, sync: bool = True) -> None:
        """接入 EventJournal（先 sync 既有事件，再逐事件写前落盘）。

        `sync=False`：调用方已确认内存事件全部来自该 journal（分支回滚的
        窗口事件子集）——跳过 `sync_existing` 的全量读取，避免把折叠历史
        重新读回（分支上下文只承接目标分支）。
        """
        with self._lock:
            if self._journal is journal:
                return
            if self._journal is not None:
                raise RuntimeError("TimelineWriter 已挂载其他 EventJournal")
            if journal is not None and sync:
                journal.sync_existing([e.to_dict() for e in self._log.events])
            self._journal = journal

    def set_next_seq(self, seq: int) -> None:
        """把下一事件 seq 对齐到会话全局坐标（分支上下文继续全局时间线）。

        分支上下文只装载 `0..target` 的子集；直接 append 会复用日志中已存在的
        seq。此入口把 `_next_seq` 抬到全局 `max+1`，保证 append-only 坐标单调。
        """
        with self._lock:
            self._log._next_seq = max(int(self._log._next_seq), int(seq))

    def detach_journal(self) -> None:
        with self._lock:
            self._journal = None

    @property
    def events(self) -> tuple[ConversationEvent, ...]:
        with self._lock:
            return self._log.events

    @property
    def version(self) -> tuple[int, str]:
        with self._lock:
            return self._log.version

    def append_with_coordinates(
            self, kind: str,
            payload_builder,
            *,
            critical: bool | None = None) -> ConversationEvent:
        """在同一 writer 锁内保留 seq、生成 event_id、构造 payload 并追加。

        `payload_builder(seq, event_id)` 用于需要自引用坐标的事件
        （B5 `sys_compaction` 的 summary/window checkpoint）。builder/生成
        event_id/写 journal/提交内存全部在同一锁内，禁止外部
        `next_seq` 后再 `append` 的两段式用法。
        """
        with self._lock:
            seq = int(self._log._next_seq)
            event_id = f"evt-{seq:06d}-{uuid.uuid4().hex[:8]}"
            payload = payload_builder(seq, event_id)
            ev = self._log._prepare(kind, payload, event_id=event_id)
            journal = self._journal
            if journal is not None:
                journal.append(ev, critical=critical)
            self._log._commit(ev)
            self._notify_committed_locked((ev,))
            return ev

    @contextmanager
    def transaction(self):
        """在写入序列化域内执行复合操作（校验+追加同锁，禁止两段式）。

        PLAN-000455 T1：session generation/fence/token 的校验与事件 append
        必须共享同一把 writer 锁——否则“先检查再追加”之间存在窗口。
        RLock 可重入：本域内继续调用 `append` 不会自锁。
        """
        with self._lock:
            yield

    def append(self, kind: str, payload: dict,
               event_id: str | None = None, *,
               critical: bool | None = None) -> ConversationEvent:
        with self._lock:
            ev = self._log._prepare(kind, payload, event_id=event_id)
            journal = self._journal
            if journal is not None:
                # 写前日志：critical=None 由 journal 按 kind 决策；显式值覆盖
                # （D1 预留：仅 tool role turn 可非 critical）。
                # core 不 import orch——保持分层纯净。
                journal.append(ev, critical=critical)
            self._log._commit(ev)
            self._notify_committed_locked((ev,))
            return ev

    def append_many(self, items: list[tuple[str, dict]], *,
                    critical: bool | None = None
                    ) -> list[ConversationEvent]:
        """一批事件作为单一逻辑事务提交（TimelineWriter 唯一批量入口）。"""
        if not items:
            return []
        with self._lock:
            events = [self._log._prepare(kind, payload)
                      for kind, payload in items]
            journal = self._journal
            if journal is not None:
                batch_append = getattr(journal, "append_many", None)
                if callable(batch_append):
                    batch_append(events, critical=critical)
                else:
                    # 旧 journal/测试夹具：保持逐条写前日志语义
                    for ev in events:
                        journal.append(ev, critical=critical)
            # journal 成功后才提交内存（失败 ⇒ 整批不进入上下文）
            for ev in events:
                self._log._commit(ev)
            self._notify_committed_locked(events)
            return events

    def retain_window(
            self, event_ids: set[str], *, through_seq: int,
            extras: Sequence[ConversationEvent] = (),
    ) -> None:
        """热窗口收敛（与 append 共用同一把锁——不会丢弃并发追加的事件）。"""
        with self._lock:
            self._log.retain_window(
                event_ids, through_seq=through_seq, extras=extras)

    def copy(self) -> "TimelineWriter":
        with self._lock:
            return TimelineWriter(self._log.copy())


# 事件 kind 命名空间（2026-10-22）：控制/通知统一 `sys_` 前缀——避免与
# LLM 协议 role/type（user/assistant/tool/thinking/tool_call...）冲突。
KIND_NOTICE = "sys_notice"
KIND_COMPACTION = "sys_compaction"
KIND_REVERT = "sys_revert"
KIND_RESET = "sys_reset"
KIND_RECLAIM = "sys_reclaim"
KIND_RECOVERY = "sys_recovery"
KIND_TURN_META = "sys_turn_meta"
KIND_TOOL_LATE = "sys_tool_late"
KIND_TURN_END = "sys_turn_end"
KIND_PROVIDER_ERROR = "sys_provider_error"
KIND_SESSION_STATE = "sys_session_state"
#: 模型窗口边界（durable；与 `sys_compaction` 配对，missing schema = fail-visible）。
KIND_CONTEXT_WINDOW = "sys_context_window"
#: durable 分支坐标（控制事件；不进入模型字节——resume/分支重建的边界来源）。
KIND_BRANCH = "sys_branch"

#: 请求序列化器版本（request digest 可解释性；主循环/side call 共用）。
SERIALIZER_EPOCH = "build_messages.v1"


def _request_canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)


def _request_sha(value: Any) -> str:
    return hashlib.sha256(
        _request_canonical(value).encode("utf-8")).hexdigest()[:16]


#: 动作前必须 durable 的事件（write-ahead 小表——不是策略引擎）。
#: `CRITICAL_KINDS` 仍是恢复关键集；本表只约束“动作前屏障”。
ACTION_BARRIERS: dict[str, tuple[str, ...]] = {
    "llm_call": ("sys_compaction", "sys_request"),
    # M1.2：审批决策/tool start 必须在派发/副作用前 durable。
    "tool_dispatch": ("sys_approval",),
    "tool_effect": ("sys_tool_start",),
}

#: D1（未来开关）：True ⇒ 全部 turn critical（初始策略，D1 不启用）；
#: False ⇒ 仅 tool role turn 非 critical（user/assistant 保持 critical）。
_TURN_TOOL_CRITICAL = True

# Phase 3 2026-10-21：事件投影注册表（消灭 _project_turns 的 if/elif 长链）。
PROJECTION_HANDLERS: dict[str, "Callable[[Any, ConversationEvent, int], None]"] = {}


def register_projection(kind: str):
    def deco(fn):
        PROJECTION_HANDLERS[kind] = fn
        return fn
    return deco


class _ProjectionState:
    __slots__ = ("events", "index", "out", "pending", "flush", "project")

    def __init__(self, *, events, index, out, pending):
        self.events = events
        self.index = index
        self.out = out
        self.pending = pending
        self.flush = None
        self.project = None


def _tag_compaction_failure(exc: BaseException, stage: str,
                            event_id: str | None = None) -> None:
    """给 `apply_compaction` 的真实失败阶段打标（T2/PLAN-000454）。

    不改异常类型、不改错误文本、不改 fail-closed 语义（既有 `except` 与
    测试仍按原类型捕获）；Loop 只读取两个附加属性决定 end 事实：
    - `compaction_stage`：apply（写入前校验）/ persist（durable 写失败）/
      projection（durable 后 evict/投影失败）；
    - `compaction_event_id`：durable `sys_compaction` 已写时的事件 id。
    """
    try:
        setattr(exc, "compaction_stage", stage)
        if event_id is not None:
            setattr(exc, "compaction_event_id", event_id)
    except Exception:  # noqa: BLE001 —— 打标失败不得掩盖原异常
        pass


class SessionMutationError(RuntimeError):
    """会话写栅栏协议错误基类（core；与 orch.SessionLeaseLost 独立）。"""


class SessionMutationBusy(SessionMutationError):
    """已有 active session mutation fence（不排队、不等待、不重试）。"""


class SessionWriteFenced(SessionMutationError):
    """后台 token 已过期或属于其它 Context：拒绝写入（不写事件/journal）。"""

    def __init__(self, *, operation_id: str, owner: str, reason: str,
                 expected_generation: int, current_generation: int) -> None:
        self.operation_id = str(operation_id)
        self.owner = str(owner)
        self.reason = str(reason)
        self.expected_generation = int(expected_generation)
        self.current_generation = int(current_generation)
        super().__init__(
            "后台写入已被会话栅栏拒绝"
            f"（{self.reason}）：operation={self.operation_id} "
            f"owner={self.owner} "
            f"expected_generation={self.expected_generation} "
            f"current_generation={self.current_generation}")


@dataclass(frozen=True)
class SessionWriteFence:
    """短会话结构写栅栏（PLAN-000455 T1；运行时生命周期，不持久化）。

    `release()` 只能释放签发它的 Context 的 active fence：
    - 同一 fence 重复 release 幂等；
    - 外部/手工构造的 fence 无释放者 ⇒ `SessionMutationError`。
    """

    fence_id: str
    owner: str
    generation: int
    context_id: str
    _release: Callable[["SessionWriteFence"], None] | None = field(
        default=None, repr=False, compare=False)

    def release(self) -> None:
        if self._release is None:
            raise SessionMutationError(
                f"外部/未知 SessionWriteFence 不能释放：{self.fence_id}")
        self._release(self)


@dataclass(frozen=True)
class BackgroundOperationToken:
    """后台派生操作令牌（PLAN-000455 T1；有效 = context_id + generation）。

    不持久化、不跨 Context/会话/进程复用；fence begin 使既有 token 永久失效。
    """

    operation_id: str
    owner: str
    context_id: str
    generation: int


class ContextManager:
    """Event Log 薄门面：turns/build 都是从事件日志计算的纯投影。

    R2–R6 2026-10-21：事件是唯一权威；不存在整段视图快照。
    - prune / compaction / revert / reset 都是 typed 事件；
    - 投影按事件顺序动态计算；revert 以目标 event_id 建立分支；
    - messages_log 不再是 context 输入（只在产品层做展示流）。
    """

    def __init__(self, system_message: str = "", *,
                 spec: SystemPromptSpec | None = None,
                 cleanup: CleanupSettings | None = None) -> None:
        if spec is not None:
            system_message = spec.render()
        self._spec = spec
        self._system_message = system_message
        self._writer = TimelineWriter()
        #: 会话写栅栏（PLAN-000455 T1）：运行时生命周期，不持久化/不跨恢复。
        #: context_id 是实例身份——from_events/from_window/from_branch/fork
        #: 都会得到新身份，旧 token 因 context_id 不同而失效。
        self._context_id = f"ctx-{uuid.uuid4().hex}"
        self._session_generation = 0
        self._active_fence: SessionWriteFence | None = None
        self._persistent: list[dict] = []
        self._sent_ids: set[str] = set()
        self._delivered_ids: set[str] = set()
        # 请求投影历史清理（PLAN-000073）：只影响 build_request 的副本视图，
        # 不改写 EventLog / `turns`。rules 由 `sys_context_cleanup` 事件派生。
        self._cleanup = cleanup or CleanupSettings.disabled()
        self._cleanup_service = ContextCleanupService(self._cleanup)
        self._cleanup_plans_cache: list[CleanupPlan] | None = None
        self._cleanup_plans_scanned: int = 0
        self._cleanup_plans_tail: str = ""
        # usage_ledger 随 session.json checkpoint 持久化；不进 EventLog/模型字节。
        # UsageLedger：event_id -> {"total": Usage, "last": Usage|None}
        self._usage: dict[str, dict[str, Any]] = {}
        self._meta_lock = threading.RLock()
        self._epoch: Epoch | None = None
        #: `turns` 投影缓存（事件只增/typed revert ⇒ 版本键足够；避免
        #: 每次访问全量 `_thaw`——soak 3000 轮 O(N²) 的根因）。
        self._turns_cache: list[Turn] | None = None
        self._turns_cache_key: tuple[int, str] | None = None
        #: 工具批次扫描缓存（事件版本键；active_batch 热路径 O(1) 命中）
        self._batch_cache: tuple[tuple[int, str], list[BatchView]] | None = None
        #: 当前模型窗口（None = 尚未压缩，模型视图仍是全量事件）。
        self._window: ContextWindow | None = None
        self._window_checkpoint: ContextWindowCheckpoint | None = None
        #: 增量投影缓存（append-only 快路径；reset/revert 走全量重建）
        self._proj_cache: dict | None = None
        # R4：工具批次未闭合时注入的 notice 先排队，批次结束后才 append。
        self._pending_notices: list[tuple[str, str]] = []
        # OUT-000245：close_turn 写入失败 ⇒ degraded（下一次 add_user/build
        # 明确失败，不进入"未闭合但继续"的静默状态）。
        self._degraded: str | None = None
        #: 最近一次 recover_interrupted_turn 的审计报告（无恢复 = []）。
        self.last_recovery: list[dict] = []
        #: 当前回合终态簿记（AgentLoop.begin_turn/close_turn 单源）
        self._open_turn_id: str | None = None
        self._turn_tool_calls = 0
        self._turn_tool_results = 0

    # ------------------------------------------------------------------
    # 事件/持久化注入
    # ------------------------------------------------------------------
    def attach_event_journal(self, journal, *, sync: bool = True) -> None:
        """挂载 EventJournal（生产装配/回合入口调用；None = 纯内存）。

        `sync=False` 只用于分支回滚上下文：事件子集已经来自该 journal，
        不再做 `load_events` 全量对齐。
        """
        self._writer.attach_journal(journal, sync=sync)

    def _add_event_listener(
            self, listener: Callable[[ConversationEvent], None]) -> None:
        """内部提交观察者（live feed 绑定用；不是公共 ContextPort 成员）。"""
        self._writer._add_event_listener(listener)

    def _remove_event_listener(
            self, listener: Callable[[ConversationEvent], None]) -> None:
        self._writer._remove_event_listener(listener)

    @property
    def event_journal(self):
        return self._writer._journal

    def detach_event_journal(self) -> None:
        self._writer.detach_journal()

    def flush_event_journal(self) -> None:
        journal = self.event_journal
        if journal is not None:
            journal.flush()

    # ------------------------------------------------------------------
    # 会话写栅栏 / 后台操作 token（PLAN-000455 T1）
    # ------------------------------------------------------------------
    @property
    def session_generation(self) -> int:
        """会话 generation：只在 begin_session_mutation() 成功时 +1。"""
        with self._writer.transaction():
            return self._session_generation

    @property
    def active_session_fence(self) -> SessionWriteFence | None:
        """当前 active session mutation fence（只读；PLAN-000455 T3）。

        plan→commit 校验用：commit 要求 plan 的 fence 仍是当前 active fence
        且 generation 未再推进；只读，不泄露 release 之外的状态。
        """
        with self._writer.transaction():
            return self._active_fence

    def begin_session_mutation(self, owner: str) -> SessionWriteFence:
        """取得短会话结构写栅栏；成功即推进 generation（不回退）。

        同一 Context 同时最多一个 active fence；已有 ⇒ SessionMutationBusy
        （不排队、不等待）。generation 推进与 append/token 校验共用
        TimelineWriter 序列化域。
        """
        owner = str(owner or "")
        if not owner:
            raise ValueError("SessionWriteFence owner 不能为空")
        with self._writer.transaction():
            if self._active_fence is not None:
                raise SessionMutationBusy(
                    "已有 active session mutation fence："
                    f"{self._active_fence.fence_id} "
                    f"owner={self._active_fence.owner}")
            self._session_generation += 1
            released = False

            def _release(fence: SessionWriteFence) -> None:
                nonlocal released
                with self._writer.transaction():
                    if released:
                        return
                    if self._active_fence is not fence:
                        raise SessionMutationError(
                            "释放外部/未知 SessionWriteFence："
                            f"{fence.fence_id}")
                    self._active_fence = None
                    released = True

            fence = SessionWriteFence(
                fence_id=f"fence-{uuid.uuid4().hex}",
                owner=owner,
                generation=self._session_generation,
                context_id=self._context_id,
                _release=_release,
            )
            self._active_fence = fence
            return fence

    def acquire_background_token(self, owner: str) -> BackgroundOperationToken:
        """取得后台派生操作 token；active fence 期间不可取得（不等待）。"""
        owner = str(owner or "")
        if not owner:
            raise ValueError("BackgroundOperationToken owner 不能为空")
        with self._writer.transaction():
            if self._active_fence is not None:
                raise SessionMutationBusy(
                    "active session mutation fence 期间不能取得后台 token："
                    f"{self._active_fence.fence_id} "
                    f"owner={self._active_fence.owner}")
            return BackgroundOperationToken(
                operation_id=f"bg-{uuid.uuid4().hex}",
                owner=owner,
                context_id=self._context_id,
                generation=self._session_generation,
            )

    def validate_background_token(
            self, token: BackgroundOperationToken) -> bool:
        """token 是否仍属于当前 Context 且 generation 未推进。"""
        with self._writer.transaction():
            return (token.context_id == self._context_id
                    and token.generation == self._session_generation)

    def _fenced_background_payload(
            self, payload: dict,
            token: BackgroundOperationToken) -> dict:
        """校验 token 并写入 background 标记（调用方必须持 writer 锁）。"""
        if token.context_id != self._context_id:
            reason = "foreign_context"
        elif token.generation != self._session_generation:
            reason = "stale_generation"
        else:
            reason = ""
        if reason:
            raise SessionWriteFenced(
                operation_id=token.operation_id, owner=token.owner,
                reason=reason, expected_generation=token.generation,
                current_generation=self._session_generation)
        data = dict(payload or {})
        data["background_sidecall"] = True
        data["background_owner"] = token.owner
        return data

    def ensure_action_barriers(self, action: str) -> None:
        """动作前屏障：该动作相关事件已出现则 flush 到 durable。

        小表语义（B++）：
        - `llm_call`：`sys_compaction`/`sys_request` 必须 durable；
        - 仅当对应 kind 已出现才 flush（无事件不制造空屏障）；
        - flush 失败向上抛，调用方必须**中止动作**（不发送 LLM 请求）。
        """
        required = ACTION_BARRIERS.get(action)
        if not required:
            raise ValueError(f"未登记的动作屏障：{action!r}")
        present = {ev.kind for ev in self._writer.events}
        if any(k in present for k in required):
            self.flush_event_journal()

    @classmethod
    def from_events(cls, system_message: str, events: list[dict],
                    usage_ledger: dict | None = None, *,
                    spec: SystemPromptSpec | None = None,
                    cleanup: CleanupSettings | None = None) -> "ContextManager":
        """从持久化事件重建（resume 单源；事件日志即历史）。

        `cleanup` 只影响**新**规则/自动模式的开关；已持久化的
        `sys_context_cleanup` marker 无论配置如何都会继续作用于请求投影，
        直到 `sys_context_restore` 撤销（回滚 = 关闭开关 + 删除 active rule）。

        窗口语义（B5）：`sys_compaction` 是单一窗口事件，payload 同时承载
        summary 与 ContextWindowCheckpoint；旧 `sys_context_window` 双事件
        或字段缺失 ⇒ `ContextWindowError`（fail-visible，不做兼容双读）。
        带窗口的会话在重建后只保留当前模型窗口对应的
        `turns/usage/sent/delivered`。
        """
        return cls._assemble_from_events(
            system_message, events, usage_ledger,
            spec=spec, cleanup=cleanup)

    @classmethod
    def from_unbounded(cls, system_message: str, events: list[dict],
                       usage_ledger: dict | None = None, *,
                       spec: SystemPromptSpec | None = None,
                       cleanup: CleanupSettings | None = None,
                       ) -> "ContextManager":
        """显式 **UNBOUNDED** 模型状态（无 durable compaction window）。

        没有 summary/window 时模型必须看到全部可见历史——这是**语义状态**，
        不是第二套 loader：装配复用 `_assemble_from_events`，与
        `from_window` 的 BOUNDED 路径同源。生产 resume 只允许
        `BOUNDED → from_window` / `UNBOUNDED → from_unbounded` 两种入口；
        `from_events` 仅保留为测试 oracle/显式 export 工具。
        """
        return cls._assemble_from_events(
            system_message, events, usage_ledger,
            spec=spec, cleanup=cleanup)

    @classmethod
    def from_window(cls, system_message: str, events: list[dict],
                    window: ContextWindowCheckpoint | Mapping,
                    usage_ledger: dict | None = None, *,
                    archive=None,
                    spec: SystemPromptSpec | None = None,
                    cleanup: CleanupSettings | None = None,
                    ) -> "ContextManager":
        """从 durable 窗口边界 + 窗口事件重建（Phase 3b resume 单源）。

        - `window` 是 `sys_context_window` 的纯数据契约（缺字段 fail-visible）；
        - `events` 只应包含窗口事件 + `through_seq` 之后的事件（可选含当前
          epoch / 目标在窗口内的 overlay 事件）；不得传入全量历史；
        - `prefix/pinned/tail` 引用若不在 `events`，从 `archive.get_event`
          按 event_id 读取（缺失 ⇒ `ContextWindowError`，不静默裁剪）；
        - 复用 Phase 3a 校验（`_validate_context_windows`）与投影缓存裁剪。
        """
        from deeparche.core.event_window import resolve_window_events

        checkpoint = (window if isinstance(window, ContextWindowCheckpoint)
                      else ContextWindowCheckpoint.from_dict(window))
        resolved = resolve_window_events(events, checkpoint, archive)
        # 跨窗口 revert 属 Phase 4：`_proj_revert` 从事件 0 重投影，任何
        # 非空目标都会把窗口之前被折叠的事件重新纳入模型视图——窗口化
        # 加载不能静默给出不同字节。全量 revert（target=None）与 reset 只
        # 清空视图，之后的 turn 不依赖折叠历史，可以安全重建。
        empty_after_window = False
        for ev in resolved:
            if int(ev.get("seq") or 0) <= checkpoint.through_seq:
                continue
            kind = str(ev.get("kind") or "")
            if kind in (KIND_BRANCH, KIND_REVERT):
                target = (ev.get("payload") or {}).get("target_event_id")
                if target is not None:
                    raise ContextWindowError(
                        "窗口之后存在非空 revert/branch（跨窗口回滚需要 "
                        "Phase 4 窗口重建；Phase 3b 拒绝静默回读折叠历史）")
                empty_after_window = True
            elif kind == KIND_RESET:
                empty_after_window = True
        new = cls._assemble_from_events(
            system_message, resolved, usage_ledger,
            spec=spec, cleanup=cleanup)
        active = new._window_checkpoint
        if active is not None:
            if active.window_id != checkpoint.window_id:
                raise ContextWindowError(
                    "窗口重建失败：当前投影包含不同的窗口边界"
                    "（事件日志不一致——fail-visible）")
        elif not empty_after_window:
            raise ContextWindowError(
                "窗口重建失败：当前投影不包含指定窗口边界"
                "（缺 reset/revert-all 说明——fail-visible）")
        return new

    @classmethod
    def from_branch(cls, system_message: str, events: list[dict], *,
                    next_seq: int, generation: int = 0,
                    usage_ledger: dict | None = None,
                    spec: SystemPromptSpec | None = None,
                    cleanup: CleanupSettings | None = None,
                    persistent: Sequence[Mapping[str, Any]] = (),
                    ) -> "ContextManager":
        """从**显式回滚分支**事件重建（Phase 4a 跨窗口回滚单源）。

        与 `from_events` 相同的装配/校验；额外把 `_next_seq` 抬到会话全局
        坐标（`next_seq` = 事件日志 `max(seq)+1`），保证分支上的新事件
        （如 `sys_branch`）不会复用日志中已存在的 seq。

        `generation`（PLAN-000455 T1）：同一会话的结构性 Context 替换
        （revert/undo 的 from_branch）必须传旧 Context 已推进后的
        `session_generation`，不得更低；旧 token 仍因 context_id 不同而
        失效。fork 产生的新会话用默认 0。

        `events` 必须由调用方按目标分支显式选取（最近 prior window +
        through..target）；本方法不做窗口补读、不读全量历史。
        `persistent` 是分支继承的持久注入（顺序/id/level/managed_by 原样保留；
        不写事件，只重建模型前缀）——分支不得丢失 `_persistent`（P1-5）。
        """
        if int(generation) < 0:
            raise ValueError("from_branch generation 不能为负")
        new = cls._assemble_from_events(
            system_message, events, usage_ledger,
            spec=spec, cleanup=cleanup)
        new._session_generation = int(generation)
        restore_persistent_entries(new, persistent)
        new._writer.set_next_seq(int(next_seq))
        return new

    @classmethod
    def _assemble_from_events(
            cls, system_message: str, events: list[dict],
            usage_ledger: dict | None, *,
            spec: SystemPromptSpec | None,
            cleanup: CleanupSettings | None) -> "ContextManager":
        """事件列表 → ContextManager（from_events/from_window 共用装配）。"""
        new = cls(system_message, spec=spec, cleanup=cleanup)
        new._writer = TimelineWriter(ConversationLog([
            ConversationEvent.from_dict(e) for e in events
        ]))
        turns = new._project_turns()
        ids = {t.event_id for t in turns if t.event_id}
        new._sent_ids = set(ids)
        new._delivered_ids = set(ids)
        new.import_usage(usage_ledger)
        # B+（B++）：assistant 事件内聚 usage 是权威；checkpoint ledger 仅旧日志兜底。
        from deeparche.core.types import Usage
        for ev in new._writer.events:
            payload = ev.payload or {}
            raw = payload.get("usage")
            if ev.kind != "turn" or not isinstance(raw, Mapping):
                continue
            turn = payload.get("turn") or {}
            if turn.get("role") != "assistant":
                continue
            if any((p or {}).get("type") == "tool_call"
                   for p in (turn.get("parts") or [])):
                continue
            last_raw = payload.get("step_usages")
            last = None
            if isinstance(last_raw, (list, tuple)) and last_raw:
                last = Usage.from_dict(last_raw[-1])
            # 事件未携带 step_usages 时不得用 None 覆盖 checkpoint ledger
            # 已有的 last（无 step_usages 的边界/旧事件——resume 仍需真实
            # 单次 usage 作为种子；事件 total 仍是权威累计口径）。
            prev = new._usage.get(ev.event_id)
            if (last is None and isinstance(prev, Mapping)
                    and prev.get("last") is not None):
                last = prev.get("last")
            _record = {"total": Usage.from_dict(raw), "last": last}
            if "context_window" in payload:
                _record["context_window"] = payload.get("context_window")
            new._usage[ev.event_id] = _record
        for ev in reversed(new._writer.events):
            if ev.kind == "epoch":
                p = _thaw(ev.payload)
                new._epoch = Epoch.create(
                    str(p.get("system") or system_message),
                    p.get("tools") or [])
                break
        # ledger 回填可能重新引入历史条目；窗口存在时立即回到有界集合。
        if new._window_checkpoint is not None:
            new._trim_bounded_caches(new._turns_cache or [])
        return new

    @property
    def events(self) -> tuple[ConversationEvent, ...]:
        return self._writer.events

    @property
    def event_version(self) -> tuple[int, str]:
        """O(1) 事件版本（长度 + 末事件 ID）——转录/投影缓存失效键。"""
        return self._writer.version

    @property
    def context_window(self) -> ContextWindow | None:
        """当前模型窗口（None = 尚未压缩，模型视图仍是全量事件）。

        窗口只由 durable `sys_context_window` 建立；调用本属性会确保投影
        已按当前事件版本刷新（读取不写盘）。
        """
        self._project_turns()
        return self._window

    @property
    def window_boundary_seq(self) -> int | None:
        """当前窗口的 **durable 压缩边界**（`sys_context_window.through_seq`）。

        注意与 `context_window.through_seq` 区分：后者是“当前模型可见事件
        的最大 seq”（随 window 之后追加的 turn 前移）；本属性是压缩事件
        本身的 seq，只在该边界及之后可用当前 Context 直接 apply_revert。
        """
        self._project_turns()
        checkpoint = self._window_checkpoint
        return int(checkpoint.through_seq) if checkpoint is not None else None

    @property
    def usage_floor_seq(self) -> int:
        """压缩 usage 边界：当前窗口 checkpoint 的 through_seq（纯投影）。

        没有 durable compaction window（初始/reset/revert-all）⇒ 0。
        window 之后追加的 assistant 事件 seq 必然 > 本边界；窗口内保留的
        tail/pinned usage 不得作为下一次自动压缩的种子。
        """
        self._project_turns()
        checkpoint = self._window_checkpoint
        return int(checkpoint.through_seq) if checkpoint is not None else 0

    @property
    def system_message(self) -> str:
        return self._system_message

    @property
    def spec(self) -> SystemPromptSpec | None:
        """当前 system 规格（无 spec 的裸 ContextManager 为 None）。"""
        return self._spec

    def apply_system_spec(self, spec: SystemPromptSpec, *,
                          projection=None) -> Epoch:
        """system 唯一变更入口（0.45.8）：更新 spec/渲染 + 新 epoch。

        调用方（产品 transition）可经 `projection` 同步只读投影
        （`Session._bind_system_spec`）——core 不认识 Session 类型。
        """
        if not isinstance(spec, SystemPromptSpec):
            raise TypeError("apply_system_spec 需要 SystemPromptSpec")
        self._spec = spec
        self._system_message = spec.render()
        if projection is not None:
            projection(spec)
        tools = list(self._epoch.tools) if self._epoch is not None else ()
        return self.ensure_epoch(self._system_message, tools)

    @property
    def session_id(self) -> str:
        journal = self.event_journal
        return str(getattr(journal, "session_id", "") or "")

    @property
    def epoch_id(self) -> str:
        return self._epoch.epoch_id if self._epoch is not None else ""

    def ensure_epoch(self, system_prompt: str,
                     tools: list[dict] | tuple[dict, ...]) -> Epoch:
        """确保当前 system/tools 纪元存在；变化时 append EpochEvent。"""
        epoch = Epoch.create(system_prompt, tools)
        if self._epoch is not None and self._epoch.epoch_id == epoch.epoch_id:
            return self._epoch
        self._writer.append("epoch", {
            "epoch_id": epoch.epoch_id,
            "system": epoch.system_prompt,
            "tools": list(epoch.tools),
        })
        self._epoch = epoch
        return epoch

    def build_request(self, *, epoch: Epoch | None = None,
                      mark_sent: bool = True) -> RequestView:
        """R1 唯一请求投影：system/tools/messages 同源。

        active cleanup rules 只作用于本投影的 **copy**；`turns` / EventLog
        原始内容不变（PLAN-000073 §8）。
        """
        self._raise_if_degraded()
        views = self._scan_batches()
        if any(v.state != "closed" for v in views):
            raise ToolBatchError(
                "存在未闭合/损坏的工具批次；先 close_turn() 或 "
                "recover_interrupted_turn()")
        epoch = epoch or self._epoch
        if epoch is None:
            epoch = Epoch.create(self._system_message, ())
        turns = self._request_turns()
        view = RequestProjector.project(
            epoch.system_prompt, list(epoch.tools), turns,
            epoch_id=epoch.epoch_id)
        if mark_sent:
            with self._meta_lock:
                self._sent_ids = {t.event_id for t in turns if t.event_id}
        return view

    # ------------------------------------------------------------------
    # 请求投影历史清理（PLAN-000073）
    # ------------------------------------------------------------------
    @property
    def cleanup_settings(self) -> CleanupSettings:
        return self._cleanup

    def _active_cleanup_plans(self) -> list[CleanupPlan]:
        """EventLog 派生的 active plans。

        性能：正常 turn 追加时只扫**新增事件**判断是否含 cleanup/reset/revert；
        无相关事件则复用缓存，避免长会话中每次 build_request 全量重放。
        """
        events = self._writer.events
        if (self._cleanup_plans_cache is not None
                and len(events) == self._cleanup_plans_scanned
                and (not events
                     or str(events[-1].event_id) == self._cleanup_plans_tail)):
            return list(self._cleanup_plans_cache)
        rebuild = (
            self._cleanup_plans_cache is None
            or len(events) < self._cleanup_plans_scanned
            or (self._cleanup_plans_scanned > 0
                and self._cleanup_plans_scanned <= len(events)
                and str(events[self._cleanup_plans_scanned - 1].event_id)
                != self._cleanup_plans_tail)
        )
        if not rebuild:
            new = events[self._cleanup_plans_scanned:]
            rebuild = any(
                ev.kind in (KIND_CLEANUP, KIND_CLEANUP_RESTORE,
                            KIND_RESET, KIND_REVERT, KIND_BRANCH)
                for ev in new
            )
        if rebuild:
            self._cleanup_plans_cache = active_plans_from_events(events)
        self._cleanup_plans_scanned = len(events)
        self._cleanup_plans_tail = (
            str(events[-1].event_id) if events else "")
        return list(self._cleanup_plans_cache or [])

    def _request_view_with_plans(self, plans: list[CleanupPlan]) -> RequestView:
        epoch = self._epoch
        if epoch is None:
            epoch = Epoch.create(self._system_message, ())
        turns = self._project_turns()
        if plans:
            turns = apply_cleanup_overlay(turns, plans)
        return RequestProjector.project(
            epoch.system_prompt, list(epoch.tools), turns,
            epoch_id=epoch.epoch_id)

    def _request_turns(self) -> list[Turn]:
        """请求投影用 turns（enabled=false = 总开关关闭，不应用 overlay）。

        active plans 仍持久化（status 可见 / restore 可撤销）；重新启用后
        由于事件仍在，overlay 会恢复生效。
        """
        turns = self._project_turns()
        if not self._cleanup.enabled:
            return turns
        plans = self._active_cleanup_plans()
        if not plans:
            return turns
        return apply_cleanup_overlay(turns, plans)

    def _user_turn_indices(self, turns: list[Turn]) -> list[int]:
        """用户回合起点（排除 notice / compaction summary 轮）。"""
        notice_ids = {
            ev.event_id for ev in self._writer.events
            if ev.kind == KIND_NOTICE
        }
        return [
            i for i, turn in enumerate(turns)
            if turn.role == "user"
            and turn.kind != COMPACTION_KIND
            and (not turn.event_id or turn.event_id not in notice_ids)
        ]

    def cleanup_plan(self, *, categories: Sequence[str], scope: str,
                     older_than_turns: int = 0, reason: str = "manual",
                     before_bytes: int | None = None) -> CleanupPlan:
        """计算清理计划（**不写事件**；preview / 413 预判共用）。"""
        if not self._cleanup.enabled:
            raise ValueError(
                "cleanup disabled（[context.cleanup].enabled=false）")
        if isinstance(categories, str):
            categories = (categories,)
        cats = tuple(dict.fromkeys(str(c) for c in categories if str(c)))
        turns = self._project_turns()
        user_indices = self._user_turn_indices(turns)
        active = self._active_cleanup_plans()
        existing = {
            target_key(target)
            for plan in active for target in plan.targets
        }
        targets = self._cleanup_service.plan(
            turns=turns,
            delivered_ids=set(self._delivered_ids),
            user_turn_indices=user_indices,
            existing_targets=existing,
            categories=cats,
            scope=scope,
            older_than_turns=older_than_turns,
            reason=reason,
        )
        op_id = make_op_id()
        rule = CleanupRule(
            op_id=op_id,
            categories=cats,
            scope=scope,
            older_than_turns=int(older_than_turns),
            reason=reason,
            created_at=time.time(),
        )
        plan = CleanupPlan(
            op_id=op_id,
            rule=rule,
            targets=targets,
            before_bytes=0,
            after_bytes=0,
            placeholders={
                target_key(target): target.placeholder
                for target in targets
            },
            cache_cold=bool(targets),
            note=f"{reason}: {len(targets)} targets",
        )
        if targets:
            plan.before_bytes = int(
                before_bytes if before_bytes is not None
                else measure_serialized_payload_bytes(
                    self.build_request(mark_sent=False)))
            after_plans = list(active)
            after_plans.append(plan)
            plan.after_bytes = measure_serialized_payload_bytes(
                self._request_view_with_plans(after_plans))
        else:
            plan.before_bytes = int(
                before_bytes if before_bytes is not None
                else measure_serialized_payload_bytes(
                    self.build_request(mark_sent=False)))
            plan.after_bytes = plan.before_bytes
        return plan

    def apply_cleanup_plan(self, plan: CleanupPlan) -> CleanupPlan:
        """落 `sys_context_cleanup`（durable）；下一次 build_request 生效。"""
        if not plan.targets:
            return plan
        self.append_control(
            KIND_CLEANUP, plan_event_payload(plan), critical=True)
        return plan

    def cleanup_apply(self, *, categories: Sequence[str], scope: str,
                      older_than_turns: int = 0,
                      reason: str = "manual") -> CleanupPlan:
        plan = self.cleanup_plan(
            categories=categories, scope=scope,
            older_than_turns=older_than_turns, reason=reason)
        return self.apply_cleanup_plan(plan)

    def cleanup_restore(self, op_id: str) -> CleanupPlan:
        """撤销一个 active cleanup op（落 `sys_context_restore`）。"""
        target = str(op_id or "").strip()
        if not target:
            raise ValueError("restore 需要 op-id")
        hit = next((p for p in self._active_cleanup_plans()
                    if p.op_id == target), None)
        if hit is None:
            raise ValueError(f"未找到 active cleanup op：{target}")
        self.append_control(
            KIND_CLEANUP_RESTORE, restore_event_payload(target),
            critical=True)
        return hit

    def cleanup_status(self) -> dict[str, Any]:
        plans = self._active_cleanup_plans()
        return {
            "enabled": bool(self._cleanup.enabled),
            "manual_categories": list(self._cleanup.manual_categories),
            "auto_mode": self._cleanup.auto_mode,
            "auto_categories": list(self._cleanup.auto_categories),
            "auto_older_than_turns": self._cleanup.auto_older_than_turns,
            "active": [cleanup_plan_summary(plan) for plan in plans],
        }

    def maybe_auto_cleanup_older_than_turns(self) -> CleanupPlan | None:
        """回合边界（`older_than_turns` 自动模式）——每用户回合最多一次。"""
        if (not self._cleanup.enabled
                or self._cleanup.auto_mode != "older_than_turns"
                or not self._cleanup.auto_categories):
            return None
        plan = self.cleanup_plan(
            categories=self._cleanup.auto_categories,
            scope="older_than_turns",
            older_than_turns=self._cleanup.auto_older_than_turns,
            reason="auto",
        )
        if not plan.targets:
            return None
        self.apply_cleanup_plan(plan)
        return plan

    def cleanup_plan_on_413(self, before_bytes: int) -> CleanupPlan | None:
        """413 后的历史清理计划（不写事件；调用方按字节进展决定是否 apply）。"""
        if (not self._cleanup.enabled
                or self._cleanup.auto_mode != "on_413"
                or not self._cleanup.auto_categories):
            return None
        return self.cleanup_plan(
            categories=self._cleanup.auto_categories,
            scope="before_current",
            reason="on_413",
            before_bytes=before_bytes,
        )

    def cleanup_on_413_enabled(self) -> bool:
        return (self._cleanup.enabled
                and self._cleanup.auto_mode == "on_413"
                and bool(self._cleanup.auto_categories))

    def set_last_usage(self, usage: Any, last_call: Any = None) -> None:
        """按 assistant event_id 记 UsageLedger（不写 EventLog/不碰 turns）。"""
        with self._meta_lock:
            for ev in reversed(self._writer.events):
                turn = ev.payload.get("turn") or {}
                if ev.kind == "turn" and turn.get("role") == "assistant":
                    self._usage[ev.event_id] = {
                        "total": usage, "last": last_call,
                    }
                    return

    def latest_usage(self) -> Any:
        """UsageLedger 的最近一轮**累计** usage（成本展示用）。"""
        with self._meta_lock:
            for turn in reversed(self._project_turns()):
                rec = self._usage.get(str(turn.event_id or ""))
                if rec and rec.get("total") is not None:
                    return rec["total"]
        return None

    def latest_request_usage(self) -> Any:
        """UsageLedger 的最近一次**请求** usage（压缩种子唯一来源）。

        多工具轮中 `total` 是本轮所有 API 调用的累计；压缩判定需要的是
        最后一次请求的 input（与 live 路径的 `event.usage.input_tokens`
        同口径）。旧 ledger 无 `last` 时只尝试 `step_usages[-1]`；两者都
        没有则返回 None——绝不能把 total 当上下文占用。

        边界（PLAN-000466）：只接受**当前活动视图**中 seq > 当前窗口
        `through_seq` 的 assistant usage。压缩前保留的 tail assistant 旧
        usage（seq ≤ 边界）不得作为压缩后新窗口的自动决策种子；无新
        usage 时返回 None（不猜）。无窗口时边界为 0，行为与原先一致。
        """
        turns = self._project_turns()
        checkpoint = self._window_checkpoint
        floor = int(checkpoint.through_seq) if checkpoint is not None else 0
        seq_by_id = ({ev.event_id: int(ev.seq) for ev in self._writer.events}
                     if floor > 0 else {})
        with self._meta_lock:
            for turn in reversed(turns):
                if turn.role != "assistant":
                    continue
                eid = str(turn.event_id or "")
                if floor > 0 and seq_by_id.get(eid, 0) <= floor:
                    continue
                rec = self._usage.get(eid)
                if not rec:
                    continue
                last = rec.get("last")
                if last is not None:
                    return last
                steps = rec.get("step_usages")
                if isinstance(steps, list) and steps:
                    return steps[-1]
                return None
        return None

    def usage_records(self) -> dict[str, dict[str, Any]]:
        with self._meta_lock:
            return {k: dict(v) for k, v in self._usage.items()}

    def export_usage(self) -> dict[str, dict[str, Any]]:
        with self._meta_lock:
            out: dict[str, dict[str, Any]] = {}
            for eid, rec in self._usage.items():
                total = rec.get("total")
                last = rec.get("last")
                if total is None:
                    continue
                item: dict[str, Any] = {"total": total.to_dict()}
                if last is not None:
                    item["last"] = last.to_dict()
                if "context_window" in rec:
                    item["context_window"] = rec.get("context_window")
                steps = rec.get("step_usages")
                if isinstance(steps, list) and steps:
                    item["step_usages"] = [
                        s.to_dict() if hasattr(s, "to_dict") else s
                        for s in steps
                    ]
                out[eid] = item
            return out

    def import_usage(self, data: dict | None) -> None:
        if not data:
            return
        from deeparche.core.types import Usage
        with self._meta_lock:
            self._usage.clear()
            for eid, rec in data.items():
                if not isinstance(rec, dict):
                    continue
                total = rec.get("total")
                last = rec.get("last")
                steps_raw = rec.get("step_usages")
                steps = None
                if isinstance(steps_raw, list):
                    steps = [
                        Usage.from_dict(s) for s in steps_raw if s
                    ] or None
                record = {
                    "total": Usage.from_dict(total) if total else None,
                    "last": Usage.from_dict(last) if last else None,
                    "step_usages": steps,
                }
                if "context_window" in rec:
                    record["context_window"] = rec.get("context_window")
                self._usage[str(eid)] = record
        # 窗口已建立时，导入历史 ledger 不得重新引入窗口外条目。
        if self._window_checkpoint is not None and self._turns_cache:
            self._trim_bounded_caches(self._turns_cache)

    def set_assistant_text(self, text: str) -> None:
        """append-only 文本修订（EnvDetailsFilter；不原地改 Turn/payload）。"""
        target = None
        for ev in reversed(self._writer.events):
            turn = ev.payload.get("turn") or {}
            if ev.kind == "turn" and turn.get("role") == "assistant":
                target = ev.event_id
                break
        if target is None:
            return
        projected = self.turns
        if projected and projected[-1].role == "assistant" and projected[-1].text == text:
            return
        self._writer.append("text_revision", {
            "target_event_id": target, "text": text,
        })

    def inject(self, text: str, *, kind: str = "injected") -> str:
        """一次性通知 = NoticeEvent；工具批次未闭合时先排队（R4）。"""
        _kind = str(kind or "injected")
        if _has_unresolved_tool_batch(self._project_turns()):
            with self._meta_lock:
                self._pending_notices.append((str(text), _kind))
            return ""
        ev = self._writer.append(KIND_NOTICE, {
            "text": str(text), "anchor": None, "kind": _kind,
        })
        return ev.event_id

    def flush_pending_notices(self) -> list[ConversationEvent]:
        """工具批次结束后追加排队 notice（绝对不在批次中间 append）。"""
        with self._meta_lock:
            pending = list(self._pending_notices)
            self._pending_notices.clear()
        return [self._writer.append(KIND_NOTICE, {
            "text": text, "anchor": None, "kind": kind,
        }) for text, kind in pending]

    def pending_notice_events(
            self, messages_log: list[dict] | None = None,
    ) -> list[ConversationEvent]:
        """尚未写入展示流的 notice（以展示流 event_id 去重——无影子集合）。"""
        persisted = {
            str(m.get("event_id")) for m in (messages_log or [])
            if isinstance(m, dict) and m.get("event_id")
        }
        with self._meta_lock:
            return [e for e in self._writer.events
                    if e.kind == KIND_NOTICE and e.event_id not in persisted]

    def inject_persistent(self, text: str, level: str = "user",
                          *, managed_by: str = "",
                          entry_id: str | None = None) -> str:
        """注入持久化条目；`managed_by` 标记投影 owner（如 `goal:<id>`）。

        从 checkpoint/branch 恢复时传 `entry_id`：合法 id 原样复用，缺失/损坏
        才重新生成（D1：id 跨 resume 稳定）。旧 checkpoint 无 `managed_by`
        键 ⇒ 按 unmanaged 读取（`entry.get`），不做迁移。
        """
        eid = (entry_id if _is_persistent_id(entry_id)
               else uuid.uuid4().hex[:_PERSISTENT_ID_LEN])
        entry = {"id": eid, "level": level, "text": text}
        owner = str(managed_by or "")
        if owner:
            entry["managed_by"] = owner
        self._persistent.append(entry)
        return eid

    def remove_persistent(self, predicate) -> int:
        before = len(self._persistent)
        self._persistent = [
            p for p in self._persistent if not predicate(p["text"])]
        return before - len(self._persistent)

    def update_persistent(self, entry_id: str, text: str) -> bool:
        """原地更新（保 id/顺序——0.45.8 /persistent set 单源）。"""
        for p in self._persistent:
            if p["id"] == entry_id:
                p["text"] = str(text)
                return True
        return False

    def remove_persistent_id(self, entry_id: str) -> bool:
        before = len(self._persistent)
        self._persistent = [p for p in self._persistent
                            if p["id"] != entry_id]
        return len(self._persistent) < before

    def list_persistent(self) -> list[dict]:
        return [dict(p) for p in self._persistent]

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def add_user(self, content: str,
                 media_parts: list[Part] | None = None, *,
                 critical: bool | None = None) -> ConversationEvent:
        # S3 边界不变量：尾部 open -> 先闭合再追加 user；已插队 -> 拒绝
        # （必须显式 recovery——绝不在 user 之后补 tool 结果）。
        self._raise_if_degraded()
        views = self._scan_batches()
        if any(v.state == "corrupt" for v in views):
            raise RecoveryRequired(
                "存在损坏工具批次；先 recover_interrupted_turn()")
        if views and views[-1].state == "open":
            self.close_turn("new user turn", status="aborted")
        parts: list[Part] = []
        if self._persistent:
            prefix = "\n\n".join(p["text"] for p in self._persistent)
            content = f"{prefix}\n\n{content}"
        parts.append(Part(type="text", text=content))
        if media_parts:
            parts.extend(media_parts)
        return self._append_turn(Turn(role="user", parts=parts),
                                 critical=critical)

    def add_assistant(self, turn: Turn, *,
                      critical: bool | None = None,
                      usage: Any = None,
                      step_usages: list | None = None,
                      step_pricing: list | None = None,
                      step_reported_cost: list | None = None,
                      context_window: int | None = None) -> ConversationEvent:
        self._raise_if_degraded()
        views = self._scan_batches()
        if any(v.state == "corrupt" for v in views):
            raise RecoveryRequired(
                "存在损坏工具批次；先 recover_interrupted_turn()")
        if views and views[-1].state == "open":
            if any(p.type == "tool_call" for p in turn.parts):
                raise ToolBatchError(
                    "不允许嵌套工具批次：上一批结果尚未全部落盘")
            raise ToolBatchError(
                "工具批次未闭合，禁止插入 assistant 消息")
        if any(p.type == "tool_call" for p in turn.parts):
            self._turn_tool_calls += sum(
                1 for p in turn.parts if p.type == "tool_call")
        extra = None
        if usage is not None:
            # 有 usage 时字段必须存在（None/0 = 显式未知）；UI/审计旁路字段，
            # 不进入模型消息。
            extra = {"usage": usage.to_dict(),
                     "context_window": context_window}
            if step_usages:
                extra["step_usages"] = [u.to_dict() for u in step_usages]
            if step_pricing:
                extra["step_pricing"] = list(step_pricing)
            if step_reported_cost and any(
                    v is not None for v in step_reported_cost):
                extra["step_reported_cost"] = list(step_reported_cost)
        ev = self._append_turn(turn, critical=critical, extra=extra)
        # 事件即成本事实；ledger 是投影。中间 assistant（带 tool_calls）不记
        # ledger 行——其 usage 已含在终态 total 内，避免 UI 重复计费。
        if usage is not None and not any(
                p.type == "tool_call" for p in turn.parts):
            with self._meta_lock:
                record = {
                    "total": usage,
                    "last": (step_usages[-1] if step_usages else usage),
                    "context_window": context_window,
                }
                if step_usages:
                    record["step_usages"] = list(step_usages)
                self._usage[ev.event_id] = record
        return ev

    def _raise_if_degraded(self) -> None:
        if self._degraded is not None:
            raise ToolBatchError(f"上下文已降级：{self._degraded}")

    def mark_degraded(self, reason: str) -> None:
        """标记上下文 degraded（下一次 add_user/build_request 明确失败）。"""
        self._degraded = str(reason or "degraded")

    def append_provider_error(self, payload: dict):
        """durable 写 sys_provider_error；失败 ⇒ degraded + 原异常上抛。"""
        try:
            return self.append_control(
                KIND_PROVIDER_ERROR, payload, critical=True)
        except Exception as exc:  # noqa: BLE001 —— 写入失败必须 fail-closed
            self.mark_degraded(
                f"provider error durable write failed: {exc}")
            raise

    def append_session_state(self, status: str, reason: str = "",
                             turn_id: str | None = None):
        """durable 会话状态（busy/idle/interrupted/retrying；不进 messages）。

        写入失败 ⇒ degraded + 原异常上抛（状态不是可丢失的 best-effort 元数据）。
        """
        try:
            return self.append_control(KIND_SESSION_STATE, {
                "status": str(status),
                "session_id": self.session_id,
                "reason": str(reason or ""),
                "turn_id": (str(turn_id) if turn_id else None),
            }, critical=True)
        except Exception as exc:  # noqa: BLE001 —— fail-closed
            self.mark_degraded(f"session state write failed: {exc}")
            raise

    def _late_tool_result(self, tool_call_id: str, name: str,
                          batch: ToolBatch | None) -> None:
        """已 closed/未知批次的迟到结果：只记控制事件，不产生孤儿 tool。"""
        payload = {
            "tool_call_id": str(tool_call_id),
            "tool_name": str(name or ""),
            "batch_state": (batch.state if batch is not None else "none"),
            "reason": "late_or_unknown_tool_result",
        }
        try:
            self.append_control(KIND_TOOL_LATE, payload)
        except Exception as exc:  # noqa: BLE001 —— 写失败必须 fail-closed
            self._degraded = f"sys_tool_late write failed: {exc}"
            raise ToolBatchError(self._degraded) from exc
        warnings.warn(
            f"[tool-pairing] 迟到/未知 tool_result 已拒绝落 turn："
            f"{tool_call_id}（{payload['batch_state']}）", RuntimeWarning)

    def add_tool_result(self, tool_call_id: str, name: str, content: str,
                        media_parts: list[Part] | None = None,
                        error_code: str | None = None, *,
                        critical: bool | None = None) -> None:
        self._raise_if_degraded()
        views = self._scan_batches()
        if any(v.state == "corrupt" for v in views):
            raise RecoveryRequired(
                "存在损坏工具批次；先 recover_interrupted_turn()")
        tail = views[-1] if views else None
        open_ok = (tail is not None and tail.state == "open"
                   and tool_call_id in tail.call_ids
                   and tool_call_id not in tail.result_ids)
        if not open_ok:
            self._late_tool_result(tool_call_id, name, self.active_batch)
            return
        parts = [Part(type="tool_result", tool_call_id=tool_call_id,
                      tool_name=name, tool_result=content,
                      error_code=(error_code or None))]
        if media_parts:
            parts.extend(media_parts)
        if critical is None:
            # D1 关闭（默认）⇒ None 走 kind 策略（turn critical）；
            # D1 开启 ⇒ 仅 tool role 显式非 critical，user/assistant 不受影响。
            critical = None if _TURN_TOOL_CRITICAL else False
        self._append_turn(Turn(role="tool", parts=parts), critical=critical)
        self._turn_tool_results += 1
        # R4：最后一条 tool 响应落地 = 批次闭合 ⇒ 此刻才允许 notice 落事件。
        if not _has_unresolved_tool_batch(self._project_turns()):
            self.flush_pending_notices()

    def _scan_batches(self) -> list[BatchView]:
        """按事件版本缓存 `scan_tool_batches`（单扫描器的 O(1) 热路径）。"""
        key = self._writer.version
        if self._batch_cache is not None and self._batch_cache[0] == key:
            return self._batch_cache[1]
        views = scan_tool_batches(self._project_turns())
        self._batch_cache = (key, views)
        return views

    @property
    def active_batch(self) -> ToolBatch | None:
        """最后一个 non-closed 批次（open/corrupt；全 closed ⇒ None）。"""
        turns = self._project_turns()
        views = self._scan_batches()
        view = None
        for candidate in reversed(views):
            if candidate.state != "closed":
                view = candidate
                break
        if view is None:
            return None
        return ToolBatch(
            anchor_event_id=str(turns[view.anchor].event_id or ""),
            calls=view.calls, results=view.result_ids, state=view.state)

    def close_batch(self, reason: str = "turn closed") -> list[str]:
        """闭合当前 open 批次；幂等；插队历史抛 RecoveryRequired。"""
        self._raise_if_degraded()
        views = self._scan_batches()
        if any(v.state == "corrupt" for v in views):
            raise RecoveryRequired(
                "存在损坏工具批次；先 recover_interrupted_turn()")
        if not views or views[-1].state != "open":
            return []
        batch = views[-1]
        missing = [(cid, name) for cid, name in batch.calls
                   if cid not in batch.result_ids]
        if not missing:
            return []
        turns = [Turn(role="tool", parts=[Part(
            type="tool_result", tool_call_id=cid, tool_name=name,
            tool_result=TOOL_ABORTED_TEXT,
            error_code=TOOL_CANCELLED)]) for cid, name in missing]
        # S4：所有 synthetic 结果一次提交（失败 ⇒ 全部未提交，degraded）
        self._append_turns_atomic(turns, critical=True)
        if not _has_unresolved_tool_batch(self._project_turns()):
            self.flush_pending_notices()
        return [cid for cid, _ in missing]

    _TURN_STATUSES = frozenset({
        "completed", "cancelled", "aborted", "recovered", "failed",
    })

    def begin_turn(self, turn_id: str) -> None:
        """开始一回合的终态簿记（工具计数；token 由 AgentLoop 持有）。"""
        self._open_turn_id = str(turn_id or "")
        self._turn_tool_calls = 0
        self._turn_tool_results = 0

    def close_turn(self, reason: str = "turn ended",
                   status: str = "completed", *,
                   turn_id: str | None = None) -> list[str]:
        """回合终止唯一入口（synthetic results + sys_turn_end 单事务）。"""
        if status not in self._TURN_STATUSES:
            raise ValueError(f"非法 turn status: {status!r}")
        # degraded 仍尝试写终态（provider 写失败 → 本回合 turn_end=failed），
        # 但 close 再次失败时保持 degraded；下一次 add_user/build 明确失败。
        try:
            views = self._scan_batches()
            if any(v.state == "corrupt" for v in views):
                raise RecoveryRequired(
                    "存在损坏工具批次；先 recover_interrupted_turn()")
            tid = str(turn_id or self._open_turn_id or "")
            sealed: list[str] = []
            synthetic: list[Turn] = []
            if views and views[-1].state == "open":
                tail = views[-1]
                for cid, name in tail.calls:
                    if cid in tail.result_ids:
                        continue
                    sealed.append(cid)
                    synthetic.append(Turn(role="tool", parts=[Part(
                        type="tool_result", tool_call_id=cid, tool_name=name,
                        tool_result=TOOL_ABORTED_TEXT,
                        error_code=TOOL_CANCELLED)]))
            items: list[tuple[str, dict]] = [
                ("turn", {"turn": t.to_dict()}) for t in synthetic
            ]
            if tid:
                items.append((KIND_TURN_END, {
                    "turn_id": tid,
                    "status": status,
                    "reason": str(reason),
                    "tool_calls": int(self._turn_tool_calls),
                    "tool_results": int(self._turn_tool_results),
                }))
            if not items:
                return []
            events = self._writer.append_many(items, critical=True)
            for turn, event in zip(synthetic, events[:len(synthetic)]):
                turn.event_id = event.event_id
            if tid and self._open_turn_id == tid:
                self._open_turn_id = None
                self._turn_tool_calls = 0
                self._turn_tool_results = 0
            if not _has_unresolved_tool_batch(self._project_turns()):
                self.flush_pending_notices()
            return sealed
        except Exception as exc:  # noqa: BLE001 —— 失败必须可见且 fail-closed
            self._degraded = f"{reason}: {type(exc).__name__}: {exc}"
            raise

    def recover_interrupted_turn(self) -> list[dict]:
        """显式恢复：尾部 open 补写；已插队历史 reset 到修正时间线。

        只能在 resume/load 的显式恢复点调用——不得作为投影修复。
        Returns:
            审计报告列表（无问题 ⇒ []）。
        """
        turns = self._project_turns()
        views = self._scan_batches()
        invalid = [v for v in views if v.state != "closed"]
        claimed: set[int] = set()
        for v in views:
            claimed.update(j for j, _ in v.results)
            claimed.update(j for j, _ in v.unknown)
        orphans = [i for i, t in enumerate(turns)
                   if t.role == "tool" and i not in claimed]
        if not invalid and not orphans:
            self.last_recovery = []
            return []
        if (len(invalid) == 1 and invalid[0].state == "open"
                and not orphans):
            try:
                ids = self.close_turn(
                    "crash", status="recovered",
                    turn_id=f"recover-{turns[invalid[0].anchor].event_id or 'tail'}")
            except Exception as exc:  # noqa: BLE001
                if self._degraded is None:
                    self._degraded = (
                        f"resume close failed: {type(exc).__name__}: {exc}")
                raise
            reports = [{"action": "closed", "tool_call_id": cid}
                       for cid in ids]
            self.last_recovery = reports
            return reports

        by_anchor = {v.anchor: v for v in views}
        corrected: list[Turn] = []
        reports: list[dict] = []
        # first-wins：跨批次也只保留同一 call_id 的第一条结果
        seen_results: set[str] = set()
        for i, turn in enumerate(turns):
            if i in claimed:
                continue
            view = by_anchor.get(i)
            if view is None:
                if turn.role == "tool":
                    reports.append({
                        "action": "dropped_orphan_turn",
                        "turn_index": i,
                    })
                    continue
                corrected.append(turn)
                continue
            corrected.append(turn)
            present: set[str] = set()
            known_calls = set(view.call_ids)
            result_indices = sorted({idx for idx, _ in view.results})
            for j in result_indices:
                src = turns[j]
                unique_parts: list[Part] = []
                dropped_unknown: list[str] = []
                dropped_dup: list[str] = []
                kept_result = False
                for part in src.parts:
                    if part.type == "tool_result" and part.tool_call_id:
                        cid = str(part.tool_call_id)
                        # unknown 判断先于 duplicate；不进入 seen/present。
                        if cid not in known_calls:
                            dropped_unknown.append(cid)
                            continue
                        if cid in seen_results:
                            dropped_dup.append(cid)
                            continue
                        seen_results.add(cid)
                        present.add(cid)
                        kept_result = True
                    unique_parts.append(part)
                if unique_parts and kept_result:
                    corrected.append(Turn(
                        role=src.role, parts=unique_parts, kind=src.kind))
                if dropped_unknown:
                    reports.append({
                        "action": "dropped_unknown_result",
                        "turn_index": j,
                        "tool_call_ids": dropped_unknown,
                    })
                if dropped_dup:
                    reports.append({
                        "action": "dropped_duplicate_result",
                        "turn_index": j,
                        "tool_call_ids": dropped_dup,
                    })
                if j in view.late and kept_result:
                    reports.append({
                        "action": "moved_late_result",
                        "turn_index": j,
                    })
            # unknown-only tool turns（该 turn 没有任何已知 part，不在 results）
            for j, cid in view.unknown:
                if j in result_indices:
                    continue
                reports.append({
                    "action": "dropped_unknown_result",
                    "turn_index": j,
                    "tool_call_ids": [cid],
                })
            for cid, name in view.calls:
                if cid in present:
                    continue
                corrected.append(Turn(role="tool", parts=[Part(
                    type="tool_result", tool_call_id=cid, tool_name=name,
                    tool_result=TOOL_ABORTED_TEXT,
                    error_code=TOOL_CANCELLED)]))
                reports.append({
                    "action": "synthetic", "tool_call_id": cid,
                    "tool_name": name,
                })
        # S3：去重/剔除后仍非法 ⇒ degraded + 抛出（不得返回 [] 假装成功）
        check_views = scan_tool_batches(corrected)
        if any(v.state != "closed" for v in check_views):
            self._degraded = "resume recovery produced a non-closed batch"
            raise ToolBatchError(self._degraded)
        check_claimed: set[int] = set()
        for v in check_views:
            check_claimed.update(j for j, _ in v.results)
            check_claimed.update(j for j, _ in v.unknown)
        if any(t.role == "tool" and i not in check_claimed
               for i, t in enumerate(corrected)):
            self._degraded = "resume recovery produced an orphan tool turn"
            raise ToolBatchError(self._degraded)
        # usage/sent 契约：reset 会清空这些簿记，必须在报告里显式说明
        usage_n = len(self._usage)
        sent_n = len(self._sent_ids)
        delivered_n = len(self._delivered_ids)
        try:
            self.reset_with_turns(corrected, terminal={
                "turn_id": ("recover-" + (
                    str(turns[views[0].anchor].event_id or "reset")
                    if views else "orphan")),
                "status": "recovered",
                "reason": "crash",
                "tool_calls": sum(len(v.calls) for v in views),
                "tool_results": sum(len(v.results) for v in views),
            })
        except Exception as exc:  # noqa: BLE001 —— 恢复失败不得静默
            self._degraded = (
                f"resume reset failed: {type(exc).__name__}: {exc}")
            raise
        reports.append({
            "action": "usage_reset",
            "usage_entries": usage_n,
            "sent_reset": sent_n,
            "delivered_reset": delivered_n,
        })
        self._degraded = None
        self.last_recovery = reports
        return reports

    def append_control(self, kind: str, payload: dict, *,
                       critical: bool | None = None,
                       background_token: BackgroundOperationToken | None = None
                       ) -> ConversationEvent:
        """控制/通知事件唯一入口（`sys_` 前缀；不进 turns/模型字节）。

        `background_token`（PLAN-000455 T1）存在时，在同一 TimelineWriter
        序列化域内校验 token 再 append：无效/过期/外部 Context ⇒
        `SessionWriteFenced`（不写事件/journal、不推进 seq）；有效 ⇒ 正常
        append，并由 core 顶层写入 `background_sidecall`/`background_owner`。
        token 为 None 时保持既有前台写入语义（不推断 background）。
        """
        if not isinstance(kind, str) or not kind.startswith("sys_"):
            raise ValueError(
                f"控制事件 kind 必须以 'sys_' 开头：{kind!r}")
        if payload and ("background_sidecall" in payload
                        or "background_owner" in payload):
            raise ValueError(
                "background_sidecall/background_owner 仅由 core 按有效 "
                "BackgroundOperationToken 写入，调用方不得伪造")
        if background_token is None:
            return self._writer.append(kind, payload, critical=critical)
        with self._writer.transaction():
            marked = self._fenced_background_payload(payload, background_token)
            return self._writer.append(kind, marked, critical=critical)

    def append_request_intent(self, messages: list[dict], tools: list | None, *,
                              model: str, step_index: int = 0,
                              generation: dict | None = None,
                              messages_digest: str | None = None,
                              call_id: str | None = None,
                              background_token: BackgroundOperationToken | None = None
                              ) -> dict:
        """写 `sys_request`（发送前 durable；主循环/side call 共用语义）。

        `messages_digest` 可由主循环增量计算；side call 省略时现场全量。
        `background_token` 只用于生命周期可能超出回合的后台派生 sidecall
        （主循环不传；PLAN-000455 T2 接线）。
        """
        tools_list = list(tools or [])
        gen = dict(generation or {})
        mdig = messages_digest or _request_sha(messages)
        payload = {
            "call_id": call_id or f"req-{uuid.uuid4().hex[:16]}",
            "request_digest": _request_sha({
                "messages_digest": mdig,
                "tools": tools_list,
                "generation": gen,
                "serializer_epoch": SERIALIZER_EPOCH,
                "epoch_id": self.epoch_id,
            }),
            "serializer_epoch": SERIALIZER_EPOCH,
            "prompt_hash": _request_sha(self.system_message or ""),
            "config_hash": _request_sha(gen),
            "tools_digest": _request_sha(tools_list),
            "model": str(model or ""),
            "step_index": int(step_index),
            "message_count": len(messages),
            "tool_count": len(tools_list),
            "epoch_id": self.epoch_id,
        }
        self.append_control("sys_request", payload, critical=True,
                            background_token=background_token)
        return payload

    def append_model_result(self, *, request_id: str, name: str,
                            model: str = "", provider: str = "",
                            usage: Any = None,
                            step_usages: list | None = None,
                            cost_line: dict | None = None,
                            background_token: BackgroundOperationToken | None = None
                            ) -> ConversationEvent:
        """side-call 结果事实（`sys_model_result`；模型不可见）。"""
        payload = {
            "request_id": str(request_id or ""),
            "name": str(name or ""),
            "model": str(model or ""),
            "provider": str(provider or ""),
            "usage": usage.to_dict() if usage is not None else None,
            "step_usages": [u.to_dict() for u in (step_usages or [])],
            "cost_line": dict(cost_line) if cost_line else None,
        }
        return self.append_control("sys_model_result", payload,
                                   critical=True,
                                   background_token=background_token)

    def _append_turns_atomic(self, turns: list[Turn], *,
                             critical: bool | None = True
                             ) -> list[ConversationEvent]:
        """一批 turn 作为单一逻辑事务提交（close/recover 专用）。"""
        if not turns:
            return []
        items = [("turn", {"turn": t.to_dict()}) for t in turns]
        events = self._writer.append_many(items, critical=critical)
        for turn, event in zip(turns, events):
            turn.event_id = event.event_id
        return events

    def _append_turn(self, turn: Turn, *,
                     critical: bool | None = None,
                     extra: dict | None = None) -> ConversationEvent:
        payload = {"turn": turn.to_dict()}
        if extra:
            payload.update(extra)
        ev = self._writer.append("turn", payload, critical=critical)
        turn.event_id = ev.event_id
        return ev

    def reset_with_turns(self, turns: list[Turn], *,
                         terminal: dict | None = None) -> None:
        """显式 reset：ResetEvent + 修正 turn 列表（+ 可选终态）单事务提交。"""
        items: list[tuple[str, dict]] = [(KIND_RESET, {})]
        items.extend(("turn", {"turn": t.to_dict()}) for t in turns)
        if terminal is not None:
            items.append((KIND_TURN_END, dict(terminal)))
        events = self._writer.append_many(items, critical=True)
        for turn, event in zip(turns, events[1:]):
            turn.event_id = event.event_id
        with self._meta_lock:
            self._sent_ids.clear()
            self._delivered_ids.clear()
            self._usage.clear()
        self._epoch = None
        self._window = None
        self._window_checkpoint = None

    def apply_compaction(self, info: dict) -> str:
        """CMP-2A：压缩 = typed CompactionEvent（纯摘要 + source + 视图锚点）。

        事件只存纯摘要正文与结构化字段；展示/识别不解析任何 XML 标签。
        Phase 3a：同一次压缩必须落下 durable `sys_context_window` 窗口边界；
        只有该边界成功后才允许旧模型事件离开热缓存。引用缺失/活动回合
        被切开/未闭合工具批次 ⇒ `ContextWindowError`（不写半套窗口）。

        返回：durable `sys_compaction` 的 event_id（T2/PLAN-000454——供
        Loop finalize end 的 `summary_event_id` 引用；不复制摘要正文）。

        失败阶段标注（T2）：异常对象附加 `compaction_stage`（apply/persist/
        projection）与 durable 已写时的 `compaction_event_id`——异常类型与
        错误语义不变，Loop 据此给出 end 的真实 stage/context_changed。
        """
        turns = self._project_turns()
        by_id = {t.event_id: t for t in turns if t.event_id}
        events = self._writer.events
        event_ids = {ev.event_id for ev in events}
        summary = str(info.get("summary") or "")
        if not summary.strip():
            raise ContextWindowError(
                "压缩摘要为空：无 durable summary 不得建立/evict 模型窗口")
        schema_status = str(info.get("schema_status") or "")
        if schema_status and schema_status not in (
                SCHEMA_STATUS_EXACT, SCHEMA_STATUS_SOFT_FALLBACK):
            raise ContextWindowError(
                f"压缩 schema_status 非法：{schema_status!r}"
                f"（只允许 {SCHEMA_STATUS_EXACT}/"
                f"{SCHEMA_STATUS_SOFT_FALLBACK}）")

        prefix_ids = tuple(dict.fromkeys(
            str(x) for x in (info.get("prefix_ids") or []) if str(x)))
        pinned_ids = tuple(dict.fromkeys(
            str(x) for x in (info.get("pinned_ids") or []) if str(x)))
        tail_raw = info.get("tail_start_id")
        tail_id = str(tail_raw) if tail_raw else None

        # 引用必须能从事件日志/当前窗口解析——不允许静默丢弃。
        # 热窗口 evict 之后，prefix/pinned 可能已被折叠；此时按 event_id
        # 从 EventJournal 读取（磁盘真源），并随新窗口回到热集合。
        resolved: dict[str, ConversationEvent] = {}
        seq_by_id = {ev.event_id: int(ev.seq) for ev in events}
        for ref in prefix_ids + pinned_ids:
            if ref in event_ids:
                continue
            ref_ev = self._load_window_ref(ref)
            resolved[ref] = ref_ev
            event_ids.add(ref)
            seq_by_id[ref] = int(ref_ev.seq)
        # 重复压缩：pinned/prefix 旧 turn 的展示 overlay 已随上一次窗口
        # evict 离开热集合。只对从 journal 解析回来的目标 turn 做有界回填；
        # 无关旧 overlay 不进入 resolved，随后也不会被保留。
        overlay_owners: dict[str, str] = {}
        if resolved:
            overlay_targets = set(prefix_ids) | set(pinned_ids)
            loaded_overlays: dict[str, ConversationEvent] = {}
            for eid, ref_ev in resolved.items():
                for overlay_id, overlay_ev in self._load_turn_overlays(
                        ref_ev, targets=overlay_targets).items():
                    loaded_overlays.setdefault(overlay_id, overlay_ev)
                    overlay_owners[overlay_id] = eid
            resolved.update(loaded_overlays)
        if tail_id is not None and tail_id not in by_id:
            raise ContextWindowError(
                f"压缩 tail_start_id 不在当前模型窗口：{tail_id}")

        # 活动 turn / 未闭合 tool batch 永不 evict。
        views = self._scan_batches()
        if any(v.state != "closed" for v in views):
            raise ContextWindowError(
                "存在未闭合/损坏的工具批次，禁止建立模型窗口")
        tail_index = (next(i for i, t in enumerate(turns)
                           if t.event_id == tail_id)
                      if tail_id is not None else None)
        inflight = inflight_start(turns)
        if inflight < len(turns):
            if tail_index is None or tail_index > inflight:
                raise ContextWindowError(
                    "活动回合不可 evict：tail_start_id 必须覆盖当前在途回合")
        # 不拆散任何工具批次（tail 起点不得落在 anchor 与最后一条结果之间）。
        if tail_index is not None:
            for view in views:
                last_result = max((i for i, _ in view.results), default=None)
                if last_result is None:
                    last_result = view.anchor
                if view.anchor < tail_index <= last_result:
                    raise ContextWindowError(
                        "tail_start_id 不得拆散 assistant(tool_calls) 与 "
                        "tool result 批次")
        tail_ids = tuple(t.event_id for t in turns[tail_index:]
                         if t.event_id) if tail_index is not None else ()
        overlap = (set(prefix_ids) | set(pinned_ids)) & set(tail_ids)
        if overlap:
            raise ContextWindowError(
                f"压缩引用与 retained tail 重叠：{sorted(overlap)}")

        # B5-R：compaction + window 是一个逻辑事件；自引用坐标必须在
        # TimelineWriter 同一把锁内保留 seq/生成 event_id/构造 payload。
        checkpoint = None

        def _build_compaction(seq: int, event_id: str) -> dict:
            nonlocal checkpoint
            window_ids = tuple(dict.fromkeys(
                prefix_ids + (event_id,) + pinned_ids + tail_ids))
            seq_by_id[event_id] = seq
            missing_seq = [x for x in window_ids if x not in seq_by_id]
            if missing_seq:
                raise ContextWindowError(
                    f"窗口引用无法解析 seq：{missing_seq}")
            seqs = [seq_by_id[x] for x in window_ids]
            checkpoint = ContextWindowCheckpoint(
                window_id=f"ctxwin-{event_id}",
                from_seq=min(seqs),
                through_seq=seq,
                summary_event_id=event_id,
                retained_tail_start_id=tail_id,
                pinned_event_ids=pinned_ids,
                prefix_event_ids=prefix_ids,
                window_event_ids=window_ids,
                reason="compaction",
            )
            payload = dict(checkpoint.to_dict())
            payload.update({
                "summary": str(info.get("summary") or ""),
                "source": normalize_compaction_source(info.get("source")),
                "index": int(info.get("index") or 0),
                "tail_start_id": tail_id,
                "pinned_ids": list(pinned_ids),
                "prefix_ids": list(prefix_ids),
            })
            if schema_status:
                payload["schema_status"] = schema_status
            return payload

        try:
            _compaction_event = self._writer.append_with_coordinates(
                KIND_COMPACTION, _build_compaction, critical=True)
        except Exception as exc:  # noqa: BLE001 —— 无 durable 事件即无半窗口
            self._degraded = (
                f"context window write failed: {type(exc).__name__}: {exc}")
            _tag_compaction_failure(exc, COMPACTION_STAGE_PERSIST)
            raise
        try:
            # durable 窗口落盘后才允许收缩热事件；无 journal = 非 durable，
            # 不 evict（内存日志是唯一真源，不能丢历史）。
            self._evict_to_window(
                checkpoint, resolved=resolved,
                overlay_owners=overlay_owners)
        except Exception as exc:  # noqa: BLE001 —— evict 失败必须可见
            self._degraded = (
                f"context window evict failed: {type(exc).__name__}: {exc}")
            _tag_compaction_failure(
                exc, COMPACTION_STAGE_PROJECTION, _compaction_event.event_id)
            raise
        try:
            self._project_turns()
        except Exception as exc:  # noqa: BLE001 —— durable 后投影失败必须可见
            self._degraded = (
                f"context window projection failed: "
                f"{type(exc).__name__}: {exc}")
            _tag_compaction_failure(
                exc, COMPACTION_STAGE_PROJECTION, _compaction_event.event_id)
            raise
        return _compaction_event.event_id

    def _load_window_ref(self, event_id: str) -> ConversationEvent:
        """按 event_id 从 EventJournal 读取窗口引用（缺失 fail-visible）。

        只有存在 durable journal 时才可能走到这里（热窗口已 evict 旧事件）；
        引用必须是 turn/notice（与 `_resolve_window_turn` 的可解析集合一致）。
        """
        journal = self.event_journal
        if journal is None:
            raise ContextWindowError(
                f"压缩引用不存在：{event_id}"
                "（prefix/pinned 必须可从事件日志加载）")
        try:
            raw = journal.get_event(event_id)
        except Exception as exc:  # noqa: BLE001 —— 缺失/IO 一律 fail-visible
            raise ContextWindowError(
                f"压缩引用无法从事件日志读取：{event_id}") from exc
        ev = ConversationEvent.from_dict(raw)
        if ev.event_id != event_id:
            raise ContextWindowError(
                f"事件日志返回了错误引用：期望 {event_id}，"
                f"实际 {ev.event_id!r}")
        if _event_turn(ev) is None:
            raise ContextWindowError(
                f"压缩引用不是 turn/notice 事件：{event_id}")
        return ev

    def _load_turn_overlays(
            self, turn_ev: ConversationEvent, *,
            targets: set[str],
    ) -> dict[str, ConversationEvent]:
        """从 EventJournal 有界回填单个 turn 的展示 overlay（meta/end）。

        仅用于重复压缩把已 evict 的 pinned/prefix turn 重新放回窗口：
        - 只读取该 turn 的时序区间（起点之后 → 下一条 user turn / reset /
          revert），不构造全量事件、不调用 `load_events`；
        - `sys_turn_meta` 只收 target 仍在窗口内的；`sys_turn_end` 沿用
          `_scan_window_events` 的时间线归属规则（payload 的逻辑 turn_id
          不是 event_id，不能直接比较）；
        - 非 user turn（notice/system）没有 turn_end 所有权，不读取。
        """
        journal = self.event_journal
        if journal is None or turn_ev.kind not in ("turn", KIND_RECOVERY):
            return {}
        turn = _event_turn(turn_ev)
        if turn is None or turn.role != "user":
            return {}
        owner = turn_ev.event_id
        overlays: dict[str, ConversationEvent] = {}
        seq = int(turn_ev.seq)
        while True:
            page = journal.page_after(seq, limit=DEFAULT_PAGE_LIMIT)
            if not page.events:
                break
            for raw in page.events:
                ev = ConversationEvent.from_dict(raw)
                seq = int(ev.seq)
                if ev.kind in ("turn", KIND_RECOVERY):
                    other = _event_turn(ev)
                    if other is not None and other.role == "user":
                        return overlays
                    continue
                if ev.kind in (KIND_RESET, KIND_REVERT, KIND_BRANCH):
                    return overlays
                payload = ev.payload or {}
                if ev.kind == KIND_TURN_META:
                    target = str(payload.get("target_event_id") or "")
                elif ev.kind == KIND_TURN_END:
                    target = str(payload.get("turn_event_id")
                                 or payload.get("target_event_id")
                                 or owner)
                else:
                    continue
                if target in targets:
                    overlays[ev.event_id] = ev
            if not page.has_after:
                break
        return overlays

    def _evict_to_window(
            self, checkpoint: ContextWindowCheckpoint, *,
            resolved: Mapping[str, ConversationEvent] | None = None,
            overlay_owners: Mapping[str, str] | None = None,
    ) -> None:
        """durable 窗口后收缩热事件（只保留窗口工作集）。

        - 无 journal ⇒ 非 durable，不 evict；
        - 保留 = `window_event_ids` + 窗口边界事件 + 窗口后追加事件；
        - 窗口 turn 的 content overlay（text_revision/reclaim）与仍作用于
          窗口 turn 的 active cleanup 事件必须同生共死（否则重建投影会
          改变模型字节）；
        - 窗口 turn 的展示 overlay（sys_turn_meta/sys_turn_end）只在目标
          turn 仍保留时保留——否则热窗口展示会丢失时长/终态；
        - `overlay_owners` 是重复压缩时从 journal 有界回填的 overlay →
          所属窗口 turn；只保留 owner 仍在窗口内的条目（无关旧 overlay
          不复活）；
        - 最近 epoch 事件保留（元数据；不进模型字节）；
        - `_next_seq` 不重置——全局时间线坐标不变。
        """
        if self.event_journal is None:
            return
        events = list(self._writer.events)
        by_id = {ev.event_id: ev for ev in events}
        for eid, ev in (resolved or {}).items():
            by_id.setdefault(eid, ev)
        boundary_id = None
        for ev in reversed(events):
            if ev.kind != KIND_COMPACTION:
                continue
            if ev.event_id != checkpoint.summary_event_id:
                continue
            payload = ev.payload or {}
            if str(payload.get("window_id") or "") == checkpoint.window_id:
                boundary_id = ev.event_id
                break
        if boundary_id is None:
            raise ContextWindowError(
                "热窗口 evict 失败：找不到对应的 durable sys_compaction 事件")
        keep = set(checkpoint.window_event_ids)
        keep.add(boundary_id)
        retained_turn_ids = {
            eid for eid in keep
            if eid in by_id and _event_turn(by_id[eid]) is not None
        }
        for ev in reversed(events):
            if ev.kind == "epoch":
                keep.add(ev.event_id)
                break
        # sys_turn_end 既有 payload 只有逻辑 turn_id（不是 event_id）：
        # 按时间线派生它闭合的 user turn，仅用于窗口保留判定（不改 schema）。
        turn_end_owner: dict[str, str] = {}
        current_user_id = ""
        for ev in events:
            if ev.kind in ("turn", KIND_RECOVERY):
                turn = _event_turn(ev)
                if turn is not None and turn.role == "user":
                    current_user_id = ev.event_id
            elif ev.kind in (KIND_RESET, KIND_REVERT, KIND_BRANCH):
                current_user_id = ""
            elif ev.kind == KIND_TURN_END and current_user_id:
                turn_end_owner[ev.event_id] = current_user_id
        for ev in events:
            payload = ev.payload or {}
            if ev.kind == "text_revision":
                target = str(payload.get("target_event_id") or "")
                if target in retained_turn_ids:
                    keep.add(ev.event_id)
            elif ev.kind == KIND_TURN_META:
                target = str(payload.get("target_event_id") or "")
                if target in retained_turn_ids:
                    keep.add(ev.event_id)
            elif ev.kind == KIND_TURN_END:
                target = str(payload.get("turn_event_id")
                             or payload.get("target_event_id") or "")
                if not target:
                    target = turn_end_owner.get(ev.event_id, "")
                if target in retained_turn_ids:
                    keep.add(ev.event_id)
            elif ev.kind == KIND_RECLAIM:
                targets = {str(x) for x in (
                    payload.get("target_event_ids") or [])}
                if targets & retained_turn_ids:
                    keep.add(ev.event_id)
        for eid, owner in (overlay_owners or {}).items():
            if owner in retained_turn_ids:
                keep.add(eid)
        plans = active_plans_from_events(events)
        keep_ops = {
            plan.op_id for plan in plans
            if any(str(target.event_id) in retained_turn_ids
                   for target in plan.targets)
        }
        if keep_ops:
            for ev in events:
                payload = ev.payload or {}
                if ev.kind == KIND_CLEANUP:
                    if str(payload.get("op_id") or "") in keep_ops:
                        keep.add(ev.event_id)
                elif ev.kind == KIND_CLEANUP_RESTORE:
                    if str(payload.get("op_id") or "") in keep_ops:
                        keep.add(ev.event_id)
        missing = [eid for eid in keep if eid not in by_id]
        if missing:
            raise ContextWindowError(
                f"热窗口 evict 失败：窗口事件不存在 {sorted(missing)}")
        extras = [ev for eid, ev in (resolved or {}).items()
                  if eid in keep]
        self._writer.retain_window(
            keep, through_seq=int(checkpoint.through_seq), extras=extras)
        # 投影/扫描缓存由保留事件重建（不保留任何全量派生结构）。
        self._turns_cache = None
        self._turns_cache_key = None
        self._proj_cache = None
        self._batch_cache = None
        self._cleanup_plans_cache = None
        self._cleanup_plans_scanned = 0
        self._cleanup_plans_tail = ""

    def apply_revert(self, target_event_id: str | None) -> ConversationEvent:
        """R2 兼容调用名：创建**一个** `sys_branch`（不是 `sys_revert`）。

        B3：revert 与 durable 分支坐标是同一逻辑操作。调用方若需要完整
        undo/source window 坐标，使用 `apply_branch_revert(...)`。
        """
        return self.apply_branch_revert(target_event_id, reason="revert")

    def apply_branch_revert(
        self,
        target_event_id: str | None,
        *,
        target_seq: int | None = None,
        source_window_id: str | None = None,
        branch_head_event_id: str | None = None,
        reason: str = "revert",
        target_user_event_id: str | None = None,
        target_user_seq: int | None = None,
    ) -> ConversationEvent:
        """B3：一次 `sys_branch` append 同时提交 revert + 分支坐标。

        - 一次 `TimelineWriter.append(critical=True)`；journal append 失败
          ⇒ 内存不提交（无半分支）；
        - `target_event_id=None` = 空视图（target_seq=0）；
        - `target_seq` 唯一由 `target_event_id` 的当前 seq 推导；显式值仅作
          校验，不一致立即 fail-visible（不自动修正）；
        - `source_window_id`/`branch_head_event_id` 是分支重建/undo 坐标；
        - `target_user_event_id`/`target_user_seq` 是用户选择的 user turn
          start（审计/分支信息）；与 `target_event_id`（实际 cut boundary）
          分开存储，不互相代偿。checkpoint/undo 不伪造 selected（None/0）。
        """
        if reason not in ("revert", "undo"):
            raise ValueError(f"非法分支原因：{reason!r}")
        target_id = (str(target_event_id)
                     if target_event_id is not None else None)
        if target_id is None:
            if target_seq not in (None, 0):
                raise ContextWindowError(
                    "空分支 target_seq 必须为 0/None："
                    f"{target_seq!r}")
            seq = 0
        else:
            ids = {ev.event_id: int(ev.seq) for ev in self._writer.events}
            if target_id not in ids:
                if self.event_journal is not None:
                    raise ContextWindowError(
                        "回滚目标已被热窗口 evict：跨窗口回滚必须走 Phase 4 "
                        "分支重建（from_branch/load_window_at）")
                raise ContextWindowError(
                    f"回滚目标不存在于当前 Context：{target_id}")
            actual = int(ids[target_id])
            if target_seq is not None and int(target_seq) != actual:
                raise ContextWindowError(
                    "分支 target_seq 与 target_event_id 不一致："
                    f"{target_seq!r} != {actual}（不自动修正）")
            seq = actual
            if seq <= 0:
                raise ContextWindowError(
                    f"分支 target_seq 必须 > 0：{seq!r}")
        user_id = (str(target_user_event_id)
                   if target_user_event_id is not None else None)
        if user_id is None:
            if target_user_seq not in (None, 0):
                raise ContextWindowError(
                    "无 selected user 时 target_user_seq 必须为 0/None："
                    f"{target_user_seq!r}")
            user_seq = 0
        else:
            if not user_id.strip():
                raise ContextWindowError(
                    f"target_user_event_id 必须非空：{user_id!r}")
            if target_user_seq is None:
                raise ContextWindowError(
                    "selected user 必须同时提供 target_user_seq")
            user_seq = int(target_user_seq)
            if user_seq <= 0:
                raise ContextWindowError(
                    f"selected user target_user_seq 必须 > 0：{user_seq!r}")
            if seq and user_seq <= seq:
                raise ContextWindowError(
                    "selected user 必须位于 cut boundary 之后："
                    f"{user_seq!r} <= {seq!r}")
        if source_window_id is None and self._window is not None:
            source_window_id = str(self._window.window_id)
        payload = {
            "branch_id": f"branch-{uuid.uuid4().hex[:12]}",
            "target_event_id": target_id,
            "target_seq": seq,
            "source_window_id": source_window_id,
            "branch_head_event_id": branch_head_event_id,
            "reason": reason,
            "target_user_event_id": user_id,
            "target_user_seq": user_seq,
        }
        # 原子边界：journal append（critical fsync）成功后才清理内存窗口；
        # 失败路径不会提交事件，也不会产生 revert/branch 半状态。
        event = self._writer.append(
            KIND_BRANCH, payload, critical=True)
        self._window = None
        self._window_checkpoint = None
        return event

    @property
    def turns(self) -> list[Turn]:
        """事件日志的只读 Turn 投影（含 notice；不含控制事件）。"""
        return self._project_turns()

    # ------------------------------------------------------------------
    # 模型窗口（Phase 3a）
    # ------------------------------------------------------------------
    def _validate_context_windows(
            self, events: list[ConversationEvent],
    ) -> dict[str, ContextWindowCheckpoint]:
        """校验单事件 `sys_compaction` 内含的当前窗口 checkpoint。

        - 旧双事件 `sys_compaction + sys_context_window` ⇒ fail-visible；
        - 新事件 payload 缺 checkpoint 字段/引用不存在 ⇒ fail-visible；
        - 不做兼容双读、不静默猜测窗口边界；
        - 返回 `summary_event_id -> checkpoint`（后续重建/裁剪的唯一索引）。
        """
        if any(ev.kind == KIND_CONTEXT_WINDOW for ev in events):
            raise ContextWindowError(
                "旧双事件上下文窗口不受支持（B5 单事件）："
                f"存在 {KIND_CONTEXT_WINDOW}；请删除或重建该会话")
        event_ids = {ev.event_id for ev in events}
        compactions = [ev for ev in events if ev.kind == KIND_COMPACTION]
        windows: dict[str, ContextWindowCheckpoint] = {}
        seq_by_id = {ev.event_id: int(ev.seq) for ev in events}
        for comp in compactions:
            checkpoint = ContextWindowCheckpoint.from_dict(_thaw(comp.payload))
            if checkpoint.summary_event_id != comp.event_id:
                raise ContextWindowError(
                    "窗口 summary_event_id 必须指向承载它的 sys_compaction："
                    f"{checkpoint.summary_event_id!r} != {comp.event_id!r}")
            if checkpoint.summary_event_id in windows:
                raise ContextWindowError(
                    "重复的窗口边界：summary_event_id="
                    f"{checkpoint.summary_event_id}")
            windows[checkpoint.summary_event_id] = checkpoint
            missing = [eid for eid in checkpoint.window_event_ids
                       if eid not in event_ids]
            if missing:
                raise ContextWindowError(
                    f"窗口引用不存在：{missing}（必须可从事件日志加载）")
            if int(seq_by_id[comp.event_id]) != checkpoint.through_seq:
                raise ContextWindowError(
                    "窗口 through_seq 与 sys_compaction seq 不一致："
                    f"{checkpoint.through_seq} != {seq_by_id[comp.event_id]}")
            beyond = [eid for eid in checkpoint.window_event_ids
                      if seq_by_id[eid] > checkpoint.through_seq]
            if beyond:
                raise ContextWindowError(
                    f"窗口引用晚于 through_seq：{beyond}")
            first_seq = min(seq_by_id[eid]
                            for eid in checkpoint.window_event_ids)
            if checkpoint.from_seq != first_seq:
                raise ContextWindowError(
                    "窗口 from_seq 与最小引用 seq 不一致："
                    f"{checkpoint.from_seq} != {first_seq}")
        return windows

    def _refresh_window(
            self, events: list[ConversationEvent], out: list[Turn],
            windows: dict[str, ContextWindowCheckpoint] | None = None,
    ) -> None:
        """按当前投影刷新 `context_window`，并保持双向引用校验。"""
        out_ids = tuple(t.event_id for t in out if t.event_id)
        out_set = set(out_ids)
        active = None
        if windows is not None:
            for ev in events:
                if (ev.kind == KIND_COMPACTION
                        and ev.event_id in out_set
                        and ev.event_id in windows):
                    active = windows[ev.event_id]
        elif (self._window_checkpoint is not None
              and self._window_checkpoint.summary_event_id in out_set):
            active = self._window_checkpoint
        self._window_checkpoint = active
        if active is None:
            self._window = None
            return
        seq_by_id = {ev.event_id: int(ev.seq) for ev in events}
        through = max((seq_by_id[eid] for eid in out_ids
                       if eid in seq_by_id), default=active.through_seq)
        through = max(through, active.through_seq)
        self._window = ContextWindow.from_checkpoint(
            active, out_ids, through_seq=through)

    def _trim_bounded_caches(self, out: list[Turn]) -> None:
        """把模型簿记裁到当前窗口（无窗口 = 不 evict；历史仍全量保留）。"""
        checkpoint = self._window_checkpoint
        if checkpoint is None:
            return
        out_ids = {t.event_id for t in out if t.event_id}
        with self._meta_lock:
            self._usage = {eid: rec for eid, rec in self._usage.items()
                           if eid in out_ids}
            self._sent_ids = {eid for eid in self._sent_ids
                              if eid in out_ids}
            self._delivered_ids = {eid for eid in self._delivered_ids
                                   if eid in out_ids}
        cache = self._proj_cache
        if not isinstance(cache, dict):
            return
        allowed = set(checkpoint.window_event_ids) | out_ids
        events = self._writer.events
        index = cache.get("index") or {}
        cache["index"] = {
            eid: pos for eid, pos in index.items()
            if eid in allowed
            or (0 <= pos < len(events)
                and int(events[pos].seq) > checkpoint.through_seq)
        }

    def _project_turns(self) -> list[Turn]:
        key = self._writer.version
        if self._turns_cache is not None and key == self._turns_cache_key:
            if self._window_checkpoint is not None:
                self._trim_bounded_caches(self._turns_cache)
            return list(self._turns_cache)
        events = list(self._writer.events)

        def flush_state(state: _ProjectionState) -> None:
            for eid, text in state.pending:
                state.out.append(Turn(
                    role="user", parts=[Part(type="text", text=text)],
                    event_id=eid))
            state.pending.clear()

        def full_rebuild() -> tuple[list[Turn], dict, _ProjectionState]:
            index = {ev.event_id: i for i, ev in enumerate(events)}
            state = _ProjectionState(events=events, index=index, out=[],
                                     pending=[])
            state.flush = lambda: flush_state(state)

            def project(lo: int, hi: int) -> list[Turn]:
                state.out = []
                state.pending = []
                for i in range(lo, hi):
                    ev = events[i]
                    if (ev.kind == "turn" and state.pending
                            and (ev.payload.get("turn") or {}).get("role") != "tool"):
                        state.flush()
                    handler = PROJECTION_HANDLERS.get(ev.kind)
                    if handler is not None:
                        handler(state, ev, i)
                state.flush()
                return state.out

            state.project = project
            project(0, len(events))
            # text_revision 全量后置（增量路径逐条应用）
            revisions: dict[str, str] = {}
            for ev in events:
                if ev.kind == "text_revision":
                    revisions[str(ev.payload.get("target_event_id"))] = str(
                        ev.payload.get("text") or "")
            if revisions:
                by_id = {t.event_id: t for t in state.out if t.event_id}
                for eid, text in revisions.items():
                    turn = by_id.get(eid)
                    if turn is None:
                        continue
                    turn.parts = ([p for p in turn.parts if p.type != "text"]
                                  + [Part(type="text", text=text)])
            return state.out, index, state

        cache = self._proj_cache
        incremental = (
            cache is not None
            and cache["count"] <= len(events)
            and (cache["count"] == 0
                 or events[cache["count"] - 1].event_id == cache["last_id"])
            and all(ev.kind not in (KIND_RESET, KIND_REVERT, KIND_BRANCH,
                                    KIND_COMPACTION, KIND_CONTEXT_WINDOW)
                    for ev in events[cache["count"]:])
        )
        if incremental:
            state = _ProjectionState(events=events, index=cache["index"],
                                     out=cache["out"], pending=[])
            state.flush = lambda: flush_state(state)
            def project(lo: int, hi: int) -> list[Turn]:
                state.out = []
                state.pending = []
                for i in range(lo, hi):
                    ev = events[i]
                    if (ev.kind == "turn" and state.pending
                            and (ev.payload.get("turn") or {}).get("role") != "tool"):
                        state.flush()
                    handler = PROJECTION_HANDLERS.get(ev.kind)
                    if handler is not None:
                        handler(state, ev, i)
                state.flush()
                return state.out
            state.project = project
            for i in range(cache["count"], len(events)):
                ev = events[i]
                state.index[ev.event_id] = i
                if ev.kind == "text_revision":
                    eid = str(ev.payload.get("target_event_id"))
                    text = str(ev.payload.get("text") or "")
                    for turn in state.out:
                        if turn.event_id == eid:
                            turn.parts = ([p for p in turn.parts
                                           if p.type != "text"]
                                          + [Part(type="text", text=text)])
                            break
                    continue
                if (ev.kind == "turn" and state.pending
                        and (ev.payload.get("turn") or {}).get("role") != "tool"):
                    state.flush()
                handler = PROJECTION_HANDLERS.get(ev.kind)
                if handler is not None:
                    handler(state, ev, i)
            # 投影结束 flush（与全量一致：批次尾通知立即可见；后续 tool turn
            # 追加时通知在 tool turn 之前——与原 lookahead 行为一致）
            state.flush()
            out = state.out
            windows = None
        else:
            windows = self._validate_context_windows(events)
            out, index, state = full_rebuild()

        self._turns_cache = out
        self._turns_cache_key = key
        self._proj_cache = {
            "count": len(events),
            "last_id": events[-1].event_id if events else "",
            "out": out,
            "index": state.index,
        }
        self._refresh_window(events, out, windows)
        self._trim_bounded_caches(out)
        return list(out)


    def build_messages(self, *, mark_sent: bool = True) -> list[dict]:
        """纯投影：相同事件 ⇒ 相同 bytes；mark_sent=False 零副作用。"""
        return self.build_request(mark_sent=mark_sent).messages

    # ------------------------------------------------------------------
    # 交付/生命周期
    # ------------------------------------------------------------------
    @property
    def sent_ids(self) -> set[str]:
        return set(self._sent_ids)

    @property
    def delivered_ids(self) -> set[str]:
        return set(self._delivered_ids)

    def mark_delivered(self) -> None:
        with self._meta_lock:
            self._delivered_ids.update(self._sent_ids)

    def reclaim_undelivered(self, *, note: str) -> dict:
        turns = self._project_turns()
        targets = [t for t in turns
                   if t.event_id and t.event_id not in self._delivered_ids
                   and t.role != "assistant"]
        media = sum(1 for t in targets for p in t.parts
                    if p.media_base64 or p.media_url)
        bytes_removed = sum(
            b64_size_bytes(p.media_base64) for t in targets for p in t.parts
            if p.media_base64
        )
        rewrites: list[tuple[str, str]] = []
        for t in targets:
            tr = next((p for p in t.parts if p.type == "tool_result"), None)
            if tr is not None:
                rewrites.append((tr.tool_call_id or "",
                                 f"{tr.tool_result or ''}{note}"))
        if targets:
            self._writer.append(KIND_RECLAIM, {
                "target_event_ids": [t.event_id for t in targets],
                "note": note,
            })
            with self._meta_lock:
                self._sent_ids.difference_update(t.event_id for t in targets)
        return {"turns": len(targets), "media": media,
                "bytes": bytes_removed, "rewrites": rewrites}

    def clear(self) -> None:
        """R6：不替换 EventLog；append ResetEvent 开启新视图纪元。"""
        self._writer.append(KIND_RESET, {})
        with self._meta_lock:
            self._sent_ids.clear()
            self._delivered_ids.clear()
            self._usage.clear()
            self._pending_notices.clear()
        self._epoch = None
        self._window = None
        self._window_checkpoint = None

# ---- 内置投影处理器（Phase 3 注册表；新增事件只注册不改中心分支）----


@register_projection(KIND_TURN_META)
def _proj_turn_meta(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    """UI 元数据（transcript 层消费）：模型投影零感知（no-op）。"""
    return None


@register_projection(KIND_RESET)
def _proj_reset(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    state.out = []
    state.pending.clear()


@register_projection("turn")
def _proj_turn(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    turn = Turn.from_dict(_thaw(ev.payload.get("turn") or {}))
    turn.event_id = ev.event_id
    state.out.append(turn)
    # pending notice 的 flush 由 `_project_turns` 在下一个**非 tool** turn
    # 之前（或投影结束时）执行——去掉 lookahead，支持增量投影缓存。


@register_projection(KIND_RECOVERY)
def _proj_recovery(state: _ProjectionState, ev: ConversationEvent,
                   i: int) -> None:
    """RecoveryEvent：payload 是 role=tool 的 turn（缺 result 的合成）。"""
    _proj_turn(state, ev, i)


@register_projection(KIND_NOTICE)
def _proj_notice(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    text = str(ev.payload.get("text") or "")
    if ev.payload.get("anchor") == "after_tool_batch":
        state.pending.append((ev.event_id, text))
    else:
        state.out.append(Turn(role="user",
                              parts=[Part(type="text", text=text)],
                              event_id=ev.event_id))


def _event_turn(ev: ConversationEvent) -> Turn | None:
    """单个 turn/notice 事件 → Turn（窗口外引用按 event_id 重建用）。"""
    if ev.kind in ("turn", KIND_RECOVERY):
        turn = Turn.from_dict(_thaw(ev.payload.get("turn") or {}))
        turn.event_id = ev.event_id
        return turn
    if ev.kind == KIND_NOTICE:
        return Turn(role="user",
                    parts=[Part(type="text",
                                text=str(ev.payload.get("text") or ""))],
                    event_id=ev.event_id)
    return None


def _resolve_window_turn(state: _ProjectionState, event_id: str) -> Turn:
    """按 event_id 从当前投影/事件日志加载 compaction 引用（缺失 fail-visible）。"""
    for turn in state.out:
        if turn.event_id == event_id:
            return turn
    pos = state.index.get(event_id)
    if pos is None:
        raise ContextWindowError(
            f"压缩引用不存在于事件日志：{event_id}")
    turn = _event_turn(state.events[pos])
    if turn is None:
        raise ContextWindowError(
            f"压缩引用不是 turn/notice 事件：{event_id}")
    # 窗口外 turn 仍需最新 text_revision（append-only 增量语义）。
    revised: str | None = None
    for ev in state.events:
        if (ev.kind == "text_revision"
                and str(ev.payload.get("target_event_id")) == event_id):
            revised = str(ev.payload.get("text") or "")
    if revised is not None:
        turn.parts = ([p for p in turn.parts if p.type != "text"]
                      + [Part(type="text", text=revised)])
    return turn


@register_projection(KIND_COMPACTION)
def _proj_compaction(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    prefix_ids = [str(x) for x in (ev.payload.get("prefix_ids") or [])]
    pinned_ids = [str(x) for x in (ev.payload.get("pinned_ids") or [])]
    tail_id = ev.payload.get("tail_start_id")
    summary = str(ev.payload.get("summary") or "")
    prefix = [_resolve_window_turn(state, x) for x in prefix_ids]
    pinned = [_resolve_window_turn(state, x) for x in pinned_ids]
    tail: list[Turn] = []
    if tail_id:
        ids = [t.event_id for t in state.out]
        if str(tail_id) not in ids:
            raise ContextWindowError(
                f"CompactionEvent 的 tail_start_id 不在当前视图: {tail_id}")
        tail = state.out[ids.index(str(tail_id)):]
    summary_turn = Turn(role="user", kind=COMPACTION_KIND,
                        parts=[Part(type="text", text=summary)],
                        event_id=ev.event_id,
                        schema_status=(
                            str(ev.payload.get("schema_status") or "")
                            or None))
    state.out = prefix + [summary_turn] + pinned + tail
    state.pending.clear()


@register_projection(KIND_CONTEXT_WINDOW)
def _proj_context_window(state: _ProjectionState, ev: ConversationEvent,
                         i: int) -> None:
    """窗口边界是元数据事件（模型字节零感知；窗口重建在 ContextManager）。"""
    return None


@register_projection(KIND_BRANCH)
def _proj_branch(state: _ProjectionState, ev: ConversationEvent,
                 i: int) -> None:
    """B3：单条 `sys_branch` 同时承担 revert 投影（模型视图）。"""
    _proj_revert(state, ev, i)


@register_projection(KIND_REVERT)
def _proj_revert(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    target = ev.payload.get("target_event_id")
    if target is None:
        state.out = []
        state.pending.clear()
    else:
        tid = str(target)
        if tid not in state.index:
            raise ValueError(f"sys_branch 目标不存在: {tid}")
        state.out = state.project(0, state.index[tid] + 1)
        state.pending.clear()


@register_projection(KIND_RECLAIM)
def _proj_reclaim(state: _ProjectionState, ev: ConversationEvent, i: int) -> None:
    targets = set(ev.payload.get("target_event_ids") or [])
    note = str(ev.payload.get("note") or "")
    for t in state.out:
        if t.event_id not in targets:
            continue
        t.parts = [p for p in t.parts if not (p.media_base64 or p.media_url)]
        target = next((p for p in t.parts if p.type == "tool_result"), None)
        if target is not None:
            target.tool_result = f"{target.tool_result or ''}{note}"
        else:
            text = next((p for p in t.parts if p.type == "text"), None)
            if text is not None:
                text.text = f"{text.text or ''}{note}"
            else:
                t.parts.append(Part(type="text", text=note.strip()))
