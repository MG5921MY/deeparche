"""Mock 供应商 + 前缀“测谎仪”（只读压测工具，不进发行包）。

设计：
- 接入 `AgentLoop` 的统一出网面：`MockProvider.stream(messages, tools, ...)`。
- 每次请求先记录完整 messages/tools，再交给场景 responder 产出 StreamEvent。
- 前缀审计只认**字节**：上一请求的全部消息必须逐字节等于下一请求的前缀；
  中间/缺失/重排都记录具体消息索引 + 前后摘要。
- 不含业务修复；失败是预期结果（当前代码的 P0 红牌）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from types import SimpleNamespace
import copy
import json
from typing import Any, Callable, Iterable


def wire_bytes(value: Any) -> bytes:
    """近似真实出网 JSON 字节（不排序键——键序漂移也要被抓到）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _msg_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:  # noqa: BLE001
        return repr(value)


@dataclass
class RequestRecord:
    seq: int
    messages: list[dict]
    tools: Any
    cause: str
    messages_bytes: bytes = field(init=False)
    payload_bytes: bytes = field(init=False)

    def __post_init__(self) -> None:
        self.messages_bytes = wire_bytes(self.messages)
        self.payload_bytes = wire_bytes({"messages": self.messages,
                                         "tools": self.tools})

    @property
    def messages_sha256(self) -> str:
        return sha256(self.messages_bytes).hexdigest()

    @property
    def payload_sha256(self) -> str:
        return sha256(self.payload_bytes).hexdigest()


@dataclass
class PrefixBreak:
    seq: int
    cause: str
    kind: str
    index: int | None
    prev_len: int
    cur_len: int
    prev: str
    cur: str

    def line(self) -> str:
        where = "tools" if self.kind == "tools" else f"messages[{self.index}]"
        return (f"break #{self.seq} cause={self.cause} {where} "
                f"prev_len={self.prev_len} cur_len={self.cur_len}\n"
                f"  prev={self.prev[:260]}\n"
                f"  cur ={self.cur[:260]}")


class PrefixAuditor:
    """记录每次请求，并逐字节检查“上一请求 == 当前请求前缀”。"""

    def __init__(self, *, lightweight: bool = False) -> None:
        #: 轻量模式（3000 轮 soak）：不保留全历史请求，仅比较"上一请求"——
        #: 内存 O(当前上下文)，不随轮次平方增长；`count` 仍是总请求数。
        self.lightweight = lightweight
        self.requests: list[RequestRecord] = []
        self.count = 0
        self.breaks: list[PrefixBreak] = []
        self.epochs: dict[str, int] = {}
        self._accept_next: str | None = None
        self._prev_messages: list[dict] | None = None
        self._prev_messages_bytes: bytes | None = None
        self._prev_tools_bytes: bytes | None = None
        self._prev_len = 0

    def accept_next_epoch(self, cause: str) -> None:
        """已知的缓存纪元（如 compaction）：跳过一次前缀比较并计数。"""
        self._accept_next = cause

    def record(self, messages: list[dict], tools: Any, cause: str) -> RequestRecord:
        if self.lightweight:
            return self._record_light(messages, tools, cause)
        self.count += 1
        rec = RequestRecord(self.count, copy.deepcopy(messages),
                            copy.deepcopy(tools), cause)
        prev = self.requests[-1] if self.requests else None
        self.requests.append(rec)
        if self._accept_next is not None:
            epoch = self._accept_next
            self._accept_next = None
            self.epochs[epoch] = self.epochs.get(epoch, 0) + 1
            return rec
        if prev is None:
            return rec

        # 断裂归因：前一次请求发生的事件（如 inject）通常才是改写原因；
        # 当前请求只是发现者。两处都保留可读信息。
        event_cause = (prev.cause if prev.cause not in ("", "normal")
                       else cause)
        if wire_bytes(prev.tools) != wire_bytes(rec.tools):
            self.breaks.append(PrefixBreak(
                rec.seq, event_cause, "tools", None, len(prev.messages),
                len(rec.messages), _msg_text(prev.tools), _msg_text(rec.tools)))
            return rec

        limit = min(len(prev.messages), len(rec.messages))
        for i in range(limit):
            if _msg_text(prev.messages[i]) != _msg_text(rec.messages[i]):
                self.breaks.append(PrefixBreak(
                    rec.seq, event_cause, "message", i, len(prev.messages),
                    len(rec.messages), _msg_text(prev.messages[i]),
                    _msg_text(rec.messages[i])))
                return rec
        if len(prev.messages) > len(rec.messages):
            self.breaks.append(PrefixBreak(
                rec.seq, event_cause, "missing_tail", len(rec.messages),
                len(prev.messages), len(rec.messages),
                _msg_text(prev.messages[len(rec.messages)]), "<missing>"))
        return rec

    def _record_light(self, messages: list[dict], tools: Any,
                      cause: str) -> Any:
        # 字节前缀比较（O(len) C 层 memcmp）：不逐消息 json.dumps，避免
        # 3000 轮下 O(轮次²) 的 Python 比较开销；仅断裂时做索引诊断。
        self.count += 1
        seq = self.count
        rec = SimpleNamespace(seq=seq, cause=cause, messages=(), tools=None)
        cur_msgs = wire_bytes(messages)
        cur_tools = wire_bytes(tools)
        prev_msgs = self._prev_messages_bytes
        prev_tools = self._prev_tools_bytes
        prev_len = self._prev_len
        prev_messages = self._prev_messages      # 引用（请求构造后不再变）
        self._prev_messages = messages
        self._prev_messages_bytes = cur_msgs
        self._prev_tools_bytes = cur_tools
        self._prev_len = len(messages)
        if self._accept_next is not None:
            epoch = self._accept_next
            self._accept_next = None
            self.epochs[epoch] = self.epochs.get(epoch, 0) + 1
            return rec
        if prev_msgs is None:
            return rec
        if prev_tools != cur_tools:
            self.breaks.append(PrefixBreak(
                seq, cause, "tools", None, prev_len, len(messages),
                _msg_text(prev_tools)[:260], _msg_text(cur_tools)[:260]))
            return rec
        # prev_msgs = b"[m0,m1,...]"；去掉尾部 "]" 即当前请求的字节前缀
        if cur_msgs.startswith(prev_msgs[:-1]):
            return rec
        limit = min(prev_len, len(messages))
        for i in range(limit):
            if _msg_text(prev_messages[i]) != _msg_text(messages[i]):
                self.breaks.append(PrefixBreak(
                    seq, cause, "message", i, prev_len, len(messages),
                    _msg_text(prev_messages[i])[:260],
                    _msg_text(messages[i])[:260]))
                return rec
        if prev_len > len(messages):
            self.breaks.append(PrefixBreak(
                seq, cause, "missing_tail", len(messages),
                prev_len, len(messages),
                _msg_text(prev_messages[len(messages)])[:260], "<missing>"))
        return rec

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for b in self.breaks:
            out[b.cause] = out.get(b.cause, 0) + 1
        return out


class MockProvider:
    """统一出网面的 Mock：记录 payload，再委托 responder 生成事件。"""

    def __init__(self, responder: Callable[["MockProvider", RequestRecord],
                                           Iterable[Any]],
                 auditor: PrefixAuditor | None = None) -> None:
        self.responder = responder
        self.auditor = auditor or PrefixAuditor()
        self.cause = "normal"
        self.calls = 0
        self.turn_calls = 0
        self.last_messages: list[dict] | None = None
        self.last_tools: Any = None

    def begin_turn(self) -> None:
        self.turn_calls = 0
        self.cause = "normal"

    def stream(self, messages: list[dict], tools: Any = None,
               capabilities: Any = None) -> Iterable[Any]:
        self.calls += 1
        self.turn_calls += 1
        self.last_messages = messages
        self.last_tools = tools
        rec = self.auditor.record(messages, tools, self.cause)
        yield from self.responder(self, rec)

    def complete(self, messages: list[dict], tools: Any = None,
                 **kwargs: Any) -> str:
        """辅助任务（summarize/title）的最小返回；也进入审计。"""
        self.auditor.record(messages, tools, self.cause)
        return "MOCK-SUMMARY"
