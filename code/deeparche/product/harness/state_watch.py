"""Harness 只读 State Watch（进程级共享 Hub：`.state/` 变化订阅）。

本模块是**产品层只读订阅 facade**，观察工具自持的会话 `.state/` 落盘状态：

    <sessions_dir>/<session_id>/.state/<namespace>.json

边界（PLAN-000470 / OUT-000790）：

- 只读；没有 write/delete，不产生模型事件，不自动推送 WebUI（客户端自行
  消费变更迭代器）；
- **进程级共享 Hub**：一个进程一个轮询线程（不是每订阅一个线程）；订阅
  key = canonical 会话 `.state` 目录 + namespace filter；`work_dir` 只是会话
  存储根，不是订阅 key；同 work_dir 的多进程各自独立 Hub，只共享文件系统；
- 每 tick 每个有订阅的会话只 scan 一次；revision 差异 fanout 给该会话的
  各订阅；单会话扫描失败只 fail 该会话的订阅，不杀 Hub；
- 每订阅可带独立 `validity_check`：每 tick 扫描前校验该订阅绑定的会话/
  句柄生命周期；失效时只让该订阅收到 `HarnessError` 并停止（不杀兄弟
  订阅/其他会话），不自动 rebind；无 validator 的通用 Hub 订阅保持原行为；
- 每订阅独立 snapshot/baseline，新订阅在注册时**立即**建立 baseline；
- 无订阅者 → 轮询线程停止（Hub 实例保留，下一次订阅可重启）；
- 每订阅队列按 namespace coalesce（只保留最新待发变更），慢消费者不阻塞
  Hub；
- 事件**不含完整 data**：`snapshot` 只给元数据（`StateRecord.data=None`），
  `updated`/`deleted` 只给 namespace/revision/信封元数据；客户端按 revision
  再 `read`；
- 首项是 `snapshot`（`include_initial=True` 时）；随后是 `updated`/`deleted`；
  snapshot 与 baseline 之间的变化按 revision 去重后作为 `updated`；
- revision 去重：同一 namespace 的 revision 未变不重复发；快速连续写合并为
  每个 namespace 的最新一条待发变更。

资源保护（保护线，不是正常限流）：

- 进程级 `StateWatchConfig`：`max_subscriptions=8192`、`max_sessions=1024`、
  `poll_interval_s=0.5`（默认间隔不再 100ms）；具名常量单源；
- 超限 ⇒ `HarnessError("state_watch_limit")`，`details` 含
  `current`/`max`/`scope`（`subscriptions` 或 `sessions`）；已有订阅继续工作；
- 接近上限 warning 每个维度只发一次；
- 配置解析/校验单点：`StateWatchConfig.__post_init__`；TOML 解析在
  `product.orch.config.resolve_state_watch_config`（用户级 `[state_watch]`），
  显式注入 `StateWatchConfig` 供测试/嵌入宿主使用。

扫描失败（如可见文件损坏）⇒ 该会话的订阅收到 `HarnessError`（错误码沿用
R1 的 `state_corrupt`），该会话订阅停止；其他会话不受影响。
"""

from __future__ import annotations

import math
import threading
import time
import warnings
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterator, Mapping

from deeparche.product.harness.contracts import HarnessError, SessionRef

if TYPE_CHECKING:
    from deeparche.product.harness.state_access import StateRecord

__all__ = [
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_MAX_SUBSCRIPTIONS",
    "DEFAULT_POLL_INTERVAL_S",
    "StateChange",
    "StateWatch",
    "StateWatchConfig",
    "StateWatchHub",
    "get_default_state_watch_hub",
    "reset_for_tests",
]

#: 进程级订阅总数保护线（多个 session/namespace 合计）。
DEFAULT_MAX_SUBSCRIPTIONS = 8192

#: 进程级 distinct session 保护线（实际参与扫描的会话数）。
DEFAULT_MAX_SESSIONS = 1024

#: 默认轮询间隔（秒）。`.state/` 是小型目录；500ms 对 UI 足够且开销低。
DEFAULT_POLL_INTERVAL_S = 0.5

#: 接近保护线的告警阈值比例（超过该比例时发一次 warning）。
LIMIT_WARNING_RATIO = 0.9

#: Hub 轮询线程名（测试/诊断按此前缀识别）。
HUB_THREAD_NAME = "state-watch-hub"

#: 单次 close() 等待轮询线程退出的上限（扫描很快，2s 仅作兜底）。
_CLOSE_JOIN_TIMEOUT = 2.0

_KIND_SNAPSHOT = "snapshot"
_KIND_UPDATED = "updated"
_KIND_DELETED = "deleted"


@dataclass(frozen=True)
class StateWatchConfig:
    """进程级 StateWatchHub 配置（默认值单源 + 校验单点）。

    TOML 键见用户级 `~/.deeparche/deeparche.toml` 的 `[state_watch]` 节；
    `work_dir` 本地配置不是进程级 Hub 的第二真源。显式构造本对象可覆盖
    默认值（测试/嵌入式宿主）。
    """

    max_subscriptions: int = DEFAULT_MAX_SUBSCRIPTIONS
    max_sessions: int = DEFAULT_MAX_SESSIONS
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S

    def __post_init__(self) -> None:
        _require_positive_int("max_subscriptions", self.max_subscriptions)
        _require_positive_int("max_sessions", self.max_sessions)
        interval = self.poll_interval_s
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise ValueError(
                "[state_watch].poll_interval_s 必须是正数，"
                f"实际 {type(interval).__name__}: {interval!r}")
        interval = float(interval)
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError(
                "[state_watch].poll_interval_s 必须是有限正数，"
                f"实际 {self.poll_interval_s!r}")
        object.__setattr__(self, "poll_interval_s", interval)


def _require_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"[state_watch].{name} 必须是正整数，"
            f"实际 {type(value).__name__}: {value!r}")
    if value < 1:
        raise ValueError(
            f"[state_watch].{name} 必须 >= 1，实际 {value}")
    return value


@dataclass(frozen=True)
class StateChange:
    """一次 `.state/` 变化事件（**不含完整 data**）。

    - `kind="snapshot"`：首项（仅 `include_initial=True`）。`records` 是当时
      全部被订阅 namespace 的元数据（`StateRecord.data=None`，按 namespace
      升序）；其余字段为空。
    - `kind="updated"`：namespace 出现或 revision 变化；带该次扫描到的
      元数据（`schema`/`updated_at`/`size_bytes`/`revision`），`data=None`。
      `records` 为空。
    - `kind="deleted"`：namespace 消失；只带 `namespace`，其余元数据为空
      （没有可读的 revision）。

    客户端收到 `updated` 后按 `namespace` + `revision` 调 `read` 取完整数据。
    """

    kind: str
    namespace: str = ""
    schema: str = ""
    updated_at: float = 0.0
    size_bytes: int = 0
    revision: str = ""
    records: tuple["StateRecord", ...] = ()


@dataclass(frozen=True)
class _SubscriptionKey:
    """订阅 key：canonical 会话 `.state` 目录 + namespace filter。"""

    session_state_dir: str
    namespaces: tuple[str, ...] | None

    def __str__(self) -> str:
        return f"{self.session_state_dir}|{self.namespaces}"


class StateWatch:
    """单个会话 `.state/` 的只读订阅句柄（迭代器 + 显式 `close()`）。

    由 `StateWatchHub.subscribe()` 创建；**不再自己起线程**。生命周期：

    1. 注册时同步建立 snapshot/baseline（不等下一 tick）；
    2. 变化由进程级 Hub 轮询 fanout 到本订阅的队列；
    3. `close()`（幂等、可作上下文管理器）只从 Hub unsubscribe；已排队的
       变更仍可读取，读完后迭代结束；
    4. 对象被回收时自动 unsubscribe；没有订阅者时 Hub 轮询线程停止。

    线程安全：`next()` 可由单个消费线程调用；`close()` 可从任意线程调用。
    """

    def __init__(self, subscription: "_Subscription") -> None:
        self._subscription = subscription
        self.session_ref = subscription.session_ref
        self.namespaces = subscription.namespaces

    # ---- 公共生命周期/读取面 ----

    @property
    def closed(self) -> bool:
        """是否已停止订阅（不表示队列已读空）。"""
        return self._subscription.closed

    def next(self, timeout: float | None = None) -> StateChange:
        """取下一项变更（阻塞直到有事件/关闭/出错）。

        Args:
            timeout: 最多等待秒数；`None` 表示一直等。

        Raises:
            TimeoutError: 超时仍无变更。
            HarnessError: 扫描失败（如 `state_corrupt`）或订阅绑定的
                handle/session 生命周期失效（如 `read_only_live_unavailable` /
                `stale_generation` / `permission_denied` /
                `session_not_found`）；之后 watch 已关闭。
            StopIteration: 已关闭且队列读空。
        """
        return self._subscription.next(timeout)

    def close(self) -> None:
        """停止订阅（幂等；队列保留，可继续读完）。"""
        self._subscription.close()
        hub = self._subscription.hub()
        if hub is not None:
            hub.unsubscribe(self._subscription)

    def __iter__(self) -> Iterator[StateChange]:
        return self

    def __next__(self) -> StateChange:
        return self.next()

    def __enter__(self) -> "StateWatch":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        # 无订阅者不轮询：对象被回收时自动 unsubscribe；不做 join。
        try:
            self.close()
        except Exception:                                    # noqa: BLE001
            pass


class StateWatchHub:
    """进程级共享 `.state/` 轮询 Hub（一个线程，多会话/多订阅）。

    启动/停止：

    - 首次订阅启动轮询线程；最后一个订阅关闭后线程停止；
    - 停止后再次订阅会重启线程（实例可复用）；
    - `close()` 关闭 Hub 并停止所有订阅（此后 `subscribe` 报
      `state_watch_closed`）。

    线程安全：订阅/退订/关闭可从任意线程调用。
    """

    def __init__(self, config: StateWatchConfig | None = None) -> None:
        if config is None:
            config = StateWatchConfig()
        if not isinstance(config, StateWatchConfig):
            raise TypeError(
                "config 必须是 StateWatchConfig 或 None，"
                f"实际 {type(config).__name__}")
        self._config = config
        self._cond = threading.Condition(threading.RLock())
        self._groups: dict[str, _SessionGroup] = {}
        self._subscription_count = 0
        self._thread: threading.Thread | None = None
        self._closed = False
        self._warned_subscriptions = False
        self._warned_sessions = False
        # 诊断计数（仅 tick 扫描；baseline 扫描不计入）。
        self._tick_count = 0
        self._scan_count = 0

    # ---- 只读诊断面 ----

    @property
    def config(self) -> StateWatchConfig:
        return self._config

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    @property
    def subscription_count(self) -> int:
        with self._cond:
            return self._subscription_count

    @property
    def session_count(self) -> int:
        with self._cond:
            return len(self._groups)

    @property
    def running(self) -> bool:
        with self._cond:
            return self._thread is not None and self._thread.is_alive()

    @property
    def tick_count(self) -> int:
        """已完成的 tick 数（诊断用）。"""
        with self._cond:
            return self._tick_count

    @property
    def scan_count(self) -> int:
        """tick 内发起的会话扫描次数（诊断用；baseline 不计入）。"""
        with self._cond:
            return self._scan_count

    def stats(self) -> dict[str, int | bool]:
        """同一时刻的诊断快照（ticks/scans/订阅数/会话数/线程状态）。"""
        with self._cond:
            return {
                "ticks": self._tick_count,
                "scans": self._scan_count,
                "subscriptions": self._subscription_count,
                "sessions": len(self._groups),
                "running": self._thread is not None
                and self._thread.is_alive(),
            }

    # ---- 订阅生命周期 ----

    def subscribe(
        self,
        scan: Callable[[], Mapping[str, "StateRecord"]],
        *,
        session_key: str,
        session_ref: SessionRef,
        namespaces: tuple[str, ...] | None = None,
        include_initial: bool = True,
        validity_check: Callable[[], None] | None = None,
    ) -> StateWatch:
        """注册一个只读订阅（立即建立 baseline；必要时启动 Hub 线程）。

        两次 baseline 扫描在 Hub 锁外执行：慢 scan 只占用该 session 的
        扫描锁，不阻塞 Hub tick 或其他订阅注册（提交时再次校验上限）。

        Args:
            scan: 该会话 `.state/` 的扫描函数（同一 session_key 复用首个
                订阅的 scan；每 tick 只调用一次）。
            session_key: canonical 会话 `.state` 目录（订阅分组 key）。
            session_ref: 公开会话引用（事件/诊断用，不参与 key）。
            namespaces: `None` = 全部顶层命名空间；否则只订阅给定集合。
            include_initial: 是否先发一项全量 `snapshot`。
            validity_check: 该订阅独立的生命周期校验回调（无参数；失败时
                抛 `HarnessError`）。每 tick 扫描前调用；失效只 fail 本订阅
                并停止，不影响同组/其他会话订阅；不自动 rebind。

        Raises:
            HarnessError: `state_watch_limit`（超出进程级保护线）、
                `state_watch_closed`（Hub 已关闭）、扫描失败（如
                `state_corrupt`）。
        """
        key_dir = str(session_key or "").strip()
        if not key_dir:
            raise ValueError("session_key 不能为空")
        if not callable(scan):
            raise ValueError("scan 必须可调用")
        if not isinstance(session_ref, SessionRef):
            raise TypeError(
                f"session_ref 必须是 SessionRef，实际 {type(session_ref).__name__}")
        if validity_check is not None and not callable(validity_check):
            raise TypeError(
                "validity_check 必须可调用或 None，"
                f"实际 {type(validity_check).__name__}")
        keys = _normalize_namespaces(namespaces)
        warning: str | None = None

        with self._cond:
            if self._closed:
                raise HarnessError(
                    "state_watch_closed",
                    "StateWatchHub 已关闭，不能新增订阅",
                    details={"closed": True})
            group = self._groups.get(key_dir)
            if group is None:
                current = len(self._groups)
                if current >= self._config.max_sessions:
                    raise _limit_error(
                        "sessions", current, self._config.max_sessions)
            if self._subscription_count >= self._config.max_subscriptions:
                raise _limit_error(
                    "subscriptions", self._subscription_count,
                    self._config.max_subscriptions)
            scan_target = group if group is not None else _SessionGroup(
                key_dir, scan)

        # baseline 扫描**不持 Hub 锁**：慢 scan 只影响该 session（同一
        # group 的 tick scan 经 _scan_lock 串行），不阻塞 tick/其他注册。
        snapshot = scan_target.scan()
        baseline = scan_target.scan()

        with self._cond:
            if self._closed:
                raise HarnessError(
                    "state_watch_closed",
                    "StateWatchHub 已关闭，不能新增订阅",
                    details={"closed": True})
            group = self._groups.get(key_dir)
            if group is None:
                current = len(self._groups)
                if current >= self._config.max_sessions:
                    raise _limit_error(
                        "sessions", current, self._config.max_sessions)
            if self._subscription_count >= self._config.max_subscriptions:
                raise _limit_error(
                    "subscriptions", self._subscription_count,
                    self._config.max_subscriptions)

            subscription = _Subscription(
                key=_SubscriptionKey(key_dir, keys),
                session_ref=session_ref,
                namespaces=keys,
                hub_ref=weakref.ref(self),
                validity_check=validity_check,
            )
            subscription.seed(snapshot, baseline, bool(include_initial))
            if group is None:
                group = scan_target
                self._groups[key_dir] = group
            group.subscriptions.append(subscription)
            self._subscription_count += 1
            try:
                self._ensure_thread_locked()
            except BaseException:
                self._detach_locked(subscription)
                raise
            warning = self._limit_warning_locked()
            self._cond.notify_all()
            return_value = StateWatch(subscription)
        if warning is not None:
            try:
                warnings.warn(warning, RuntimeWarning, stacklevel=2)
            except Exception:
                # warning 被配置为 error 时不得留下已注册的订阅。
                self.unsubscribe(subscription)
                subscription.close()
                raise
        return return_value

    def unsubscribe(self, subscription: "_Subscription") -> None:
        """移除订阅（幂等；最后一个订阅移除后 Hub 线程停止）。"""
        with self._cond:
            self._detach_locked(subscription)
            self._cond.notify_all()

    def _detach_locked(self, subscription: "_Subscription") -> None:
        key = subscription.key.session_state_dir
        group = self._groups.get(key)
        if group is None:
            return
        try:
            group.subscriptions.remove(subscription)
        except ValueError:
            return
        self._subscription_count -= 1
        if not group.subscriptions:
            self._groups.pop(key, None)

    def close(self) -> None:
        """关闭 Hub：停止轮询线程并关闭所有订阅（幂等）。"""
        with self._cond:
            if self._closed:
                return
            self._closed = True
            groups = list(self._groups.values())
            self._groups.clear()
            self._subscription_count = 0
            thread = self._thread
            self._cond.notify_all()
        for group in groups:
            for subscription in list(group.subscriptions):
                subscription.close()
            group.subscriptions.clear()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_CLOSE_JOIN_TIMEOUT)
            if not thread.is_alive():
                with self._cond:
                    if self._thread is thread:
                        self._thread = None

    # ---- 内部：线程/扫描/fanout ----

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._poll_loop, name=HUB_THREAD_NAME, daemon=True)
        self._thread = thread
        thread.start()

    def _poll_loop(self) -> None:
        while True:
            with self._cond:
                if self._closed or not self._groups:
                    self._thread = None
                    return
                groups = list(self._groups.values())
                interval = self._config.poll_interval_s
                self._tick_count += 1
            for group in groups:
                with self._cond:
                    if self._closed or self._groups.get(group.key) is not group:
                        continue
                    subscriptions = list(group.subscriptions)
                for subscription in subscriptions:
                    error = subscription.check_validity()
                    if error is not None:
                        self._fail_subscription(group, subscription, error)
                with self._cond:
                    if self._closed or self._groups.get(group.key) is not group:
                        continue
                    if not group.subscriptions:
                        continue
                    self._scan_count += 1
                try:
                    rows = group.scan()
                except Exception as exc:                 # noqa: BLE001
                    self._fail_group(group, _as_harness_error(exc))
                    continue
                with self._cond:
                    if self._closed or self._groups.get(group.key) is not group:
                        continue
                    subscriptions = list(group.subscriptions)
                for subscription in subscriptions:
                    subscription.apply(rows)
            with self._cond:
                if self._closed or not self._groups:
                    self._thread = None
                    return
                self._cond.wait(interval)

    def _fail_group(self, group: "_SessionGroup", error: HarnessError) -> None:
        """单会话扫描失败：只 fail 该会话的订阅，不杀 Hub。"""
        with self._cond:
            if self._groups.get(group.key) is not group:
                return
            self._groups.pop(group.key, None)
            subscriptions = list(group.subscriptions)
            group.subscriptions.clear()
            self._subscription_count -= len(subscriptions)
            self._cond.notify_all()
        for subscription in subscriptions:
            subscription.fail(error)

    def _fail_subscription(
            self, group: "_SessionGroup", subscription: "_Subscription",
            error: HarnessError) -> None:
        """单订阅生命周期校验失败：只 fail/移除该订阅，兄弟继续。"""
        with self._cond:
            if self._groups.get(group.key) is group:
                try:
                    group.subscriptions.remove(subscription)
                except ValueError:
                    pass
                else:
                    self._subscription_count -= 1
                    if not group.subscriptions:
                        self._groups.pop(group.key, None)
                self._cond.notify_all()
        subscription.fail(error)

    def _limit_warning_locked(self) -> str | None:
        if not self._warned_subscriptions and _near_limit(
                self._subscription_count, self._config.max_subscriptions):
            self._warned_subscriptions = True
            return (
                "[state_watch] 订阅数接近进程上限："
                f"{self._subscription_count}/{self._config.max_subscriptions}")
        if not self._warned_sessions and _near_limit(
                len(self._groups), self._config.max_sessions):
            self._warned_sessions = True
            return (
                "[state_watch] 会话数接近进程上限："
                f"{len(self._groups)}/{self._config.max_sessions}")
        return None


class _SessionGroup:
    """同一 canonical 会话 `.state` 的订阅组（每 tick 只 scan 一次）。"""

    def __init__(
        self,
        key: str,
        scan: Callable[[], Mapping[str, "StateRecord"]],
    ) -> None:
        self.key = key
        self._scan = scan
        self._scan_lock = threading.Lock()
        self.subscriptions: list[_Subscription] = []

    def scan(self) -> dict[str, "StateRecord"]:
        with self._scan_lock:
            rows = self._scan()
            return dict(rows) if rows else {}


class _Subscription:
    """单个订阅的独立 baseline/队列/错误状态（由 StateWatch 持有）。"""

    def __init__(
        self,
        *,
        key: _SubscriptionKey,
        session_ref: SessionRef,
        namespaces: tuple[str, ...] | None,
        hub_ref: "weakref.ReferenceType[StateWatchHub]",
        validity_check: Callable[[], None] | None = None,
    ) -> None:
        self.key = key
        self.session_ref = session_ref
        self.namespaces = namespaces
        self._hub_ref = hub_ref
        self._validity_check = validity_check
        self._cond = threading.Condition()
        self._initial: deque[StateChange] = deque()
        self._live: "OrderedDict[str, StateChange]" = OrderedDict()
        self._current: dict[str, str] = {}
        self._error: HarnessError | None = None
        self._closed = threading.Event()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def hub(self) -> StateWatchHub | None:
        return self._hub_ref()

    # ---- baseline ----

    def seed(
        self,
        snapshot_rows: Mapping[str, "StateRecord"],
        baseline_rows: Mapping[str, "StateRecord"],
        include_initial: bool,
    ) -> None:
        """同步快照 + baseline：先把 snapshot 入队，再把差异作为 updated/deleted。"""
        snapshot = _filter_rows(self.namespaces, snapshot_rows)
        baseline = _filter_rows(self.namespaces, baseline_rows)
        with self._cond:
            if include_initial:
                self._initial.append(StateChange(
                    kind=_KIND_SNAPSHOT,
                    records=tuple(
                        snapshot[name] for name in sorted(snapshot))))
            for name in sorted(baseline):
                record = baseline[name]
                previous = snapshot.get(name)
                if previous is not None and (
                        str(previous.revision) == str(record.revision)):
                    continue                                 # revision 去重
                self._initial.append(_change(_KIND_UPDATED, record))
            for name in sorted(snapshot):
                if name not in baseline:
                    self._initial.append(
                        _change(_KIND_DELETED, namespace=name))
            self._current = {
                name: str(record.revision)
                for name, record in baseline.items()}

    # ---- 消费/关闭/失败 ----

    def next(self, timeout: float | None = None) -> StateChange:
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(
                    timeout, (int, float)):
                raise ValueError("timeout 必须是非负数或 None")
            if timeout < 0:
                raise ValueError("timeout 必须是非负数或 None")
            deadline: float | None = time.monotonic() + float(timeout)
        else:
            deadline = None
        with self._cond:
            while True:
                if self._initial:
                    return self._initial.popleft()
                if self._live:
                    _namespace, change = self._live.popitem(last=False)
                    return change
                if self._error is not None:
                    error = self._error
                    self._error = None
                    raise error
                if self._closed.is_set():
                    raise StopIteration
                remaining: float | None = None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("等待状态变化超时")
                self._cond.wait(remaining)

    def close(self) -> None:
        with self._cond:
            self._closed.set()
            self._cond.notify_all()

    def fail(self, error: HarnessError) -> None:
        with self._cond:
            if self._closed.is_set() and self._error is None:
                return
            self._error = error
            self._closed.set()
            self._cond.notify_all()

    def check_validity(self) -> HarnessError | None:
        """运行本订阅的 validity_check；已关闭返回 None，失败返回错误。"""
        if self._closed.is_set():
            return None
        check = self._validity_check
        if check is None:
            return None
        try:
            check()
        except HarnessError as exc:
            return exc
        except Exception as exc:                          # noqa: BLE001
            return _as_harness_error(exc)
        return None

    # ---- tick fanout ----

    def apply(self, rows: Mapping[str, "StateRecord"]) -> None:
        """按 revision 差分：新/变化 ⇒ updated；消失 ⇒ deleted；同 namespace 合并。"""
        filtered = _filter_rows(self.namespaces, rows)
        with self._cond:
            if self._closed.is_set():
                return
            queued = False
            for name in sorted(filtered):
                record = filtered[name]
                revision = str(record.revision)
                if self._current.get(name) == revision:
                    continue                                 # revision 去重
                self._current[name] = revision
                self._live[name] = _change(_KIND_UPDATED, record)
                queued = True
            for name in sorted(set(self._current) - set(filtered)):
                del self._current[name]
                self._live[name] = _change(_KIND_DELETED, namespace=name)
                queued = True
            if queued:
                self._cond.notify_all()


# ============================================================
# 进程级默认 Hub
# ============================================================

_DEFAULT_HUB_LOCK = threading.Lock()
_DEFAULT_HUB: StateWatchHub | None = None


def get_default_state_watch_hub() -> StateWatchHub:
    """进程级默认 Hub（进程内所有 HarnessService/StateAccessService 共享）。

    配置来源：用户级 `~/.deeparche/deeparche.toml` 的 `[state_watch]`
    （不是 `work_dir` 本地配置）；显式注入用 `reset_for_tests(config=...)`
    或直接构造/传入 `StateAccessService(hub=...)`。
    """
    global _DEFAULT_HUB
    with _DEFAULT_HUB_LOCK:
        if _DEFAULT_HUB is None or _DEFAULT_HUB.closed:
            _DEFAULT_HUB = StateWatchHub(_load_default_config())
        return _DEFAULT_HUB


def reset_for_tests(config: StateWatchConfig | None = None) -> StateWatchHub:
    """测试/嵌入宿主：替换进程级默认 Hub（关闭旧 Hub）。

    `config=None` ⇒ 按用户级配置重新加载；显式 `StateWatchConfig` ⇒ 注入。
    """
    global _DEFAULT_HUB
    with _DEFAULT_HUB_LOCK:
        old = _DEFAULT_HUB
        _DEFAULT_HUB = None
    if old is not None:
        old.close()
    hub = StateWatchHub(config if config is not None else _load_default_config())
    with _DEFAULT_HUB_LOCK:
        _DEFAULT_HUB = hub
    return hub


def _load_default_config() -> StateWatchConfig:
    """读取进程级用户配置（惰性 import：避免 harness↔orch 模块环）。"""
    from deeparche.product.orch.config import load_state_watch_config
    return load_state_watch_config()


# ============================================================
# 内部工具
# ============================================================

def _normalize_namespaces(
    namespaces: tuple[str, ...] | list[str] | None,
) -> tuple[str, ...] | None:
    if namespaces is None:
        return None
    if isinstance(namespaces, (str, bytes)):
        raise ValueError(
            "namespaces 必须是状态命名空间的可迭代集合（None 表示全部）")
    return tuple(sorted({str(name) for name in namespaces}))


def _filter_rows(
    namespaces: tuple[str, ...] | None,
    rows: Mapping[str, "StateRecord"],
) -> dict[str, "StateRecord"]:
    if namespaces is None:
        return dict(rows)
    watched = set(namespaces)
    return {
        name: record for name, record in rows.items() if name in watched}


def _near_limit(current: int, maximum: int) -> bool:
    threshold = max(1, math.ceil(maximum * LIMIT_WARNING_RATIO))
    return current >= threshold


def _limit_error(scope: str, current: int, maximum: int) -> HarnessError:
    label = "订阅数" if scope == "subscriptions" else "会话数"
    return HarnessError(
        "state_watch_limit",
        f"StateWatch 进程级{label}已达上限：{current}/{maximum}",
        details={"scope": scope, "current": current, "max": maximum})


def _as_harness_error(exc: BaseException) -> HarnessError:
    if isinstance(exc, HarnessError):
        return exc
    return HarnessError(
        "internal_error", str(exc) or type(exc).__name__,
        details={"type": type(exc).__name__})


def _change(kind: str, record: "StateRecord" | None = None, *,
            namespace: str = "") -> StateChange:
    """构造事件：只有 metadata，永不携带 `StateRecord.data`。"""
    if record is None:
        return StateChange(kind=kind, namespace=namespace)
    return StateChange(
        kind=kind,
        namespace=str(record.namespace),
        schema=str(record.schema),
        updated_at=float(record.updated_at),
        size_bytes=int(record.size_bytes),
        revision=str(record.revision))
