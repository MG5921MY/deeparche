"""Prompt Cache 保活（2026-10-21 AUDIT-CACHE-TTL-002）。

边界：
- 只处理**闲置导致的 TTL 过期**；不承诺解决上游 8192 块容量淘汰（C）。
- 默认 `off`；`smart` 必须经成本止损；`always` 也保留技术止损。
- 只重放最近一次成功请求的**原样 messages/tools**，不追加 user 消息，
  不执行工具，不写 Context；主请求字节零变化。

职责分离：
- AgentLoop 只发生命周期回调（turn/request）；
- CacheKeeper 负责快照、单飞 Timer、成本账本与止损；
- 供应商差异只来自 TOML `[cache]` / `[providers.<id>.cache]`。
"""

from __future__ import annotations

import copy
import threading
import time
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable

from deeparche.core.types import Usage
from deeparche.llm.pricing import cost_of


@dataclass(frozen=True)
class CacheConfig:
    keepalive: str = "off"          # off | smart | always
    ttl_s: float = 0.0              # 供应商声明的空闲 TTL
    interval_s: float | None = None # 显式间隔；None = ttl*ratio
    interval_ratio: float = 0.8
    window_s: float = 3600.0
    budget_ratio: float = 0.5
    min_recompute_savings: float = 0.001
    min_hit_ratio: float = 0.8
    max_pings: int = 12
    max_ping_output_tokens: int = 1
    min_interval_s: float = 30.0


def _num(raw: dict, key: str, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"[cache] {key} 必须是数字——实际: {value!r}")
    return float(value)


def resolve_cache_config(toml_config: dict | None,
                         provider_id: str = "") -> CacheConfig:
    """全局 `[cache]` + 供应商 `[providers.<id>.cache]`（后者覆盖）。

    开发期不做兼容：非法值直接 ValueError，不静默回默认。
    """
    root = toml_config or {}
    raw: dict = dict(root.get("cache") or {})
    providers = root.get("providers") or {}
    p_cfg = (providers.get(provider_id) or {}) if provider_id else {}
    raw.update((p_cfg.get("cache") or {}))

    mode = str(raw.get("keepalive", "off")).strip().lower()
    if mode not in ("off", "smart", "always"):
        raise ValueError(
            f"[cache] keepalive 只能是 off|smart|always——实际: {mode!r}")
    ttl = _num(raw, "ttl_s", 0.0)
    if mode != "off" and ttl <= 0 and raw.get("interval_s") is None:
        raise ValueError(
            "[cache] keepalive!=off 必须配置 ttl_s（或显式 interval_s）")
    ratio = _num(raw, "interval_ratio", 0.8)
    if not (0.0 < ratio <= 1.0):
        raise ValueError("[cache] interval_ratio 必须在 (0,1]")
    window = _num(raw, "window_s", 3600.0)
    if window <= 0:
        raise ValueError("[cache] window_s 必须 > 0")
    budget = _num(raw, "budget_ratio", 0.5)
    if not (0.0 <= budget <= 1.0):
        raise ValueError("[cache] budget_ratio 必须在 [0,1]")
    min_save = _num(raw, "min_recompute_savings", 0.001)
    if min_save < 0:
        raise ValueError("[cache] min_recompute_savings 必须 >= 0")
    min_hit = _num(raw, "min_hit_ratio", 0.8)
    if not (0.0 <= min_hit <= 1.0):
        raise ValueError("[cache] min_hit_ratio 必须在 [0,1]")
    max_pings = raw.get("max_pings", 12)
    if isinstance(max_pings, bool) or not isinstance(max_pings, int) or max_pings < 0:
        raise ValueError("[cache] max_pings 必须是 >=0 整数")
    out_tokens = raw.get("max_ping_output_tokens", 1)
    if isinstance(out_tokens, bool) or not isinstance(out_tokens, int) \
            or out_tokens < 1:
        raise ValueError("[cache] max_ping_output_tokens 必须是 >=1 整数")
    interval = raw.get("interval_s")
    if interval is not None:
        interval = float(interval)
        if interval <= 0:
            raise ValueError("[cache] interval_s 必须 > 0")
    min_interval = _num(raw, "min_interval_s", 30.0)
    return CacheConfig(
        keepalive=mode, ttl_s=ttl, interval_s=interval,
        interval_ratio=ratio, window_s=window, budget_ratio=budget,
        min_recompute_savings=min_save, min_hit_ratio=min_hit,
        max_pings=max_pings, max_ping_output_tokens=out_tokens,
        min_interval_s=min_interval,
    )


@dataclass(frozen=True)
class RequestSnapshot:
    """最近一次成功请求的只读重放材料（不包含 Context 引用）。"""

    messages: tuple[dict, ...]
    tools: tuple[dict, ...] | None
    usage: Usage
    provider: Any
    adapter: Any = None
    created_at: float = field(default_factory=time.time)


class CacheKeeper:
    """会话级保活器：单飞 Timer + 成本止损。"""

    def __init__(
        self,
        *,
        loop: Any,
        pricing_getter: Callable[[], Any],
        config: CacheConfig,
        session_id: str = "",
        toml_config: dict | None = None,
        provider_id: str = "",
        usage_sink: Callable[[Usage, float], None] | None = None,
    ) -> None:
        self._loop = loop
        self._pricing_getter = pricing_getter
        self._cfg = config
        self._session_id = str(session_id or "")
        self._toml_config = toml_config or {}
        self._provider_id = str(provider_id or "")
        # B3 2026-10-21：ping 的真实 usage/金额进入会话成本账本（独立于
        # turn/per_turn）；None = 只记 keeper 自己的 _spent（测试/平台直连）。
        self._usage_sink = usage_sink
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._stop_event = threading.Event()
        self._busy = False
        self._ping_inflight = False
        self._snapshot: RequestSnapshot | None = None
        self._spent = 0.0
        self._pings = 0
        self._idle_since = 0.0
        self._stopped_reason: str | None = None

    # ---- AgentLoop 生命周期回调 ----

    def on_turn_start(self) -> None:
        with self._lock:
            self._busy = True
            self._cancel()

    def on_request_start(self) -> None:
        with self._lock:
            self._busy = True
            self._cancel()

    def on_request_success(self, messages: list[dict],
                           tools: list[dict] | None,
                           usage: Usage | None,
                           provider: Any = None) -> None:
        if self._cfg.keepalive == "off":
            return
        # 没有真实 cache hit 的请求不进入保活（估算/无缓存字段 = 无法算账）。
        if usage is None or usage.estimated or usage.cache_read_tokens <= 0:
            with self._lock:
                self._snapshot = None
            return
        _provider = (provider
                     or getattr(self._loop.llm, "active_provider", None)
                     or self._loop.llm)
        snapshot = RequestSnapshot(
            messages=tuple(copy.deepcopy(messages)),
            tools=tuple(copy.deepcopy(tools)) if tools else None,
            usage=copy.deepcopy(usage),
            provider=_provider,
            adapter=getattr(_provider, "adapter", None),
        )
        with self._lock:
            self._snapshot = snapshot
            self._spent = 0.0
            self._pings = 0
            self._idle_since = time.time()
            self._stopped_reason = None
            # turn 可能还有工具要执行；保持 busy，等 on_turn_end 再 arm。

    def on_request_error(self) -> None:
        with self._lock:
            self._snapshot = None
            self._cancel()

    def on_turn_end(self) -> None:
        with self._lock:
            self._busy = False
            self._idle_since = time.time()
            self._arm()

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            self._cancel()
            self._snapshot = None

    close = stop

    def reconfigure(self, config: CacheConfig) -> None:
        """供应商/缓存配置切换：清空旧快照，下一次真实请求重新建立。"""
        with self._lock:
            self._cfg = config
            self._snapshot = None
            self._stopped_reason = None
            self._spent = 0.0
            self._pings = 0
            self._cancel()

    def reconfigure_provider(self, provider_id: str) -> None:
        """按新供应商的 `[providers.<id>.cache]` 重新解析配置。"""
        self._provider_id = str(provider_id or "")
        self.reconfigure(resolve_cache_config(self._toml_config,
                                              self._provider_id))

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self._cfg.keepalive,
                "pings": self._pings,
                "spent": round(self._spent, 6),
                "budget": round(self._budget(), 6),
                "stopped_reason": self._stopped_reason,
                "busy": self._busy,
            }

    # ---- timer ----

    def _interval(self) -> float:
        if self._cfg.interval_s is not None:
            return max(self._cfg.min_interval_s, float(self._cfg.interval_s))
        return max(self._cfg.min_interval_s,
                   self._cfg.ttl_s * self._cfg.interval_ratio)

    def _budget(self, gain: float | None = None) -> float:
        if gain is None:
            snap = self._snapshot
            if snap is None:
                return 0.0
            gain = self._economics(snap)[0]
        return max(0.0, gain * self._cfg.budget_ratio)

    def _cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm(self) -> None:
        if self._cfg.keepalive == "off" or self._snapshot is None:
            return
        if self._stop_event.is_set() or self._busy:
            return
        if self._stopped_reason is not None:
            return
        self._cancel()
        self._timer = threading.Timer(self._interval(), self._ping)
        self._timer.daemon = True
        self._timer.start()

    def _economics(self, snapshot: RequestSnapshot) -> tuple[float, float]:
        """返回 (全量重算相对命中多花的钱, 全命中 Ping 预估成本)。"""
        pricing = self._pricing_getter()
        if pricing is None or not getattr(pricing, "priced", False):
            return 0.0, 0.0
        n = int(snapshot.usage.input_tokens or 0)
        if n <= 0:
            return 0.0, 0.0
        cached = cost_of(Usage(input_tokens=n, cache_read_tokens=n), pricing)
        write = n if getattr(pricing, "cache_write_price", None) is not None else 0
        rewarm = cost_of(
            Usage(input_tokens=n, cache_miss_tokens=n,
                  cache_write_tokens=write),
            pricing,
        )
        ping = cost_of(
            Usage(input_tokens=n, cache_read_tokens=n, output_tokens=1),
            pricing,
        )
        return max(0.0, rewarm - cached), max(0.0, ping)

    def _ping(self) -> None:
        with self._lock:
            if self._busy or self._stop_event.is_set() or self._snapshot is None:
                return
            snapshot = self._snapshot
            self._ping_inflight = True
        try:
            current = (getattr(self._loop.llm, "active_provider", None)
                       or self._loop.llm)
            if snapshot.provider is not current:
                self._stop("provider_changed")
                return
            if snapshot.adapter is not getattr(current, "adapter", None):
                self._stop("adapter_changed")
                return
            gain, predicted = self._economics(snapshot)
            smart = self._cfg.keepalive == "smart"
            budget = gain * self._cfg.budget_ratio
            if smart and gain < self._cfg.min_recompute_savings:
                self._stop("gain_too_small")
                return
            if smart and self._spent + predicted > budget:
                self._stop("budget")
                return
            if self._pings >= self._cfg.max_pings:
                self._stop("max_pings")
                return
            if time.time() - self._idle_since > self._cfg.window_s:
                self._stop("window")
                return

            result = snapshot.provider.complete(
                list(snapshot.messages),
                tools=list(snapshot.tools) if snapshot.tools else None,
                max_tokens=self._cfg.max_ping_output_tokens,
            )
            usage = result[2] if len(result) >= 3 else None
            if usage is None or usage.estimated or usage.input_tokens <= 0:
                self._stop("no_usage")
                return
            actual = cost_of(usage, self._pricing_getter())
            with self._lock:
                self._spent += actual
                self._pings += 1
            if self._usage_sink is not None:
                try:
                    self._usage_sink(usage, actual)
                except Exception as exc:  # noqa: BLE001 —— 记账不阻断保活
                    warnings.warn(f"[cache] keepalive 记账失败: {exc}",
                                  RuntimeWarning)
            if usage.cache_read_tokens == 0:
                self._stop("cache_miss")
                return
            hit_ratio = usage.cache_read_tokens / usage.input_tokens
            if hit_ratio < self._cfg.min_hit_ratio:
                self._stop("low_hit")
                return
            if smart and self._spent >= budget:
                self._stop("budget")
                return
            with self._lock:
                if not self._busy and not self._stop_event.is_set():
                    self._arm()
        except Exception as exc:  # noqa: BLE001 —— 保活失败不影响主流程
            warnings.warn(f"[cache] keepalive ping 失败: {exc}",
                          RuntimeWarning)
            self._stop("error")
        finally:
            with self._lock:
                self._ping_inflight = False

    def _stop(self, reason: str) -> None:
        with self._lock:
            if self._stopped_reason is None:
                self._stopped_reason = reason
            self._cancel()
