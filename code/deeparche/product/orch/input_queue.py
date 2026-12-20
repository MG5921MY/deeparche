"""当前会话输入队列（批4 2026-09-22——产品/服务面；PLAN-000417：会话拥有队列，切换关闭旧队列/新会话新空队列；不进 core 六件事）。

定位：**人类/前端输入的唯一业务入口**（路径单一）。队列只做"通道 + 串行策略"
——业务动作由消费方注入的 handlers 执行（**禁止**队列内复制业务/装配/审批）。

契约（CONTRACT《输入队列契约》同源）：

- 类型（kind）：
  - `user_text`：用户文本 → 驱动一轮（handler 等价现 run 路径）
  - `command`：`/命令` → 既有命令桥（注册表 handler）
  - `confirm`：审批回复（**控制消息**——进行中回合的延续）
  - `cancel`：取消（**控制消息**）
- **串行策略（定稿）**：业务消息（user_text/command）**FIFO 排队**；
  单会话同一时刻最多一条业务消息在消费（`process_*` 单消费者锁）；
  队列深度上限 `max_depth`（默认 64）超限 → **拒绝**（可见错误——
  不静默丢弃、不无限增长）。
- **控制消息（confirm/cancel）**：即时派发（不入队——它们是进行中回合的回调，
  排在队尾会死锁）；仍在同一入口（`enqueue`）上——`source` 标签与审计统一。
- `source` **必填**（"cli" / "api" / 未来 "webui"…）——入队/消费可追溯。
- `user_text` 入队即打 `ts`（**入队时刻**——用户消息 ts 单源，0.26.1；
  已有 ts 一律不覆盖）——payload 随消息透传至 finalize（stamp 不重写）。
- **queue_wait（T4 / PLAN-000454）**：业务条目入队打 `enqueued_mono` 单调时刻
  （`enqueued_at` wall 只供展示/审计，**不得**用于计算时长）；消费点
  （`claim_head` / `process_next`）用单调时钟算出 `queue_wait_ms`，并在调用
  handler 前写入该条 payload 的 `queue_wait_ms`（入队→消费等待的唯一
  来源）。控制消息即时派发、不入业务队列，不计算、不写入。
- **禁止**：工具/模型向队列塞 `confirm` 或伪造 `user_text`——本模块不对工具
  暴露（无工具 API）；`confirm` payload 由批准交互（展示层）构造。
- 缓存：纯运行期对象——不改 system/tools 字节。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from deeparche.orch.messages import utc_now_iso

# 消息类型（语义全集——名称即契约；CONTRACT/文档同源）
KIND_USER_TEXT = "user_text"
KIND_COMMAND = "command"
KIND_CONFIRM = "confirm"
KIND_CANCEL = "cancel"
BUSINESS_KINDS = (KIND_USER_TEXT, KIND_COMMAND)
CONTROL_KINDS = (KIND_CONFIRM, KIND_CANCEL)
ALL_KINDS = BUSINESS_KINDS + CONTROL_KINDS

DEFAULT_MAX_DEPTH = 64
QUEUE_LIST_DEFAULT_LIMIT = 50
QUEUE_LIST_MAX_LIMIT = 500


def validate_queue_list_limit(limit: Any) -> int:
    """队列分页 limit 校验（正整数 + 硬上限；limit<=0/非法类型拒绝）。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    if limit > QUEUE_LIST_MAX_LIMIT:
        raise ValueError(
            f"limit 不能超过 {QUEUE_LIST_MAX_LIMIT}：{limit}")
    return int(limit)


def payload_text(payload: dict | None) -> str:
    """条目文本（展示面单源）：`user_text` 用 `task`、`command` 用 `text`。

    payload 形状是各消费方的既有契约（不改）；展示/审计需要统一读法——
    只此一处，避免多份 `get("text")` 各自漂移。
    """
    payload = payload or {}
    return str(payload.get("text") or payload.get("task") or "")


def queue_wait_ms_since(enqueued_mono: float) -> int:
    """入队 → 消费等待毫秒（T4 / CONTRACT「queue_wait 单调时钟」）。

    只用 `time.monotonic()` 计算（wall 跳变不进入 duration）；调用点是
    `claim_head` / `process_next`（条目离开 pending 的时刻）。
    """
    return int(round((time.monotonic() - float(enqueued_mono)) * 1000))


#: payload 单源投影辅助（`QueueItemInfo` 附件/媒体摘要）。
def _payload_value(row: Any, key: str) -> Any:
    if isinstance(row, dict):
        return row.get(key)
    return getattr(row, key, None)


def attachment_summaries(payload: dict | None) -> tuple[dict, ...]:
    """payload `attachments` → 只读摘要（不暴露 workspace 路径/内部对象）。"""
    raw = (payload or {}).get("attachments")
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[dict] = []
    for row in raw:
        attachment_id = str(_payload_value(row, "attachment_id") or "")
        if not attachment_id:
            continue
        size = _payload_value(row, "size_bytes")
        out.append({
            "attachment_id": attachment_id,
            "display_name": str(_payload_value(row, "display_name") or ""),
            "media_type": str(_payload_value(row, "media_type") or ""),
            "size_bytes": (int(size) if isinstance(size, int)
                           and not isinstance(size, bool) else 0),
            "status": str(_payload_value(row, "status") or ""),
        })
    return tuple(out)


def media_part_summaries(payload: dict | None) -> tuple[dict, ...]:
    """payload `media_parts` → 只读摘要（type/mime；不含 base64/路径）。"""
    raw = (payload or {}).get("media_parts")
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[dict] = []
    for part in raw:
        out.append({
            "type": str(_payload_value(part, "type") or ""),
            "mime_type": str(_payload_value(part, "mime_type") or ""),
        })
    return tuple(out)

_COMPLETED_KEEP = 64  # 完成条目保留数（process_until 查询窗口——有界）


@dataclass
class InputHandlers:
    """消费方注入的业务动作（**既有路径**——队列零业务）。

    每个 handler 收 payload dict，返回任意结果（控制消息的结果回传调用方）。
    未提供某类 handler → 该类消息入队即拒绝（可见错误——不静默）。
    handler 内的异常处理保持各自既有语义（队列标记完成并重抛）。
    """

    user_text: Callable[[dict], Any] | None = None
    command: Callable[[dict], Any] | None = None
    confirm: Callable[[dict], Any] | None = None
    cancel: Callable[[dict], Any] | None = None

    def get(self, kind: str) -> Callable[[dict], Any] | None:
        return {
            KIND_USER_TEXT: self.user_text,
            KIND_COMMAND: self.command,
            KIND_CONFIRM: self.confirm,
            KIND_CANCEL: self.cancel,
        }.get(kind)


@dataclass
class EnqueueResult:
    """入队结果（可见语义——调用方据此等待/报错）。

    Attributes:
        accepted: 是否受理（False = 拒绝——见 error）
        error: 拒绝原因（可见；None = 受理）
        item_id: 受理业务条目 id（供 `process_until` 等待自己的结果）
        result: **控制消息**即时派发的返回值（业务消息为 None）
        queued: True = 已入队待消费（业务）；False = 即时派发（控制）
        ts: 业务条目入队时刻（ISO8601 UTC 显式 Z——0.26.1 用户消息 ts 单源；
            None = 控制消息/拒绝/非 user_text）
    """

    accepted: bool
    error: str | None = None
    item_id: str | None = None
    result: Any = None
    queued: bool = False
    ts: str | None = None


@dataclass
class _Item:
    item_id: str
    kind: str
    payload: dict
    source: str
    enqueued_at: float = field(default_factory=time.time)
    enqueued_mono: float = field(default_factory=time.monotonic)
    ts: str = ""
    seq: int = 0
    result: Any = None
    error: str | None = None

@dataclass
class ClaimResult:
    """指定队首条目的原子认领结果（`InputQueue.claim_head`）。

    accepted=True：条目已从 pending 原子弹出并置 in_flight（**同一 `_lock`**）；
    调用方必须且只能经 `process_claimed` 完成它（finally 清 in_flight/写
    completed/审计/释放单消费者锁）。accepted=False：`reason` ∈
    {"in_flight", "not_head", "missing", "consumer_busy", "closed"}——队列未被
    消费（**不消费任何其他条目**）。

    `queue_wait_ms` 是认领时刻用单调时钟算出的入队→消费等待（T4；业务条目
    必有；拒绝/控制消息无此路径 = None）。
    """

    accepted: bool
    item_id: str = ""
    kind: str = ""
    text: str = ""
    source: str = ""
    enqueued_at: float = 0.0
    queue_wait_ms: int | None = None
    ts: str = ""
    reason: str = ""
    error: str = ""
    _item: "_Item | None" = field(default=None, repr=False, compare=False)
    _done: bool = field(default=False, repr=False, compare=False)


@dataclass(frozen=True)
class ItemResult:
    """`process_item` 结果（原子认领 + 执行；不消费非目标条目）。

    accepted=False：未受理（reason/error 可见）；accepted=True 且 error=""
    = handler 正常完成；accepted=True 且 error 非空 = handler 抛错（已记录）。
    """

    accepted: bool
    item_id: str = ""
    kind: str = ""
    ts: str = ""
    result: Any = None
    error: str = ""
    reason: str = ""

class InputQueue:
    """单会话输入队列（线程安全——业务 FIFO + 控制即时派发）。

    Args:
        handlers: 消费方业务动作（InputHandlers——既有路径）
        max_depth: 业务队列深度上限（超限拒绝——默认 64）
        on_event: 可选审计回调 (event: str, payload: dict)——"enqueue"/
            "reject"/"control"/"consumed"（source 可追溯；None = 关闭）
    """

    def __init__(self, handlers: InputHandlers, *,
                 max_depth: int = DEFAULT_MAX_DEPTH,
                 on_event: Callable[[str, dict], None] | None = None) -> None:
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) \
                or max_depth <= 0:
            raise ValueError(f"max_depth 必须是正整数——实际: {max_depth!r}")
        self._handlers = handlers
        self._max_depth = max_depth
        self._on_event = on_event
        self._lock = threading.Lock()          # 队列状态（入队/取件/完成表）
        self._process_lock = threading.Lock()  # 单消费者（串行执行）
        self._pending: deque = deque()
        self._completed: deque = deque(maxlen=_COMPLETED_KEEP)
        self._inflight: _Item | None = None
        self._seq = 0
        self.instance_id = uuid.uuid4().hex
        # 关闭 = 会话所有权已转移：pending 丢弃、in_flight 仍由执行层完成。
        self._closed = False

    # ------------------------------------------------------------------
    # 入队（唯一业务入口）
    # ------------------------------------------------------------------

    def enqueue(self, kind: str, payload: dict | None = None, *,
                source: str) -> EnqueueResult:
        """入队一条输入（业务排队 / 控制即时派发）。

        Args:
            kind: ALL_KINDS 之一
            payload: 业务参数（user_text/command: {"text": ...}；
                confirm/cancel: 展示层构造的控制上下文）
            source: 来源标签（必填非空——如 "cli"/"api"）

        Returns:
            EnqueueResult（accepted/error/item_id/result/queued）
        """
        if kind not in ALL_KINDS:
            return EnqueueResult(False, f"未知 kind: {kind!r}"
                                        f"（可选: {' / '.join(ALL_KINDS)}）")
        if not str(source or "").strip():
            return EnqueueResult(False, "source 必填（来源标签）")
        handler = self._handlers.get(kind)
        if handler is None:
            return EnqueueResult(False, f"未安装 {kind} handler（消费方未接线）")
        payload = dict(payload or {})
        source = str(source).strip()

        with self._lock:
            if self._closed:
                return EnqueueResult(
                    False, "输入队列已关闭（会话已切换——输入不进入旧会话）")

        # 0.26.1（S1b 语义修正）：user_text 入队即打 ts（**发送/入队时刻**——
        # 用户消息 ts 单源）。调用方可预置（展示面事件需先于消费取值）；
        # **已有一律不覆盖**（setdefault——与 stamp_message 同纪律）。
        if kind == KIND_USER_TEXT:
            payload.setdefault("ts", utc_now_iso())
        # R2（PLAN-000416 §12）：条目自身保留受理时刻 ts——user_text 用 payload
        # 单源（已有值不覆盖）；command 不注入 payload，但条目同样有真实 ts
        # （queue.get/list_items/drive.accepted 不得用空字符串冒充）。
        if kind == KIND_USER_TEXT:
            item_ts = str(payload.get("ts") or "") or utc_now_iso()
        else:
            item_ts = utc_now_iso()

        if kind in CONTROL_KINDS:
            # 控制消息：即时派发（进行中回合的延续——不入队；避免死锁）
            self._emit("control", {"kind": kind, "source": source})
            return EnqueueResult(True, result=handler(payload), queued=False)

        with self._lock:
            if len(self._pending) >= self._max_depth:
                self._emit("reject", {"kind": kind, "source": source,
                                      "reason": "depth"})
                return EnqueueResult(
                    False, "输入队列已满（超过 max_depth）——请等待在途输入"
                           "完成（FIFO 排队策略；超限拒绝不静默丢弃）")
            self._seq += 1
            item = _Item(item_id=f"in-{self._seq}", kind=kind,
                         payload=payload, source=source, ts=item_ts,
                         seq=self._seq)
            self._pending.append(item)
            depth = len(self._pending)
        self._emit("enqueue", {"kind": kind, "source": source,
                               "item_id": item.item_id, "depth": depth})
        return EnqueueResult(True, item_id=item.item_id, queued=True,
                             ts=str(payload.get("ts") or ""))

    # ------------------------------------------------------------------
    # 消费（单消费者——串行执行）
    # ------------------------------------------------------------------

    def process_next(self, *, block: bool = False,
                     timeout: float | None = None) -> bool:
        """消费一条业务消息（有则 True；空则 False）。

        Args:
            block: True = 等待（timeout 上限）；False = 立即返回
            timeout: block 模式的等待上限秒（None = 一直等）
        """
        deadline = None if timeout is None else time.time() + timeout
        with self._process_lock:
            item: _Item | None = None
            queue_wait_ms: int | None = None
            while item is None:
                with self._lock:
                    if self._closed:
                        return False
                    if self._pending:
                        item = self._pending.popleft()
                        self._inflight = item
                        # T4：离开 pending 的时刻即消费点——单调时钟算等待。
                        queue_wait_ms = queue_wait_ms_since(item.enqueued_mono)
                if item is not None:
                    # W-UI4a（2026-09-26）：消费开始审计（弹出即发）——
                    # 展示层据此把「排队中」转「执行中」（不制造假并行）
                    # 0.26.1：携带入队时刻 ts（展示面事件链 ts 单源）
                    self._emit("start", {
                        "kind": item.kind, "source": item.source,
                        "item_id": item.item_id,
                        "text": payload_text(item.payload),
                        "ts": str(item.payload.get("ts") or "")})
                    break
                if not block:
                    return False
                if deadline is not None and time.time() >= deadline:
                    return False
                time.sleep(0.01)
            # T4：queue_wait 由队列写入条目 payload（handler 的既有契约不变；
            # 值恒来自单调时钟，调用方预置值不生效）。
            if queue_wait_ms is not None:
                item.payload["queue_wait_ms"] = queue_wait_ms
            try:
                handler = self._handlers.get(item.kind)
                item.result = handler(item.payload) if handler else None
            except Exception as exc:
                item.error = f"{type(exc).__name__}: {exc}"
                raise            # 既有异常语义保持（handler 各自处理策略）
            finally:
                with self._lock:
                    self._inflight = None
                    self._completed.append(item)
                self._emit("consumed", {"kind": item.kind,
                                        "source": item.source,
                                        "item_id": item.item_id,
                                        "error": item.error})
            return True

    def process_all(self) -> list:
        """消费到队空（CLI REPL 主循环用——同步语义）。

        Returns:
            每条业务消息的 handler 返回值（按 FIFO 顺序）
        """
        results: list = []
        while self.process_next():
            with self._lock:
                results.append(self._completed[-1].result)
        return results

    def process_until(self, item_id: str, *,
                      timeout: float | None = None,
                      drain: bool = False) -> Any:
        """消费直到**指定条目**完成（服务面 run()：等待自己那条的结果）。

        Args:
            item_id: 目标条目 id（返回它的 handler 返回值）
            timeout: 等待上限秒（None = 不限）；超时未见该条目 → None
            drain: True = 目标条目完成后**继续消费到队空**（默认 False）。

        `drain` 为什么存在（2026-10-13 A4）：handler 在**回合边界**可能入队
        下一条业务消息（如 goal 续跑 `source="continuation"`）——"只等到目标
        条目"会让新条目留在 pending，服务面长驻进程里**没人消费** ⇒
        "回合间自动续跑"永不发生。`drain=True` 与 CLI REPL 的 `process_all()`
        **同语义**（队空才停）⇒ 两条面共用同一队列消费语义（**路径单一**）。
        默认 False = 既有行为逐字不变（零回归）。

        Returns:
            handler 返回值；超时未见该条目 → None（调用方据此可见地处理）。
        """
        deadline = None if timeout is None else time.time() + timeout
        while True:
            # 目标条目完成判定与 `drain` 循环**必须在锁外**：`process_next` 自身
            # 要取 `self._lock`（非可重入）——在锁内调用会**自锁死**（2026-10-13
            # 实测：drain=True 首个用例即挂起）。
            found: _Item | None = None
            with self._lock:
                for item in self._completed:
                    if item.item_id == item_id:
                        found = item
                        break
                closed = self._closed
                flying = self._inflight
            if found is not None:
                if drain:
                    # 把队列里**已入队的后续条目**跑完（续跑回合真正执行；
                    # 无条目 ⇒ 立即返回 False）
                    while self.process_next():
                        pass
                return found.result
            if closed and (flying is None or flying.item_id != item_id):
                # 队列已关闭且目标既不在 completed 也不在 in_flight：
                # 条目已被会话切换丢弃——不再空等（可见 None）。
                return None
            if deadline is not None and time.time() >= deadline:
                return None
            if not self.process_next(block=True, timeout=0.05):
                time.sleep(0.01)

    # ------------------------------------------------------------------
    # 原子认领（turn.drive 单源——队首校验 + 置 in_flight 同一 `_lock`）
    # ------------------------------------------------------------------

    @staticmethod
    def _claim_reject(item_id: str, reason: str, error: str) -> ClaimResult:
        return ClaimResult(False, item_id=item_id, reason=reason, error=error)

    def claim_head(self, item_id: str) -> ClaimResult:
        """原子认领 pending FIFO 队首（不消费任何非目标条目）。

        在**同一把 `_lock`** 内验证"pending 队首 == item_id 且无 in_flight"，
        通过即弹出并置 `_inflight`——从校验到在途标记之间不允许其他消费者
        插入（`_process_lock` 非阻塞取得；已有消费者 → consumer_busy）。

        Returns:
            ClaimResult（accepted/reason/item_id/kind/ts/...）。
            非队首/不存在/在途/消费者忙 → accepted=False + 结构化 reason；
            pending 队列保持原状（**不消费其他条目**）。
        """
        needle = str(item_id or "")
        # 先看 in_flight（另一个消费者可能在 handler 内持锁）：稳定报告
        # "in_flight"，而不是笼统的 consumer_busy。
        with self._lock:
            flying = self._inflight
        if flying is not None:
            return self._claim_reject(
                needle, "in_flight",
                f"输入条目已在消费：{flying.item_id}")
        if not self._process_lock.acquire(blocking=False):
            return self._claim_reject(
                needle, "consumer_busy",
                "输入队列已有消费者在运行（单消费者——不并发消费）")
        reject: ClaimResult | None = None
        item: _Item | None = None
        queue_wait_ms: int | None = None
        try:
            with self._lock:
                if self._closed:
                    reject = self._claim_reject(
                        needle, "closed",
                        "输入队列已关闭（会话已切换）")
                elif self._inflight is not None:
                    reject = self._claim_reject(
                        needle, "in_flight",
                        f"输入条目已在消费：{self._inflight.item_id}")
                elif not self._pending:
                    reject = self._claim_reject(
                        needle, "missing", "输入队列为空")
                elif self._pending[0].item_id != needle:
                    reject = self._claim_reject(
                        needle, "not_head",
                        f"只能消费 FIFO 队首（当前队首："
                        f"{self._pending[0].item_id}）")
                else:
                    item = self._pending.popleft()
                    self._inflight = item
                    # T4：认领时刻 = 离开 pending 的消费点——单调时钟算等待。
                    queue_wait_ms = queue_wait_ms_since(item.enqueued_mono)
        except BaseException:
            self._process_lock.release()
            raise
        if reject is not None or item is None:
            self._process_lock.release()
            return reject or self._claim_reject(
                needle, "missing", "输入队列为空")
        return ClaimResult(
            True, item_id=item.item_id, kind=item.kind,
            text=payload_text(item.payload), source=item.source,
            enqueued_at=item.enqueued_at, queue_wait_ms=queue_wait_ms,
            ts=item.ts, _item=item)

    def process_claimed(self, claim: ClaimResult, *,
                        drain: bool = False) -> Any:
        """执行**已原子认领**的条目（只由 `claim_head` 持有者调用）。

        handler 在锁外执行（既有业务零复制）；finally 统一清 in_flight、
        写 completed、发 consumed 审计并释放单消费者锁。`drain=True` 与
        `process_until(drain=True)` 同语义（目标完成后继续消费到队空）。
        """
        item = claim._item
        if not claim.accepted or item is None or claim._done:
            raise ValueError("process_claimed 需要未完成的已认领结果")
        claim._done = True
        try:
            # W-UI4a：消费开始审计（弹出即发）——展示层据此把「排队中」转
            # 「执行中」；R2：携带条目真实 ts（不再用空字符串占位）。
            self._emit("start", {
                "kind": item.kind, "source": item.source,
                "item_id": item.item_id,
                "text": payload_text(item.payload),
                "ts": item.ts})
            # T4：认领时已用单调时钟算出的 queue_wait 写入条目 payload
            # （handler 的既有契约不变；不写平台事件/物理存储）。
            if claim.queue_wait_ms is not None:
                item.payload["queue_wait_ms"] = claim.queue_wait_ms
            handler = self._handlers.get(item.kind)
            item.result = handler(item.payload) if handler else None
        except Exception as exc:
            item.error = f"{type(exc).__name__}: {exc}"
            raise            # 既有异常语义保持（handler 各自处理策略）
        finally:
            with self._lock:
                if self._inflight is item:
                    self._inflight = None
                self._completed.append(item)
            self._emit("consumed", {"kind": item.kind,
                                    "source": item.source,
                                    "item_id": item.item_id,
                                    "error": item.error})
            self._process_lock.release()
        if drain:
            while self.process_next():
                pass
        return item.result

    def abandon_claim(self, claim: ClaimResult) -> None:
        """把**未执行**的认领条目归还队首（认领方 setup 失败时用；幂等）。

        已执行（`process_claimed` 进入过）的认领不做任何事——完成语义单调。
        """
        item = claim._item
        if not claim.accepted or item is None or claim._done:
            return
        claim._done = True
        with self._lock:
            if self._inflight is item:
                self._inflight = None
            self._pending.appendleft(item)
        self._process_lock.release()

    def process_item(self, item_id: str, *, drain: bool = False) -> ItemResult:
        """原子消费指定 FIFO 队首条目（`claim_head` + `process_claimed` 单源）。

        非队首/不存在/在途/消费者忙 → accepted=False + 结构化 reason，
        **不消费其他条目**；handler 异常 → accepted=True + error（已记录）。
        """
        claim = self.claim_head(item_id)
        if not claim.accepted:
            return ItemResult(
                False, item_id=str(item_id or ""),
                error=claim.error, reason=claim.reason)
        try:
            value = self.process_claimed(claim, drain=drain)
        except Exception as exc:
            return ItemResult(
                True, item_id=claim.item_id, kind=claim.kind, ts=claim.ts,
                result=None, error=f"{type(exc).__name__}: {exc}")
        return ItemResult(
            True, item_id=claim.item_id, kind=claim.kind, ts=claim.ts,
            result=value)

    # ------------------------------------------------------------------
    # 队列观测 / 待处理管理（W-UI4a 2026-09-26——仅 pending 业务项）
    # ------------------------------------------------------------------

    def set_event_sink(self, on_event: Callable[[str, dict], None] | None) -> None:
        """安装/替换审计回调（展示层接线——可选；None = 关闭）。

        审计事件：enqueue / reject / control / start（消费开始）/
        consumed / queue_update / queue_remove。回调异常不阻断输入。
        """
        self._on_event = on_event

    def list_pending(self) -> list[dict]:
        """待消费业务条目快照（控制消息**不在列表**——即时派发不入队）。

        Returns:
            [{item_id, kind, text, source, enqueued_at, ts}, ...]（FIFO 顺序）
        """
        with self._lock:
            return [{"item_id": it.item_id, "kind": it.kind,
                     "text": payload_text(it.payload),
                     "source": it.source, "enqueued_at": it.enqueued_at,
                     "ts": it.ts}
                    for it in self._pending]

    def pending_page(
            self, *, limit: int,
            after_key: tuple[int, str] | None = None,
    ) -> tuple[list[tuple[tuple[int, str], dict]], bool, int]:
        """有界 pending 投影页（keyset：入队序 seq + item_id；不复制队列）。

        Returns:
            ([(key, projection), ...], has_more, depth)；
            `key=(seq, item_id)` 为稳定 keyset，`depth` 为精确 pending 总数。
        """
        size = validate_queue_list_limit(limit)
        with self._lock:
            depth = len(self._pending)
            rows: list[tuple[tuple[int, str], dict]] = []
            has_more = False
            for item in self._pending:
                key = (item.seq, item.item_id)
                if after_key is not None and key <= after_key:
                    continue
                if len(rows) >= size:
                    has_more = True
                    break
                rows.append((key, self._item_projection(item)))
            return rows, has_more, depth

    @property
    def in_flight_item(self) -> dict | None:
        """在途业务条目（展示面——含文本与入队 ts；None = 空闲）。"""
        with self._lock:
            it = self._inflight
            if it is None:
                return None
            return {"item_id": it.item_id, "kind": it.kind,
                    "text": payload_text(it.payload),
                    "source": it.source, "enqueued_at": it.enqueued_at,
                    "ts": it.ts}

    def update_text(self, item_id: str, text: str) -> bool:
        """改待消费业务条目文本（**仅 pending**；in_flight/未找到/空文本 → False）。

        返回 False = 拒绝（调用方据此可见报错——不静默丢失编辑）。
        """
        text = str(text or "")
        if not text.strip():
            return False
        hit = None
        with self._lock:
            if self._inflight is not None \
                    and self._inflight.item_id == item_id:
                return False                     # 在途拒绝（需 cancel 语义另议）
            for it in self._pending:
                if it.item_id == item_id and it.kind in BUSINESS_KINDS:
                    it.payload["text"] = text
                    # user_text 的既有 handler 读 `task`（payload_text 读
                    # `text`）：两键同步，编辑才真正作用于待执行回合。
                    if it.kind == KIND_USER_TEXT:
                        it.payload["task"] = text
                    hit = it
                    break
        if hit is None:
            return False
        self._emit("queue_update", {"item_id": hit.item_id, "kind": hit.kind})
        return True

    def remove(self, item_id: str) -> bool:
        """删待消费业务条目（**仅 pending**；in_flight/未找到 → False）。"""
        hit = None
        with self._lock:
            if self._inflight is not None \
                    and self._inflight.item_id == item_id:
                return False
            for it in list(self._pending):
                if it.item_id == item_id and it.kind in BUSINESS_KINDS:
                    self._pending.remove(it)
                    hit = it
                    break
        if hit is None:
            return False
        self._emit("queue_remove", {"item_id": hit.item_id, "kind": hit.kind})
        return True

    def clear_pending(self) -> int:
        """清空待消费业务条目（**保留 in_flight**；返回移除数）。

        最小方法：不改 FIFO/控制消息语义；逐条复用既有 `queue_remove`
        审计事件，调用方据此可见清空结果。
        """
        with self._lock:
            removed = list(self._pending)
            self._pending.clear()
        for it in removed:
            self._emit("queue_remove", {"item_id": it.item_id,
                                        "kind": it.kind})
        return len(removed)

    def close(self, *, drop_pending: bool = True) -> int:
        """关闭队列（会话所有权转移；幂等）。

        语义（PLAN-000417 T1）：`pending` 属于旧会话——默认丢弃（不迁移）；
        `in_flight` 条目已出队并进入执行层，**不取消、不等待**，由当前
        执行路径自然完成。关闭后新的业务入队可见拒绝。

        Returns:
            本次丢弃的 pending 条目数（重复 close = 0）。
        """
        with self._lock:
            if self._closed:
                return 0
            self._closed = True
            removed = list(self._pending) if drop_pending else []
            if drop_pending:
                self._pending.clear()
        for it in removed:
            self._emit("queue_remove", {"item_id": it.item_id,
                                        "kind": it.kind})
        return len(removed)

    @property
    def closed(self) -> bool:
        """队列是否已关闭（会话已切换）。"""
        with self._lock:
            return self._closed

    # ------------------------------------------------------------------
    # 只读投影（QueueItemInfo 单源：payload → attachments/media_parts 摘要）
    # ------------------------------------------------------------------

    @staticmethod
    def _item_projection(item: _Item) -> dict:
        return {
            "item_id": item.item_id,
            "kind": item.kind,
            "text": payload_text(item.payload),
            "source": item.source,
            "enqueued_at": item.enqueued_at,
            "ts": item.ts,
            "attachments": attachment_summaries(item.payload),
            "media_parts": media_part_summaries(item.payload),
        }

    def item_projection(self, item_id: str) -> dict | None:
        """按 id 取条目投影（pending + in_flight；未找到 = None）。"""
        needle = str(item_id or "")
        with self._lock:
            if self._inflight is not None \
                    and self._inflight.item_id == needle:
                return self._item_projection(self._inflight)
            for it in self._pending:
                if it.item_id == needle:
                    return self._item_projection(it)
        return None

    @property
    def depth(self) -> int:
        """待消费业务消息数。"""
        with self._lock:
            return len(self._pending)

    @property
    def in_flight(self) -> str | None:
        """在途业务消息 id（None = 空闲）——单会话串行证据。"""
        with self._lock:
            return self._inflight.item_id if self._inflight else None

    @property
    def max_depth(self) -> int:
        return self._max_depth

    def _emit(self, event: str, payload: dict) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event, payload)
            except Exception:
                pass  # 审计失败不阻断输入（与审批审计同纪律）
