"""
模型定价和成本跟踪模块

本模块提供 LLM API 调用的模型定价和成本跟踪功能。

设计原理：
- 按百万 Token 定价：价格单位为 $/M tokens
- 成本估算：根据使用量计算成本
- 持久化支持：支持序列化和反序列化
- 缓存统计：区分缓存命中和未命中
- 时变定价（2026-09-11 v2）：基础价目 + 条件覆盖条目（PriceOverride）
  ——单价恒为绝对金额；"倍率/折扣"只是配置书写糖，内部不存在
- 成本快照：记录时定价，历史永不重估（时变定价成立的前提）

核心组件：
- ModelPricing：每百万 Token 定价（基础价目 + offset + 覆盖条目），
  支持货币符号；rates_at(at) 解析任意时刻生效单价
- PriceOverride：条件覆盖条目（when 条件 × 绝对单价——纯数据 + 纯函数）
- CostTracker：累积使用量并按调用时刻快照成本

定价公式（参考 Reasonix Pricing.Cost）：
- (cache_hit * cache_read_price + cache_miss * input_price + output * output_price) / 1M
- 如果 API 不返回缓存数据，回退到 input_tokens 全部作为未命中
- 单价取调用时刻 at 的生效价（无覆盖 = 常量——旧行为完全不变）

使用场景：
- 成本估算和统计
- 每轮成本显示
- 成本报告生成

注意事项：
- 价格单位为每百万 Token
- 缓存命中价格通常低于输入价格
- 支持自定义货币符号
- when 条件在预设 offset 的当地钟表下判定（固定偏移——无 DST 问题；
  跨零点窗口按"时刻所在当地日"归属星期/日期）
"""

from __future__ import annotations

import copy
import time as _time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from deeparche.core.types import CacheStats, Usage

#: 成本行"上下文接近上限"的告警阈值（占用比例 ≥ 此值加 " ⚠" 标记）。
#: 2026-10-16 A2⑨：此前 `format_summary` 里是裸 `0.8` 字面量。**纯展示**——
#: 不参与压缩决策（压缩阈值是 `core.compaction` 的 soft/hard/force_ratio，
#: 那才是行为口径）。为什么 0.8：与硬压缩阈值同量级——用户看到标记时压缩
#: 即将/已经介入（早于报错、晚于噪声）。
CTX_WARN_RATIO = 0.8


def _parse_offset(offset: str) -> timezone:
    """固定偏移字符串（"+08:00"/"-05:30"）→ datetime.timezone。

    格式在配置解析期已校验（orch/providers）——此处直接构造。
    """
    sign = -1 if offset.startswith("-") else 1
    hh, mm = offset[1:].split(":")
    return timezone(sign * timedelta(hours=int(hh), minutes=int(mm)))


def _local_dt(at: float, offset: str) -> datetime:
    """epoch 秒 → 偏移当地时刻（条件求值用）。"""
    return datetime.fromtimestamp(at, tz=_parse_offset(offset))


def local_time(at: float, offset: str) -> datetime:
    """epoch 秒 → offset 当地时刻（条件求值与目录展示共用——固定偏移）。"""
    return _local_dt(at, offset)


# 计费项键（覆盖条目的价格字段——顺序即展示顺序）
_PRICE_KEYS = ("input_price", "output_price", "reasoning_price",
               "cache_read_price", "cache_write_price")
_PRICE_LABEL = {"input_price": "input", "output_price": "output",
                "reasoning_price": "reasoning",
                "cache_read_price": "cache_read",
                "cache_write_price": "cache_write"}


def _fmt_tokens(n: int) -> str:
    """紧凑 token 数（200000 → 200K；1000000 → 1M；非整千原样）。"""
    if n >= 1_000_000 and n % 1_000_000 == 0:
        return f"{n // 1_000_000}M"
    if n >= 1000 and n % 1000 == 0:
        return f"{n // 1000}K"
    return str(n)


@dataclass(frozen=True)
class RateContext:
    """定价求值上下文（2026-10-11 多轨计费——**统一求值入口的输入**）。

    语义：条件求值的**全部可用信息**——每条 PriceOverride 在此上下文上求值。
    新增维度只需往本对象加字段（**不新增求值路径/不新增机制**）：

    - at：epoch 秒（时刻维度——time/days/dates/from-to）
    - usage：**本次调用** usage（规模维度 ctx_over 的判据来源；None = 无用量
      上下文 ⇒ 规模条件不命中，如目录 `now` 渲染）

    未来维度（channel 渠道 / tier 服务层级 / cache-ttl 缓存寿命）在此扩展。
    """
    at: float | None = None
    usage: Any = None


@dataclass(frozen=True)
class PriceOverride:
    """条件覆盖条目（2026-09-11 定价机制 v2；2026-10-11 加规模维度）。

    语义（与配置字段一一对应）：
    - when 条件：time（HH:MM-HH:MM，可跨零点，start 含/end 不含）、
      days（ISO 1=周一…7=周日）、dates（"YYYY-MM-DD"）、from/to（日期区间，
      to 开）；多条件 AND；全部在预设 offset 的当地钟表下判定；
    - ctx_over：**本次调用** input_tokens 严格大于该阈值 ⇒ 本条命中
      （含 ctx_over 的条目即"档位条目"——多档命中时"声明序后者胜"天然
      给出最高命中档；配置侧由 V3/V4 校验兜住：档位条目覆盖相同计费项
      集合 + 阈值声明序非递减）；
    - 覆盖价：只写了的计费项生效（绝对单价，None = 继承下一层）；
    - 多条命中时按声明顺序、逐计费项后者覆盖（分层覆盖——不做倍率/叠乘）。

    纯数据 + 纯函数（matches）——不含供应商名、无 I/O。
    """
    ctx_over: int | None = None
    time_start: str | None = None
    time_end: str | None = None
    days: tuple[int, ...] = ()
    dates: tuple[str, ...] = ()
    from_date: str | None = None
    to_date: str | None = None
    input_price: float | None = None
    output_price: float | None = None
    reasoning_price: float | None = None
    cache_read_price: float | None = None
    cache_write_price: float | None = None

    def matches(self, local: datetime, ctx: "RateContext | None" = None) -> bool:
        """条件是否命中（local = 预设 offset 的当地时刻；ctx = 求值上下文）。

        ctx_over（规模档）：判据 = **本次调用** usage.input_tokens（含缓存
        命中——API prompt_tokens 原值），严格大于阈值。**无 usage 上下文**
        （ctx 为 None / ctx.usage 为 None，如目录 `now` 渲染）⇒ 规模条件
        不命中——返回基础档价（无用量无法判档，诚实不猜）。
        """
        if self.ctx_over is not None:
            usage = ctx.usage if ctx is not None else None
            if usage is None:
                return False
            if not (int(getattr(usage, "input_tokens", 0) or 0) > self.ctx_over):
                return False
        if self.time_start and self.time_end:
            hm = f"{local.hour:02d}:{local.minute:02d}"
            if self.time_start <= self.time_end:
                if not (self.time_start <= hm < self.time_end):
                    return False
            elif not (hm >= self.time_start or hm < self.time_end):
                return False  # 跨零点：22:00-06:00 型
        if self.days and local.isoweekday() not in self.days:
            return False
        day = f"{local.year:04d}-{local.month:02d}-{local.day:02d}"
        if self.dates and day not in self.dates:
            return False
        if self.from_date and day < self.from_date:
            return False
        if self.to_date and day >= self.to_date:
            return False
        return True


def _cost_token_parts(usage: Any) -> tuple[int, int, int, int, int]:
    """estimate/CostEntry 共用的 token 拆分（B4：不得各自近似漂移）。

    Returns:
        (cache_hit, pure_miss, cache_write, non_reasoning_output, reasoning)
    """
    hit = int(getattr(usage, "cache_read_tokens", 0) or 0)
    miss = int(getattr(usage, "cache_miss_tokens", 0) or 0)
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    write = int(getattr(usage, "cache_write_tokens", 0) or 0)
    if hit + miss == 0 and input_tokens > 0:
        miss = input_tokens
    elif miss == 0 and hit > 0 and input_tokens > hit:
        miss = input_tokens - hit
    write = max(0, min(write, miss))
    pure_miss = miss - write
    output_total = max(0, int(getattr(usage, "output_tokens", 0) or 0))
    reasoning = max(0, min(
        int(getattr(usage, "reasoning_tokens", 0) or 0), output_total))
    return hit, pure_miss, write, output_total - reasoning, reasoning


@dataclass
class ModelPricing:
    """模型定价（每百万 Token）。

    设计原理：
    - 所有价格字段单位为每百万 Token（即 1 token = price / 1_000_000）
    - 货币符号可自定义（默认 $）
    - 支持预设定价和自定义定价

    预设定价：mimo() / deepseek() / gpt4o() / claude_sonnet()

    使用示例：
        >>> pricing = ModelPricing.mimo()                           # 预设
        >>> pricing = ModelPricing(input_price=1.0, symbol="¥")    # 自定义
        >>> pricing = ModelPricing(input_price=0.002, symbol="credits")  # 积分
        >>> print(pricing.estimate(usage))   # 0.0020（金额；未配置定价 → 0）
    """
    # 2026-10-16 审计 A（定价缺省必须可见）：缺省 = **0.0**（未定价）。
    # 此前缺省是 MiMo 的价（0.8/2.0/2.0/0.2）——无出处，且会与用户实配的价
    # 混算（只写 input_price 时其余项静默取到**别人的价**）。0.0 与
    # `unpriced()`（A′5：未配定价 ⇒ 只计 tokens 不计金额）同源——不伪造价格。
    # 真实价目请走显式来源：`mimo()`/`deepseek()` 等工厂，或 `[cost.presets.<名>]`
    # （后者由 orch/providers.load_cost_presets 强制写全基础价目，缺键拒载）。
    input_price: float = 0.0           # 输入 Token 价格（$/M tokens）
    output_price: float = 0.0          # 输出 Token 价格
    reasoning_price: float = 0.0       # 推理 Token 价格
    cache_read_price: float = 0.0      # 缓存读取价格（通常低于输入价格）
    # 写缓存档价格（2026-10-02 预留——分档替代价，非附加费）：
    # None（缺省）= 同 input_price（写入无溢价——多数厂商，行为不变）；
    # 显式值 = 写入档 tokens 按此价**替代** input_price 计费
    # （Claude 写入 1.25× → 填 input_price×1.25 总价；真免费 → 0.0）
    cache_write_price: float | None = None
    symbol: str = "$"                  # 货币符号（$ / ¥ / 元 / credits / ...）
    offset: str = "+00:00"             # 条件求值的固定 UTC 偏移（配置声明）
    overrides: tuple[PriceOverride, ...] = ()  # 条件覆盖条目（2026-09-11 v2）
    # A′5 2026-09-12（用户决策）：未配置定价 = 只计 tokens 不计金额——
    # priced=False 时金额恒 0，展示层显示"未配置定价（仅 tokens）"，
    # 不再静默套用内置 MiMo 汇率（跨模型成本失真）
    priced: bool = True
    #: 计量单位（USD/CNY/credits；空 = 由 symbol 派生）；symbol 只负责展示。
    unit: str = ""

    @classmethod
    def unpriced(cls) -> "ModelPricing":
        """未配置定价（tokens-only——金额不计、不猜测）。"""
        return cls(input_price=0.0, output_price=0.0, reasoning_price=0.0,
                   cache_read_price=0.0, symbol="", priced=False)

    def rates_for(self, ctx: "RateContext | None" = None) -> dict[str, float]:
        """返回 ctx 下生效的单价（**统一求值入口**——基础价目 + 命中覆盖逐项后者覆盖）。

        2026-10-11（多轨计费）：求值输入由"仅 at"升格为 RateContext（at +
        usage + 未来维度）——**求值逻辑/价目合成/金额计算三者零改动**，
        新增维度只是往 ctx 加字段。

        Args:
            ctx: 求值上下文（None = 空上下文——时间取当前、无用量）

        Returns:
            {"input", "output", "reasoning", "cache", "cache_write"} → 百万 token 单价
        """
        rates = {
            "input": self.input_price,
            "output": self.output_price,
            "reasoning": self.reasoning_price,
            "cache": self.cache_read_price,
            # 写缓存档（None = 同 input——estimate 内回退；覆盖可显式改价）
            "cache_write": self.cache_write_price,
        }
        if not self.overrides:
            return rates
        at = ctx.at if ctx is not None else None
        local = _local_dt(at if at is not None else _time.time(), self.offset)
        for ov in self.overrides:
            if not ov.matches(local, ctx):
                continue
            if ov.input_price is not None:
                rates["input"] = ov.input_price
            if ov.output_price is not None:
                rates["output"] = ov.output_price
            if ov.reasoning_price is not None:
                rates["reasoning"] = ov.reasoning_price
            if ov.cache_read_price is not None:
                rates["cache"] = ov.cache_read_price
            if ov.cache_write_price is not None:
                rates["cache_write"] = ov.cache_write_price
        return rates

    def rates_at(self, at: float | None = None) -> dict[str, float]:
        """返回 at 时刻生效的单价（时间维度专用——**无 usage 上下文**）。

        保留为公开 API（目录 `now` 渲染 / 既有测试）：内部即
        `rates_for(RateContext(at=at))` ⇒ **规模档（ctx_over）此时不命中**
        ——目录 `now` 只反映时间维度（诚实标注，见 build_model_catalog）。
        """
        return self.rates_for(RateContext(at=at))

    def select_tier(self, usage: Any, at: float | None = None) -> int | None:
        """返回 usage 命中的**规模档阈值**（2026-10-11 多轨计费——展示用）。

        语义与 `rates_for` 同源（完整条件 AND：时间 + 规模），整档语义取
        **声明序最后命中者**（= 最高命中档，由 V4 校验保证）。仅命中条目
        **含 ctx_over** 时返回其阈值。

        Returns:
            档位阈值（int；None = 无规模档 / 未命中 / usage 缺失）
        """
        if usage is None:
            return None
        local = _local_dt(at if at is not None else _time.time(), self.offset)
        ctx = RateContext(at=at, usage=usage)
        hit: int | None = None
        for ov in self.overrides:
            if ov.ctx_over is not None and ov.matches(local, ctx):
                hit = ov.ctx_over
        return hit

    def estimate(self, usage: Usage, at: float | None = None) -> float:
        """估算成本（参考 Reasonix Pricing.Cost 公式）。

        公式：非 reasoning 输出 × output_price + reasoning × reasoning_price
        （`output_tokens` 已含 reasoning——REAL-02 2026-10-21 口径统一；
        `reasoning_price` 是替代价，不是额外附加费）。
        再加缓存命中/未命中输入成本。

        如果 API 不返回缓存命中/未命中数据，回退到 input_tokens 全部作为未命中。
        单价取 at 时刻生效价（无覆盖 = 常量——旧语义完全不变）。

        Args:
            usage: 使用量数据
            at: epoch 秒（None = 当前时刻——条件覆盖求值用）

        Returns:
            估算成本
        """
        hit, pure_miss, write, non_reasoning, reasoning = \
            _cost_token_parts(usage)
        r = self.rates_for(RateContext(at=at, usage=usage))
        write_rate = r["cache_write"] if r.get("cache_write") is not None else r["input"]
        # reasoning_price=0 = 未配置（ModelPricing 默认）；回退 output 价，
        # 避免“只配 output 价的用户”被意外免掉 reasoning 成本。
        reasoning_rate = r["reasoning"] if r["reasoning"] > 0 else r["output"]
        return (
            hit * r["cache"]
            + pure_miss * r["input"]
            + write * write_rate
            + non_reasoning * r["output"]
            + reasoning * reasoning_rate
        ) / 1_000_000

    # 2026-09-16（R3 清理）：删除死代码 fmt()（全仓无消费方——调用走
    # estimate()/format_summary；文档示例已随之更新）

    def fmt_prices(self) -> str:
        """格式化单价信息（基础价目 + 规模档摘要——2026-10-11 多轨计费）。

        Returns:
            格式化的单价字符串
        """
        base = (
            f"input={self.symbol}{self.input_price}/M "
            f"output={self.symbol}{self.output_price}/M "
            f"reasoning={self.symbol}{self.reasoning_price}/M "
            f"cache={self.symbol}{self.cache_read_price}/M"
        )
        if self.cache_write_price is not None:
            base += f" cache_write={self.symbol}{self.cache_write_price}/M"
        tiers = [ov for ov in self.overrides if ov.ctx_over is not None]
        if tiers:
            # 规模档：阈值 + 该档覆盖项（整档替换——未写项继承基础价目）
            parts = []
            for ov in tiers:
                items = "/".join(
                    f"{_PRICE_LABEL[k]}={self.symbol}{getattr(ov, k)}"
                    for k in _PRICE_KEYS if getattr(ov, k) is not None)
                parts.append(f">{_fmt_tokens(ov.ctx_over)}: {items}")
            base += " | 规模档 " + " · ".join(parts)
        return base

    # ---- 预设定价 ----
    # 来源：各供应商官方定价页（USD / 1M tokens）；维护：2026-09 核对——
    # 官方调价时同步更新并改本日期（0.8.0 审计 B6：硬编码数据必须带
    # 来源与日期）。用户 [cost.presets] 可覆盖；未配置/未命中 →
    # unpriced（tokens-only，不猜测）。

    @classmethod
    def mimo(cls) -> ModelPricing:
        """MiMo v2.5 Pro 定价（USD）。"""
        return cls(input_price=0.8, output_price=2.0, reasoning_price=2.0, cache_read_price=0.2, symbol="$")

    @classmethod
    def deepseek(cls) -> ModelPricing:
        """DeepSeek V3 定价（USD）。"""
        return cls(input_price=0.27, output_price=1.1, reasoning_price=1.1, cache_read_price=0.07, symbol="$")

    @classmethod
    def gpt4o(cls) -> ModelPricing:
        """GPT-4o 定价（USD）。"""
        return cls(input_price=2.5, output_price=10.0, reasoning_price=10.0, cache_read_price=1.25, symbol="$")

    @classmethod
    def claude_sonnet(cls) -> ModelPricing:
        """Claude Sonnet 4 定价（USD）。"""
        return cls(input_price=3.0, output_price=15.0, reasoning_price=15.0, cache_read_price=0.3, symbol="$")


# "未传参"哨兵（format_summary last_call——**公开 API**：调用方区分"未传"
# （走调用侧约定，如 REPL 本轮自动段）与"明确无数据"（None——无本轮段）。
# R3 2026-09-16：由 _UNSET 公开为 UNSET——产品侧此前导入私有名（收口为
# 公开契约；产品特有语义只在调用侧文档说明）
UNSET = object()


@dataclass(frozen=True)
class TurnStats:
    """单轮统计（CostTracker.stats 唯一产出；渲染层只格式化）。"""

    cache: CacheStats
    output_tokens: int
    reasoning_tokens: int
    calls: int
    tool_rounds: int
    generation_s: float
    tok_per_s: float | None
    cost: float | None
    priced: bool
    cost_recorded: bool
    avg_cost_per_call: float | None
    avg_generation_s_per_call: float | None


@dataclass(frozen=True)
class GlobalStats:
    """会话累计统计（分母/均值为最终口径，渲染层不得重算）。"""

    cache: CacheStats
    output_tokens: int
    reasoning_tokens: int
    cache_write_tokens: int
    calls: int
    turns: int
    total_cost: float
    priced: bool
    cost_recorded: bool
    avg_cost_per_turn: float | None
    avg_cost_per_call: float | None


def cost_of(usage: Any, model_cost: "ModelPricing | None" = None,
            *, at: float | None = None) -> float:
    """**唯一算钱入口**（批 W2 2026-09-24——step 级成本单源）。

    语义（与决策定稿一致）：**上报优先 → 单价表**——
    1. 协议/端点**实报**成本（`usage.cost`——目前无协议提供；防御分支，
       未来端点携带时零改生效）；
    2. 否则按 `model_cost`（`ModelPricing`）单价表计算（含 cache/reasoning）；
    3. 无单价表（未配置/未命中）→ 0.0（**不猜测**——与 CostTracker unpriced
       同语义：只记 tokens，金额恒 0）。

    禁止在任何其它模块散落估价（职责分离——W 决策 §边界）。

    Args:
        usage: 单次 LLM 调用 usage（llm/adapter done.usage——实报 token）
        model_cost: 该模型单价（`ModelPricing`；None = 未配置定价）
        at: epoch 秒（None = 当前——条件覆盖定价求值用）

    Returns:
        金额（float；未定价 = 0.0）
    """
    reported = getattr(usage, "cost", None)
    if reported is not None:
        try:
            return float(reported)
        except (TypeError, ValueError):
            pass  # 非法上报值 → 回退单价表（可见由调用方日志承载）
    if model_cost is None or usage is None:
        return 0.0
    return float(model_cost.estimate(usage, at))


_MONEY_UNIT_BY_SYMBOL = {
    "$": "USD", "usd": "USD", "USD": "USD",
    "¥": "CNY", "￥": "CNY", "cny": "CNY", "CNY": "CNY",
    "元": "CNY", "rmb": "CNY", "RMB": "CNY",
    "credits": "credits", "credit": "credits",
}


def is_current_cost_schema(schema: Any) -> bool:
    """唯一 cost schema gate：只接受规范 int 2（拒绝 2.0/True/"2"）。"""
    return type(schema) is int and schema == 2


def _money_unit(symbol: str) -> str:
    """显示符号 → 计量单位（symbol 不是货币事实；未知符号仅作自定义 unit）。"""
    return _MONEY_UNIT_BY_SYMBOL.get(symbol, symbol or "")


@dataclass(frozen=True)
class Money:
    """金额 DTO（Decimal 精度；unpriced = amount None，不用 0 冒充免费）。"""

    amount: Decimal | None
    unit: str

    @property
    def priced(self) -> bool:
        return self.amount is not None and bool(self.unit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount": (format(self.amount, "f")
                       if self.amount is not None else None),
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Money | None":
        if not isinstance(data, dict):
            return None
        raw = data.get("amount")
        if raw is None:
            amount = None
        else:
            try:
                amount = Decimal(str(raw))
            except (InvalidOperation, ValueError):
                return None
            if not amount.is_finite():
                return None
        if "unit" in data:
            unit = data.get("unit")
            if not isinstance(unit, str):
                return None
        else:
            unit = ""
        return cls(amount=amount, unit=unit)


@dataclass(frozen=True)
class CostComponent:
    kind: str
    tokens: int
    rate_per_million: Decimal | None
    amount: Money | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "tokens": int(self.tokens),
            "rate_per_million": (format(self.rate_per_million, "f")
                                 if self.rate_per_million is not None else None),
            "amount": self.amount.to_dict() if self.amount else None,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CostComponent | None":
        try:
            rate = (Decimal(str(data["rate_per_million"]))
                    if data.get("rate_per_million") is not None else None)
            return cls(
                kind=str(data.get("kind") or ""),
                tokens=int(data.get("tokens") or 0),
                rate_per_million=rate,
                amount=Money.from_dict(data.get("amount")),
            )
        except (InvalidOperation, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class PricingSnapshot:
    """一次 step 的 pricing capture（历史只读此快照，不按当前价重估）。"""

    provider: str
    model: str
    source: str
    unit: str
    rates: Mapping[str, Decimal]
    tier: int | None
    captured_at: float
    reported: bool = False

    @classmethod
    def capture(cls, pricing: "ModelPricing | None", usage: Any, *,
                at: float, provider: str = "", model: str = "",
                source: str = "") -> "PricingSnapshot":
        pricing = pricing or ModelPricing.unpriced()
        reported = getattr(usage, "cost", None) is not None
        unit = pricing.unit or _money_unit(pricing.symbol)
        if not pricing.priced and not reported:
            rates: dict[str, Decimal] = {}
            unit = pricing.unit or ""
            source = "unpriced"
        else:
            raw_rates = pricing.rates_for(RateContext(at=at, usage=usage))
            raw_rates["cache_write"] = (
                raw_rates.get("cache_write")
                if raw_rates.get("cache_write") is not None
                else raw_rates.get("input"))
            rates = {str(k): Decimal(str(v))
                     for k, v in raw_rates.items() if v is not None}
        tier = pricing.select_tier(usage, at)
        return cls(
            provider=str(provider or ""),
            model=str(model or ""),
            source=("provider_reported" if reported
                    else str(source or ("configured" if rates else "unpriced"))),
            unit=str(unit or ""),
            rates=rates,
            tier=tier,
            captured_at=float(at),
            reported=reported,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "source": self.source,
            "unit": self.unit,
            "rates": {k: format(v, "f") for k, v in self.rates.items()},
            "tier": self.tier,
            "captured_at": self.captured_at,
            "reported": self.reported,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "PricingSnapshot | None":
        if not isinstance(data, dict):
            return None
        try:
            rates_raw = data.get("rates") or {}
            if not isinstance(rates_raw, dict):
                return None
            rates = {str(k): Decimal(str(v)) for k, v in rates_raw.items()}
            return cls(
                provider=str(data.get("provider") or ""),
                model=str(data.get("model") or ""),
                source=str(data.get("source") or ""),
                unit=str(data.get("unit") or ""),
                rates=rates,
                tier=(int(data["tier"]) if data.get("tier") is not None else None),
                captured_at=float(data.get("captured_at") or 0.0),
                reported=bool(data.get("reported")),
            )
        except (InvalidOperation, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class CostEntry:
    entry_id: str
    owner: str
    kind: str
    turn_id: str
    event_id: str | None
    step_index: int | None
    usage: Usage
    pricing: PricingSnapshot
    components: tuple[CostComponent, ...]
    total: Money | None
    priced: bool

    @property
    def unit(self) -> str:
        return self.pricing.unit

    @classmethod
    def from_step(cls, usage: Usage, pricing: PricingSnapshot, *,
                  entry_id: str, owner: str = "main",
                  turn_id: str = "", event_id: str | None = None,
                  step_index: int | None = None,
                  reported_cost: Any = None,
                  kind: str = "llm_call") -> "CostEntry":
        reported = reported_cost
        total: Money | None = None
        if reported is not None:
            try:
                total = Money(Decimal(str(reported)), pricing.unit)
            except (InvalidOperation, TypeError, ValueError):
                total = None
        components: list[CostComponent] = []
        rates = pricing.rates
        if rates:
            cache_read, input_uncached, cache_write, non_reasoning, reasoning = \
                _cost_token_parts(usage)
            parts = (
                ("cache_read", cache_read, "cache_read"),
                ("cache_write", cache_write, "cache_write"),
                ("input_uncached", input_uncached, "input"),
                ("output_non_reasoning", non_reasoning, "output"),
                ("reasoning_output", reasoning, "reasoning"),
            )
            for component_kind, tokens, rate_key in parts:
                rate = rates.get(rate_key)
                if rate_key == "cache_read" and rate is None:
                    rate = rates.get("cache")
                if (rate_key == "reasoning"
                        and (rate is None or rate <= 0)):
                    rate = rates.get("output")
                if rate is None:
                    continue
                amount = (Decimal(tokens) * rate
                          / Decimal(1_000_000))
                components.append(CostComponent(
                    kind=component_kind,
                    tokens=tokens,
                    rate_per_million=rate,
                    amount=Money(amount, pricing.unit)))
        if total is None and components and pricing.unit:
            total = Money(
                sum((c.amount.amount for c in components
                     if c.amount is not None and c.amount.amount is not None),
                    Decimal(0)), pricing.unit)
        priced = bool(total is not None and total.priced)
        return cls(
            entry_id=entry_id,
            owner=str(owner or "main"),
            kind=kind,
            turn_id=str(turn_id or ""),
            event_id=event_id,
            step_index=step_index,
            usage=usage,
            pricing=pricing,
            components=tuple(components),
            total=total if priced else None,
            priced=priced,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "owner": self.owner,
            "kind": self.kind,
            "turn_id": self.turn_id,
            "event_id": self.event_id,
            "step_index": self.step_index,
            "usage": self.usage.to_dict(),
            "pricing": self.pricing.to_dict(),
            "components": [c.to_dict() for c in self.components],
            "total": self.total.to_dict() if self.total else None,
            "priced": self.priced,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "CostEntry | None":
        if not isinstance(data, dict):
            return None
        try:
            usage = Usage.from_dict(data.get("usage"))
            pricing = PricingSnapshot.from_dict(data.get("pricing"))
            if pricing is None:
                return None
            comps = tuple(c for c in (
                CostComponent.from_dict(x)
                for x in (data.get("components") or [])
                if isinstance(x, dict)) if c is not None)
            total = Money.from_dict(data.get("total"))
            return cls(
                entry_id=str(data.get("entry_id") or ""),
                owner=str(data.get("owner") or "main"),
                kind=str(data.get("kind") or "llm_call"),
                turn_id=str(data.get("turn_id") or ""),
                event_id=data.get("event_id"),
                step_index=(int(data["step_index"])
                            if data.get("step_index") is not None else None),
                usage=usage, pricing=pricing, components=comps,
                total=total, priced=bool(data.get("priced") and total),
            )
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class TurnCost:
    turn_id: str
    entries: tuple[CostEntry, ...]
    total_by_unit: Mapping[str, Decimal]
    unpriced_entries: int
    partial: bool = False
    diagnostics: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "entries": [e.to_dict() for e in self.entries],
            "total_by_unit": {k: format(v, "f")
                              for k, v in self.total_by_unit.items()},
            "unpriced_entries": self.unpriced_entries,
            "partial": self.partial,
            "diagnostics": [dict(d) for d in self.diagnostics],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TurnCost | None":
        if not isinstance(data, dict):
            return None
        try:
            entries = tuple(e for e in (
                CostEntry.from_dict(x) for x in (data.get("entries") or [])
                if isinstance(x, dict)) if e is not None)
            totals: dict[str, Decimal] = {}
            for unit, amount in (data.get("total_by_unit") or {}).items():
                totals[str(unit)] = Decimal(str(amount))
            return cls(
                turn_id=str(data.get("turn_id") or ""),
                entries=entries,
                total_by_unit=totals,
                unpriced_entries=int(data.get("unpriced_entries") or 0),
                partial=bool(data.get("partial")),
                diagnostics=tuple(
                    d for d in (data.get("diagnostics") or [])
                    if isinstance(d, dict)),
            )
        except (InvalidOperation, TypeError, ValueError):
            return None

    @classmethod
    def from_event(cls, event: Any, *, owner: str = "main") -> "TurnCost":
        raw = event.to_dict() if hasattr(event, "to_dict") else dict(event or {})
        payload = raw.get("payload") or {}
        event_id = str(raw.get("event_id") or "")
        steps_raw = payload.get("step_usages")
        pricing_raw = payload.get("step_pricing")
        reported_raw = payload.get("step_reported_cost")
        diagnostics: list[dict[str, Any]] = []
        steps = ([Usage.from_dict(x) for x in steps_raw
                  if isinstance(x, dict)] if isinstance(steps_raw, list) else [])
        if not isinstance(steps_raw, list):
            diagnostics.append({
                "kind": "step_usages_missing", "event_id": event_id,
                "message": "事件无 step_usages——不合成 turn 成本",
            })
        elif not steps:
            diagnostics.append({
                "kind": "step_usages_empty", "event_id": event_id,
                "message": "事件 step_usages 为空——不合成 turn 成本",
            })
        pricing = (pricing_raw if isinstance(pricing_raw, list) else [])
        reported = (reported_raw if isinstance(reported_raw, list) else [])
        entries: list[CostEntry] = []
        for i, step in enumerate(steps):
            snapshot = (PricingSnapshot.from_dict(pricing[i])
                        if i < len(pricing) else None)
            if snapshot is None:
                diagnostics.append({
                    "kind": "pricing_missing", "event_id": event_id,
                    "step_index": i,
                    "message": "step 缺少可用 pricing 快照——该 step 不计金额",
                })
                continue
            entry = CostEntry.from_step(
                step, snapshot,
                entry_id=f"{event_id}:{i}",
                owner=owner, turn_id=event_id, event_id=event_id or None,
                step_index=i,
                reported_cost=(reported[i] if i < len(reported) else
                               getattr(step, "cost", None)))
            entries.append(entry)
        totals: dict[str, Decimal] = {}
        unpriced = 0
        for entry in entries:
            if entry.total is None:
                unpriced += 1
            else:
                totals[entry.unit] = (
                    totals.get(entry.unit, Decimal(0))
                    + entry.total.amount)
        return cls(turn_id=event_id, entries=tuple(entries),
                   total_by_unit=totals, unpriced_entries=unpriced,
                   partial=bool(diagnostics),
                   diagnostics=tuple(diagnostics))


def terminal_turn_events(events: Any) -> list[dict[str, Any]]:
    """每个用户轮只取终态 assistant 事件（B5：tool_call 终态也算）。

    中间 assistant 的 usage 是单次调用，且 step_usages 可能累计；按用户
    边界保留最后一个 assistant 事件，既避免重复计数，也让 max_turns/abort
    以 tool_call 结束的回合仍进入成本。无 user 边界的子集取最后 assistant。
    """
    out: list[dict[str, Any]] = []
    pending: dict[str, Any] | None = None
    for ev in events or ():
        raw = ev.to_dict() if hasattr(ev, "to_dict") else ev
        if not isinstance(raw, dict) or raw.get("kind") != "turn":
            continue
        payload = raw.get("payload") or {}
        role = str((payload.get("turn") or {}).get("role") or "")
        if role == "user":
            if pending is not None:
                out.append(pending)
                pending = None
            continue
        if role == "assistant" and isinstance(payload.get("usage"), dict):
            pending = raw
    if pending is not None:
        out.append(pending)
    return out


@dataclass(frozen=True)
class SessionCostReport:
    schema: int
    entries: tuple[CostEntry, ...]
    turn_costs: tuple[TurnCost, ...]
    totals_by_unit: Mapping[str, Money]
    by_owner: Mapping[str, Mapping[str, Decimal]]
    unpriced_usage: dict[str, int]
    mixed_currency: bool
    partial: bool = False
    diagnostics: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "entries": [e.to_dict() for e in self.entries],
            "turn_costs": [t.to_dict() for t in self.turn_costs],
            "totals_by_unit": {k: v.to_dict()
                               for k, v in self.totals_by_unit.items()},
            "by_owner": {k: {u: format(a, "f") for u, a in v.items()}
                         for k, v in self.by_owner.items()},
            "unpriced_usage": dict(self.unpriced_usage),
            "mixed_currency": self.mixed_currency,
            "partial": self.partial,
            "diagnostics": [dict(d) for d in self.diagnostics],
        }

    @classmethod
    def from_turn_costs(cls, turns: Any, *, extra_entries: Any = ()
                        ) -> "SessionCostReport":
        turn_list = tuple(t for t in (turns or ())
                          if isinstance(t, TurnCost))
        entries = tuple(e for t in turn_list for e in t.entries) + tuple(
            e for e in (extra_entries or ()) if isinstance(e, CostEntry))
        totals: dict[str, Decimal] = {}
        by_owner: dict[str, dict[str, Decimal]] = {}
        unpriced = 0
        diagnostics: list[dict[str, Any]] = []
        for turn in turn_list:
            diagnostics.extend(dict(d) for d in turn.diagnostics)
        for entry in entries:
            by_owner.setdefault(entry.owner, {})
            if entry.total is None:
                unpriced += 1
                continue
            totals[entry.unit] = (totals.get(entry.unit, Decimal(0))
                                  + entry.total.amount)
            by_owner[entry.owner][entry.unit] = (
                by_owner[entry.owner].get(entry.unit, Decimal(0))
                + entry.total.amount)
        return cls(
            schema=1,
            entries=entries,
            turn_costs=turn_list,
            totals_by_unit={u: Money(a, u) for u, a in totals.items()},
            by_owner=by_owner,
            unpriced_usage={"entries": unpriced},
            mixed_currency=len(totals) > 1,
            partial=any(t.partial for t in turn_list),
            diagnostics=tuple(diagnostics),
        )

    @classmethod
    def from_events(cls, events: Any, *, owner: str = "main",
                    extra_entries: Any = ()) -> "SessionCostReport":
        turns = [TurnCost.from_event(raw, owner=owner)
                 for raw in terminal_turn_events(events)]
        return cls.from_turn_costs(turns, extra_entries=extra_entries)


def model_call_cost_entries(cost_lines: Mapping[str, Any] | None) \
        -> tuple[CostEntry, ...]:
    """model_calls 独立账本 → 独立 owner 的 token-only entries。

    历史 `cost_policy=independent_line` 不并入主 total；这里不伪造金额，
    pricing 记为 unpriced/source=independent_line，供 by_owner 可追溯。
    """
    out: list[CostEntry] = []
    for name, line in (cost_lines or {}).items():
        if not isinstance(line, dict):
            continue
        try:
            usage = Usage(
                input_tokens=int(line.get("input_tokens") or 0),
                output_tokens=int(line.get("output_tokens") or 0),
                cache_read_tokens=int(line.get("cache_read_tokens") or 0),
                calls=int(line.get("calls") or 0),
            )
        except (TypeError, ValueError):
            continue
        pricing = PricingSnapshot(
            provider="", model=str(name), source="independent_line",
            unit="", rates={}, tier=None, captured_at=0.0, reported=False)
        out.append(CostEntry.from_step(
            usage, pricing,
            entry_id=f"model_calls:{name}",
            owner=f"model_calls:{name}",
            kind="model_call",
            turn_id="", event_id=None, step_index=None))
    return tuple(out)


def _display_rows_from_structured(turns: Any) -> list[dict]:
    """从结构化 TurnCost 生成旧展示行（不持久化、不改变文案/顺序）。"""
    rows: list[dict] = []
    for turn in turns or ():
        if not isinstance(turn, TurnCost):
            continue
        if len(turn.total_by_unit) != 1:
            # 未定价 turn 保留展示行（费用 0/未记录语义）；多 unit 不隐式合并。
            if not turn.total_by_unit and turn.unpriced_entries:
                at = min((e.pricing.captured_at for e in turn.entries
                          if e.pricing.captured_at), default=0.0)
                tier = next((e.pricing.tier for e in turn.entries
                             if e.pricing.tier is not None), None)
                rows.append({"at": float(at), "cost": 0.0, "tier": tier,
                             "unit": ""})
            continue
        unit, amount = next(iter(turn.total_by_unit.items()))
        at = min((e.pricing.captured_at for e in turn.entries
                  if e.pricing.captured_at), default=0.0)
        tier = next((e.pricing.tier for e in turn.entries
                     if e.pricing.tier is not None), None)
        rows.append({"at": float(at), "cost": float(amount),
                     "tier": tier, "unit": unit})
    return rows


class CostTracker:
    """成本跟踪器——累积每次 LLM 调用的 Token 使用量。

    设计原理：
    - 累积总使用量和每轮使用量
    - 支持持久化（to_dict/from_dict）
    - 支持每轮成本摘要

    使用场景：
    - 成本统计和估算
    - 每轮成本显示
    - 成本报告生成
    """

    def __init__(self, pricing: ModelPricing | None = None) -> None:
        """初始化成本跟踪器。

        Args:
            pricing: 定价配置，默认未配置定价（unpriced——金额恒 0、只记
                tokens、不折算；2026-09-16 F4——此前默认为 MiMo 预设，与
                装配路径（bootstrap 显式 unpriced 兜底）不一致：裸默认会
                静默假设 MiMo 单价。带价预设须显式传入）
        """
        self.total = Usage()
        self.per_turn: list[Usage] = []
        self.pricing = pricing if pricing is not None else ModelPricing.unpriced()
        # 2026-08-17（cost 语义确认）：API 值为主——本地估算仅作 API 异常
        # 兜底（estimated 轮）；恒等校验聚合（input ≠ cached + miss）
        self._inconsistent = False
        # 2026-08-17（ctx 口径修复——单次调用）：最后一次 LLM 调用的单次
        # usage（loop 的 extra.last_call_usage 透传——"ctx"显示用）。
        # 此前用 total（该轮所有工具循环调用的 input 之和——12 次调用
        # 累加 12 倍：ctx 918K 假象；单次请求真实 ~7.6 万）
        self.last_call_usage: Usage | None = None
        # 2026-08-23（本轮消耗量口径分离修复）：本轮**累计** usage（= add
        # 的 usage 参数——loop 的 total_usage——该轮所有 LLM 调用之和）——
        # "本轮 new/out/tok-s"显示用累计（消耗量语义——用户直觉"这轮花
        # 了多少"）；ctx 保持单次（last_call_usage——上下文占用语义）。
        # 此前 08-17 ctx 修复把"本轮"连带改成单次（过度修正——多工具轮
        # 只显示最后一次调用的 new/out——与累计直觉不符）
        self.turn_usage: Usage | None = None
        # 本轮累计生成耗时（秒——loop 透传 turn_elapsed——每次 LLM 调用
        # 的生成阶段耗时之和——工具等待天然排除）——tok/s = 累计 out /
        # 累计耗时（本轮平均生成速度）
        self.turn_elapsed: float = 0.0
        # 轮首调用 input 取样（context_sample 时记录——真实上下文；0 =
        # 未取样（format_full 显示用——避免未初始化 AttributeError））
        self.last_ctx_input: int = 0
        # 2026-09-11（时变定价 v2——成本快照）：每轮记录时定价
        # {"at": epoch, "cost": 金额}；total_cost = 快照之和——永不随
        # 当前费率/时刻重估历史（旧会话无此项 → 展示"未记录"，不猜测）
        self.turn_costs: list[dict] = []
        # OUT-400：结构化 turn 成本（CostEntry/TurnCost）——schema=2 的
        # 唯一持久表示；turn_costs 只保留当前进程展示派生，不落盘。
        self.structured_turns: list[TurnCost] = []
        # 2026-10-21 B3：keepalive ping 的**独立账本**。不写入 per_turn/ctx
        # （ping 不是用户轮），但计入 total_cost 与 /cost 展示，避免会话
        # 成本低估。旧会话无字段 = 0。
        self.keepalive_usage = Usage()
        self.keepalive_cost: float = 0.0
        self.keepalive_pings: int = 0
        # OUT-389：keepalive 的 capture-time structured entries（可选；
        # 旧缓存无此项 = 只保留旧展示账本，不伪造快照）。
        self.keepalive_entries: list[CostEntry] = []
        self.ledger_diagnostics: list[dict] = []

    def add(self, usage: Usage | None, *,
            at: float | None = None,
            elapsed: float | None = None,
            context_sample: bool = False,
            last_call: Any = None,
            steps: list | None = None) -> None:
        """记录一轮 LLM 调用链的使用量（**每用户轮恰好一次**）。

        2026-08-17（cost 语义确认）：默认使用 **API 计算值**（六协议均能
        准确返回 usage——cost 计算只用 API 值）；本地估算仅作 API 异常
        兜底（estimated 轮显示 ~ 前缀 + 声明提醒——见 format_full）。
        2026-08-23（本轮消耗量口径分离修复）：
        - usage 参数 = loop 的 total_usage——**本轮跨调用累计**（工具循环
          多次 LLM 调用的总和）——存入 turn_usage——"本轮 new/out"消耗量
          显示用累计（此前显示段误用单次——见 format_summary）
        - elapsed = 本轮**累计生成耗时**（loop 透传 turn_elapsed——每次
          调用生成阶段之和——tok/s 用本轮平均速度）
        - last_call：最后一次 LLM 调用的**单次** usage（ctx 上下文占用用
          单次——真实请求大小——累计才是 12 倍假象）

        Args:
            usage: 使用量数据（loop 的 total_usage——该轮累计）
            elapsed: 本轮累计生成耗时（秒；None = 不记录）
            context_sample: 本轮首调用标记（ctx 取样）
            last_call: 单次调用 usage（"ctx"显示口径）
            steps: 本轮**逐次调用** usage 列表（2026-10-11 多轨计费——在场则
                **逐次算钱求和**：非线性定价（规模档 ctx_over）必须逐次算，
                否则累计跨档虚高；线性定价下与一次算价数学等价。
                None/空 = 回退累计算价——既有行为不变）
        """
        if usage is None:
            return
        if not usage.is_consistent():
            self._inconsistent = True
        if elapsed is not None:
            usage.elapsed = float(elapsed)
            self.turn_elapsed = float(elapsed)
            # elapsed = 本轮累计生成耗时——语义属本轮（tok/s 显示用
            # 累计口径：累计 out / 累计耗时）
            if last_call is not None:
                last_call.elapsed = float(elapsed)
        if context_sample:
            # P0-2（2026-10-16）：ctx 占用 = **单次**——与 `format_summary` 的
            # ctx 段（`last_call_usage`）及本文件 `:584-585` 的 docstring
            # 口径一致（"最后一次 LLM 调用的单次 input——**累计才是 12 倍假象**"）。
            # 2026-10-30 收尾：无 `last_call` 时**不得**用 `usage`（turn total）
            # 冒充上下文；保留上次已知值（没有则 0）——异常/旧调用方不能把
            # 368K 本轮累计写成 ctx。
            if last_call is not None:
                self.last_ctx_input = last_call.input_tokens
        if last_call is not None:
            self.last_call_usage = last_call
        # API 请求次数（2026-10-20 cost 展示 v2）：`steps` 逐次快照在场 ⇒
        # 以真实调用数计；否则回退 1（单调用/旧调用方）。写回 usage，使落盘
        # `tokens` 与重放行也能显示"请求 N 次"（解释累计输入跳变）。
        calls = int(getattr(usage, "calls", 0) or 0)
        if not calls:
            calls = len(steps) if steps else 1
            usage.calls = calls
        # 本轮累计（add 每用户轮一次——usage 即该轮 total_usage）
        self.turn_usage = usage
        self.total.add(usage)
        # 2026-10-20（快照纪律）：存**副本**——per_turn 是"每轮终态"，不是
        # 活引用；防续跑复用 frame 时就地累加把历史 per_turn 改掉。
        self.per_turn.append(copy.copy(usage))
        # 成本快照（2026-09-11 v2——记录时定价）：时变单价不可事后重估；
        # at = 本轮末次调用完成时刻（缺省 = 当前——调用方紧接回合结束调用）。
        # 2026-10-11（多轨计费）：steps 在场 ⇒ **逐次算钱求和**——规模档
        # （ctx_over）非线性，"累计一次算价"跨档虚高；线性定价下两者数学
        # 等价（既有行为逐字节不变——分档是唯一分叉点）。
        _at = float(at if at is not None else _time.time())
        _cost = (sum(cost_of(u, self.pricing, at=_at) for u in steps)
                 if steps else cost_of(usage, self.pricing, at=_at))
        # 规模档留档（2026-10-11 多轨计费——展示层"本次命中档"；与 cost
        # 同为**记录时判定**，历史永不重判）。判据用末次调用的单次 usage
        # （ctx 口径——与展示层 ctx 段同源；累计会跨档虚高）。
        _tier_probe = last_call if last_call is not None else usage
        _tier = self.pricing.select_tier(_tier_probe, at)
        self.turn_costs.append({
            "at": _at, "cost": _cost,
            "tier": _tier,
        })
        # 与 estimate 共用同一 token 拆分；这里仅做 capture-time 结构化。
        _steps = list(steps or [usage])
        _turn_no = len(self.structured_turns)
        _entries: list[CostEntry] = []
        for i, step in enumerate(_steps):
            snap = PricingSnapshot.capture(
                self.pricing, step, at=_at,
                source=("unpriced" if not self.pricing.priced
                        else "configured"))
            _entries.append(CostEntry.from_step(
                step, snap, entry_id=f"turn:{_turn_no}:{i}",
                owner="main", turn_id=f"turn:{_turn_no}",
                step_index=i,
                reported_cost=getattr(step, "cost", None)))
        _totals: dict[str, Decimal] = {}
        _unpriced = 0
        for entry in _entries:
            if entry.total is None:
                _unpriced += 1
            else:
                _totals[entry.unit] = (
                    _totals.get(entry.unit, Decimal(0))
                    + entry.total.amount)
        self.structured_turns.append(TurnCost(
            turn_id=f"turn:{_turn_no}", entries=tuple(_entries),
            total_by_unit=_totals, unpriced_entries=_unpriced))

    def bind_last_turn(self, event_id: str | None, *,
                       created_after: int = 0) -> bool:
        """把**本轮新建**的最后一个 TurnCost 绑定到真实 assistant 事件。

        T1（2026-12-10）：assistant 终止事件 durable 后由回合编排调用——
        entries/turn 的 event_id 从 None 更新为真实 event_id，turn_id 同步
        为事件 id（stored ledger 与事件投影同坐标）。只绑定**新追加**的
        TurnCost（``created_after`` = 本轮开始前的 structured_turns 长度），
        旧记录不回溯改写；已绑定/候选重复（同一事件不得被两轮占用）时
        保持原样并返回 False。
        """
        if not event_id or len(self.structured_turns) <= int(created_after):
            return False
        last = self.structured_turns[-1]
        if not last.entries:
            return False
        if any(e.event_id for e in last.entries):
            return False
        for turn in self.structured_turns:
            if any(e.event_id == event_id for e in turn.entries):
                return False
        entries = tuple(replace(e, event_id=event_id, turn_id=event_id)
                        for e in last.entries)
        self.structured_turns[-1] = replace(
            last, turn_id=event_id, entries=entries)
        return True

    def add_keepalive(self, usage: Usage | None, *,
                      cost: float | None = None,
                      at: float | None = None,
                      pricing_snapshot: Any = None) -> None:
        """记录一次 keepalive ping（独立于用户轮/ctx 统计）。

        Args:
            usage: ping 的真实 usage
            cost: 已算好的金额（None = 按当前定价算）
            at: 定价时刻（None = 当前）
            pricing_snapshot: capture 时 PricingSnapshot/dict；有则进入
                structured cost entries，缺则只保留旧展示账本（不伪造）。
        """
        if usage is None:
            return
        self.keepalive_usage.add(usage)
        self.keepalive_pings += 1
        if cost is None:
            cost = cost_of(usage, self.pricing, at=at)
        self.keepalive_cost += float(cost)
        snap = pricing_snapshot
        if isinstance(snap, dict):
            snap = PricingSnapshot.from_dict(snap)
        if isinstance(snap, PricingSnapshot):
            entry = CostEntry.from_step(
                usage, snap,
                entry_id=f"keepalive:{len(self.keepalive_entries)}",
                owner="keepalive", kind="keepalive",
                turn_id="", reported_cost=cost)
            if entry.total is not None:
                self.keepalive_entries.append(entry)

    @property
    def turn_count(self) -> int:
        """轮次数量。"""
        return len(self.per_turn)

    @property
    def turn_calls(self) -> int:
        """最近一轮的 API 请求次数（0 = 未记录）。"""
        return int(getattr(self.turn_usage, "calls", 0) or 0)

    @property
    def api_calls_total(self) -> int:
        """会话累计 API 请求次数（各轮 `calls` 之和）。"""
        return int(getattr(self.total, "calls", 0) or 0)

    @property
    def cost_recorded(self) -> bool:
        """是否已有成本快照（旧会话无 → 展示"未记录"——不重估、不猜测）。"""
        return bool(self.turn_costs)

    @property
    def total_cost(self) -> float:
        """总成本（用户轮快照 + keepalive 独立账本）。"""
        return sum(c["cost"] for c in self.turn_costs) + self.keepalive_cost

    @property
    def last_turn_cost(self) -> float:
        """最近一轮的成本（快照；无记录 = 0.0）。"""
        if not self.turn_costs:
            return 0.0
        return self.turn_costs[-1]["cost"]

    # ---- 展示便捷 API（R3 2026-09-16 边界裁定）----
    # format_summary / format_full / _fmt_num / fmt_prices 保留在平台层
    # （llm）：平台示例（examples/dev/platform）需在**零产品层依赖**下打印
    # 成本（ROADMAP §零.1 纯度约束）——下沉会让平台演示依赖产品层而违规。
    # 产品特有语义（REPL 回退链等）只在调用侧（CLI）文档说明；
    # UNSET 为公开哨兵。纯显示层——不影响 usage 数据/上下文/缓存字节。

    @staticmethod
    def _fmt_rate(rate: float) -> str:
        """命中率显示：向下取一位小数（不高于真实值——成本口径保守）。

        812.8K / 1.0M = 81.28% → **81.2%**（用户定稿示例）；9.41% → 9.4%。
        """
        return f"{int(rate * 1000) / 10:.1f}%"

    def _cache_rate_text(self, cache: CacheStats, *, estimated: bool,
                         scope: str) -> str:
        """缓存命中率统一展示（summary/full 唯一源——2026-12-02）。

        唯一显示契约：

        - 无缓存字段 -> N/A（无缓存数据）
        - 字段矛盾 -> N/A（⚠ usage-异常）
        - 含估算 -> ~X.X%（估算）
        - 全部真实 -> X.X%

        `~`/“（估算）”只标记真实度，不推断估算原因。
        """
        if not cache.has_cache:
            return "N/A（无缓存数据）"
        if not cache.consistent:
            return "N/A（⚠ usage-异常）"
        rate = cache.turn_hit_rate if scope == "turn" else cache.global_hit_rate
        if rate is None:
            return "N/A"
        text = self._fmt_rate(rate)
        if estimated:
            text = f"~{text}（估算）"
        return text

    @staticmethod
    def _fmt_num(n: int) -> str:
        """紧凑数字格式（K/M 标准计数——2026-08-17 用户确认：K/M 是标准
        计数单位不算截断；截断指省略号 ...）。<1000 原样；<1M → 123K；
        否则 1.2M。"""
        if n < 1000:
            return str(n)
        if n < 1_000_000:
            return f"{n // 1000}K" if n % 1000 == 0 else f"{n / 1000:.1f}K"
        return f"{n / 1_000_000:.1f}M"

    def stats(
        self,
        turn: Usage | None = None,
        *,
        turn_cost: float | None | object = UNSET,
    ) -> tuple[TurnStats | None, GlobalStats]:
        """统一统计源：单轮 + 全局；渲染层只格式化，不做除法。"""
        if turn_cost is UNSET:
            turn_cost = (
                self.last_turn_cost
                if turn is not None and turn is self.turn_usage
                and self.turn_costs
                else None
            )
        turn_stats = self._turn_stats(turn, turn_cost) if turn is not None else None
        return turn_stats, self._global_stats()

    def _turn_stats(self, usage: Usage, cost: float | None) -> TurnStats:
        cache = usage.cache_stats()
        calls = int(getattr(usage, "calls", 0) or 0)
        generation = float(getattr(usage, "elapsed", 0.0) or 0.0)
        output = int(usage.output_tokens or 0)
        return TurnStats(
            cache=cache,
            output_tokens=output,
            reasoning_tokens=int(usage.reasoning_tokens or 0),
            calls=calls,
            tool_rounds=max(0, calls - 1),
            generation_s=generation,
            tok_per_s=(output / generation) if generation > 0 else None,
            cost=cost,
            priced=bool(self.pricing.priced),
            cost_recorded=cost is not None,
            avg_cost_per_call=(
                cost / calls
                if cost is not None and self.pricing.priced and calls > 0
                else None
            ),
            avg_generation_s_per_call=(
                generation / calls if generation > 0 and calls > 0 else None
            ),
        )

    def _global_stats(self) -> GlobalStats:
        cache = self.total.cache_stats()
        calls = self.api_calls_total
        turns = self.turn_count
        cost_recorded = bool(self.turn_costs) or turns == 0
        total_cost = self.total_cost
        priced = bool(self.pricing.priced)
        return GlobalStats(
            cache=cache,
            output_tokens=int(self.total.output_tokens or 0),
            reasoning_tokens=int(self.total.reasoning_tokens or 0),
            cache_write_tokens=int(self.total.cache_write_tokens or 0),
            calls=calls,
            turns=turns,
            total_cost=total_cost,
            priced=priced,
            cost_recorded=cost_recorded,
            avg_cost_per_turn=(
                total_cost / turns
                if cost_recorded and priced and turns > 0
                else None
            ),
            avg_cost_per_call=(
                total_cost / calls
                if cost_recorded and priced and calls > 0
                else None
            ),
        )

    def format_summary(self, context_window: int | None = None,
                       multimodal: bool = False,
                       last_call: object = UNSET,
                       last_single: Usage | None = None) -> str:
        """格式化成本摘要（**分层 block**——2026-10-21 定稿）。

        统一口径（全部来自 `CostTracker.stats()`，渲染层不做除法）：

            [本轮消耗]
              费用/请求  ¥C · 单次均费 ¥C/N · N 次 API 请求（工具轮 N-1）
              生成表现   Z tok/s · 输出 Y tok · 生成 Ss/请求
              输入 Token 未缓存 M / 总输入 M+R · 命中率 R/(M+R)
            [上下文状态]
              窗口占用   ctx / window (x%)
            [全局累计]
              输入统计   API 总输入 I（未缓存 M · 缓存重读 R）
              全局命中   R / I
              输出/请求  Y tok · N 次 API 请求
              平均费用   ¥C/轮 · ¥C/请求
              累计费用   ¥C

        - 本轮命中率 = `read / (miss + read)`（不是最后一次请求的
          `read / last_call.input_tokens`；后者不再出现在 live 块）。
        - 全局命中率 = `read / total.input_tokens`（API 总输入），
          不是 `read / (read + miss)`。
        - 本轮费用 = 记录时快照 `turn_costs[-1]`（= 当前累计 - 上一轮累计）。
        - 命令后模式（`last_call` 显式传入）：无 `last_single` ⇒ 上下文块不显示；
          `/new` `/sessions fork` 传 None ⇒ 无本轮块，只有全局块。
        - 纯显示层——不影响 usage 数据/context/缓存命中（system 字节稳定）。
        """
        t = self.total
        lines: list[str] = []
        cmd_mode = last_call is not UNSET
        last = last_call if cmd_mode else self.turn_usage
        turn_cost = (
            self.last_turn_cost
            if last is not None and last is self.turn_usage and self.turn_costs
            else None
        )
        turn_stats, global_stats = self.stats(last, turn_cost=turn_cost)
        money = self.pricing.symbol

        # ---- 本轮消耗（累计口径；命中率 = read/(miss+read)）----
        if turn_stats is not None:
            u = turn_stats
            est = "~" if getattr(last, "estimated", False) else ""
            lines.append("[本轮消耗]")

            cost_text = (
                "未配置定价" if not u.priced
                else ("未记录" if not u.cost_recorded
                      else f"{money}{u.cost:.4f}")
            )
            cost_bits = [cost_text]
            if u.avg_cost_per_call is not None:
                cost_bits.append(f"单次均费 {money}{u.avg_cost_per_call:.4f}")
            if u.calls:
                req = f"{u.calls} 次 API 请求"
                if u.tool_rounds:
                    req += f"（工具轮 {u.tool_rounds}）"
                cost_bits.append(req)
            lines.append("  费用/请求  " + " · ".join(cost_bits))

            gen_bits: list[str] = []
            if u.tok_per_s is not None:
                gen_bits.append(f"{u.tok_per_s:.0f} tok/s")
            gen_bits.append(f"输出 {est}{self._fmt_num(u.output_tokens)} tok")
            if u.avg_generation_s_per_call is not None:
                gen_bits.append(f"生成 {u.avg_generation_s_per_call:.1f}s/请求")
            lines.append("  生成表现   " + " · ".join(gen_bits))

            rate_txt = self._cache_rate_text(
                u.cache, estimated=getattr(last, "estimated", False),
                scope="turn")
            lines.append(
                f"  输入 Token 未缓存 {est}"
                f"{self._fmt_num(u.cache.turn_miss_tokens)}"
                f" / 总输入 {est}{self._fmt_num(u.cache.turn_total_input)}"
                f" · 命中率 {rate_txt}"
            )

        # ---- 上下文状态（只放窗口占用；最后一次请求命中不在此）----
        if context_window:
            cur = 0
            mm_usage = None
            if cmd_mode:
                if last_single is not None:
                    cur = last_single.input_tokens
                    mm_usage = last_single
            elif self.last_call_usage is not None:
                cur = self.last_call_usage.input_tokens
                mm_usage = self.last_call_usage
            if cur > 0:
                ratio = cur / context_window
                warn = " ⚠" if ratio >= CTX_WARN_RATIO else ""
                bits = [f"{self._fmt_num(cur)} / "
                        f"{self._fmt_num(context_window)} ({ratio:.1%}){warn}"]
                mm: list[str] = []
                if multimodal and mm_usage is not None:
                    if mm_usage.image_tokens:
                        mm.append(f"图{self._fmt_num(mm_usage.image_tokens)}")
                    if mm_usage.audio_tokens:
                        mm.append(f"音{self._fmt_num(mm_usage.audio_tokens)}")
                    if mm_usage.video_tokens:
                        mm.append(f"视{self._fmt_num(mm_usage.video_tokens)}")
                if mm:
                    bits.append(" + ".join(mm))
                lines.append("[上下文状态]")
                lines.append("  窗口占用   " + " · ".join(bits))

        # ---- 全局累计（全局命中 = read / API 总输入）----
        g = global_stats
        lines.append("[全局累计]")
        tilde = "~" if t.estimated else ""
        api_total = g.cache.api_input_tokens or g.cache.component_input_tokens
        if g.cache.has_cache:
            input_stats = (
                f"API 总输入 {tilde}{self._fmt_num(api_total)}"
                f"（未缓存 {self._fmt_num(g.cache.miss_tokens)} · "
                f"缓存重读 {self._fmt_num(g.cache.read_tokens)}）"
            )
        else:
            input_stats = (
                f"API 总输入 {tilde}{self._fmt_num(api_total)}"
                f"（未缓存 {self._fmt_num(api_total)}）"
            )
        if t.estimated:
            input_stats += "（估算）"
        lines.append("  输入统计   " + input_stats)

        rate_txt = self._cache_rate_text(
            g.cache, estimated=t.estimated, scope="global")
        lines.append("  全局命中   " + rate_txt)

        out_line = f"  输出/请求  {tilde}{self._fmt_num(g.output_tokens)} tok"
        if g.calls:
            out_line += f" · {g.calls} 次 API 请求"
        lines.append(out_line)

        avg_bits: list[str] = []
        if g.avg_cost_per_turn is not None:
            avg_bits.append(f"{money}{g.avg_cost_per_turn:.4f}/轮")
        if g.avg_cost_per_call is not None:
            avg_bits.append(f"{money}{g.avg_cost_per_call:.4f}/请求")
        if avg_bits:
            lines.append("  平均费用   " + " · ".join(avg_bits))

        if not g.priced:
            fee = "未配置定价（仅 tokens）"
        elif not g.cost_recorded:
            fee = "成本未记录"
        else:
            fee = f"{tilde}{money}{g.total_cost:.4f}"
        lines.append("  累计费用   " + fee)
        if self.keepalive_pings:
            _ka = (f"{money}{self.keepalive_cost:.4f}"
                   if g.priced else "未配置定价")
            lines.append(f"  保活费用   {_ka}（{self.keepalive_pings} 次 ping）")

        _tier = self.turn_costs[-1].get("tier") if self.turn_costs else None
        if _tier:
            lines.append(f"  规模档 >{_fmt_tokens(_tier)}")

        return "\n".join(lines)

    def format_full(self, context_window: int | None = None) -> str:
        """格式化完整成本报告（/cost 命令——2026-08-17 升级版）。

        新增：多模态明细 / 当前上下文（当轮输入）/ 本地估算 vs API 对比 /
        恒等校验状态 / 每轮明细（含逐轮校验标记）。context_window 可选
        （传入时显示当前上下文占比）。
        """
        t = self.total
        p = self.pricing
        turn_stats, g = self.stats(
            self.turn_usage,
            turn_cost=self.last_turn_cost if self.turn_costs else None,
        )
        hit_rate = self._cache_rate_text(
            g.cache, estimated=t.estimated, scope="global")
        est_note = "（估算）" if t.estimated else ""
        # 费用（2026-09-11 v2：快照口径；旧会话无快照 → 明确"未记录"。
        # A′5：未配置定价 → tokens-only）
        if not p.priced:
            fee_txt = "未配置定价（仅 tokens）"
        elif g.cost_recorded:
            fee_txt = f"{p.symbol}{g.total_cost:.4f}"
        else:
            fee_txt = "未记录（旧会话无成本快照）"
        if not p.priced:
            turn_fee = "未配置定价"
        elif turn_stats is not None and turn_stats.cost_recorded:
            turn_fee = f"{p.symbol}{turn_stats.cost:.4f}"
        else:
            turn_fee = "未记录"
        avg_bits: list[str] = []
        if g.avg_cost_per_turn is not None:
            avg_bits.append(f"{p.symbol}{g.avg_cost_per_turn:.4f}/轮")
        if g.avg_cost_per_call is not None:
            avg_bits.append(f"{p.symbol}{g.avg_cost_per_call:.4f}/请求")
        avg_txt = " · ".join(avg_bits) if avg_bits else "N/A"
        lines = [
            f"  成本统计：{est_note}",
            f"    用户轮次:        {self.turn_count}  ·  API 请求: {self.api_calls_total}",
            f"    本轮费用:        {turn_fee}",
            f"    平均费用:        {avg_txt}",
            f"    累计输入:        {t.input_tokens:,}（含缓存命中 {t.cache_read_tokens:,}——全局命中率 {hit_rate}）",
            f"    累计新增:        {t.cache_miss_tokens:,}（缓存未命中）",
            f"    缓存写入:        {t.cache_write_tokens:,}（miss 子集）",
            f"    累计输出:        {t.output_tokens:,}",
            f"    推理 tokens:     {t.reasoning_tokens:,}",
            f"    多模态:          图片 {t.image_tokens:,} · 音频 {t.audio_tokens:,} · 视频 {t.video_tokens:,}",
            f"    预估费用:        {fee_txt}",
            f"    定价:            {p.fmt_prices()}",
        ]
        if self.keepalive_pings:
            _ka_fee = (f"{p.symbol}{self.keepalive_cost:.4f}"
                       if p.priced else "未配置定价（仅 tokens）")
            lines.append(
                f"    保活费用:        {_ka_fee}（{self.keepalive_pings} 次 "
                f"ping，已计入累计）")
        _tiers = [ov for ov in p.overrides if ov.ctx_over is not None]
        if p.overrides:
            lines.append(
                f"    条件覆盖:        {len(p.overrides)} 条（按调用时刻/请求"
                f"规模生效；费用为记录时快照）")
        if _tiers:
            _hit = self.turn_costs[-1].get("tier") if self.turn_costs else None
            _desc = " · ".join(f">{_fmt_tokens(ov.ctx_over)}" for ov in _tiers)
            _now = (f"本次命中 >{_fmt_tokens(_hit)}" if _hit
                    else "本次未命中（基础档）")
            lines.append(f"    规模档:          {len(_tiers)} 档（{_desc}）——{_now}")
        if self.per_turn:
            # 2026-08-17（ctx 取样修正）：有取样（`context_sample`——每用户轮
            # 必传）才显示，否则 0（开发阶段不做旧数据兜底）。
            # P0-2（2026-10-16）：取样值 = **最后一次调用的单次** input
            # （见 `add` 内注释——此前取累计 ⇒ 多工具轮虚高、与成本行两数）。
            cur_ctx = self.last_ctx_input
            ctx_txt = f"{cur_ctx:,}"
            if context_window:
                ctx_txt += f" / {context_window:,} ({cur_ctx / context_window:.1%})"
            lines.append(f"    当前上下文:      {ctx_txt}"
                         "（最后一次调用的单次输入——API 实计）")
            if t.estimated:
                # 只标记真实度（~ 前缀），不推断估算原因
                lines.append("    校验:             含估算值（仅展示）")
            elif self._inconsistent:
                lines.append("    校验:             ⚠ usage 恒等异常（input ≠ cached + miss）")
            else:
                lines.append("    校验:             input == cached + miss 通过 ✓")
        if self.per_turn:
            lines.append("  每轮明细:")
            for i, u in enumerate(self.per_turn):
                ok = "✓" if u.is_consistent() else "⚠"
                img = f" · img {u.image_tokens:,}" if u.image_tokens else ""
                aud = f" · aud {u.audio_tokens:,}" if u.audio_tokens else ""
                vid = f" · vid {u.video_tokens:,}" if u.video_tokens else ""
                speed = ""
                if u.elapsed and u.elapsed > 0:
                    speed = f" · {u.output_tokens / u.elapsed:.0f} tok/s"
                tilde = "~" if u.estimated else ""
                lines.append(
                    f"    [{i}] {tilde}{u.input_tokens:,} in "
                    f"(hit {u.cache_read_tokens:,}) +{u.cache_miss_tokens:,} new "
                    f"/ {tilde}{u.output_tokens:,} out{img}{aud}{vid}{speed} {ok}"
                    f"{f' · {u.calls} 次' if u.calls else ''}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        """序列化为字典（用于持久化）。

        Returns:
            字典格式的数据
        """
        # schema=2：唯一结构化成本 + 展示派生；顶层不再持久 turn_costs。
        structured = SessionCostReport.from_turn_costs(
            self.structured_turns,
            extra_entries=self.keepalive_entries).to_dict()
        return {
            "schema": 2,
            "total": self.total.to_dict(),
            "per_turn": [u.to_dict() for u in self.per_turn],
            "structured": structured,
            "partial": bool(structured.get("partial")),
            "diagnostics": list(structured.get("diagnostics") or []),
            "keepalive": {
                "usage": self.keepalive_usage.to_dict(),
                "cost": self.keepalive_cost,
                "pings": self.keepalive_pings,
                "entries": [e.to_dict() for e in self.keepalive_entries],
            },
            # 2026-10-30（/sessions resume 成本上下文）：保留最后一次调用的上下文
            # 快照；旧数据缺这两个键 → from_dict 为 0/None，不猜测。
            "last_ctx_input": self.last_ctx_input,
            "last_call_usage": (self.last_call_usage.to_dict()
                                if self.last_call_usage is not None else None),
            "pricing": {
                "input_price": self.pricing.input_price,
                "output_price": self.pricing.output_price,
                "reasoning_price": self.pricing.reasoning_price,
                "cache_read_price": self.pricing.cache_read_price,
                "cache_write_price": self.pricing.cache_write_price,
                "symbol": self.pricing.symbol,
                "unit": self.pricing.unit,
                # A′5：未配置定价标记（旧数据无此键 → 默认 True——有价按有价）
                "priced": self.pricing.priced,
            },
        }

    @classmethod
    def from_dict(cls, data: dict, pricing: ModelPricing | None = None) -> CostTracker:
        """从字典反序列化。

        设计原理：
        - 支持外部传入 pricing（优先级最高，用于恢复会话时保持当前定价）
        - 未传入时回退到 data["pricing"]（优先）；无 pricing 节 = 未定价（只计 tokens——A′5）
        - 对缺失/损坏字段容错（返回空 tracker 而不是崩溃）

        Args:
            data: 字典格式的数据
            pricing: 外部定价（可选，覆盖 data 中的定价）

        Returns:
            CostTracker 实例
        """
        data = data if isinstance(data, dict) else {}
        # M6/B6：只有规范 int 2 才加载；2.0/True/"2"/2.1/None 均拒绝。
        if not is_current_cost_schema(data.get("schema")):
            tracker = cls(pricing=pricing if pricing is not None
                          else ModelPricing.unpriced())
            if data:
                tracker.ledger_diagnostics.append({
                    "kind": "cost_ledger_schema_invalid",
                    "message": "cost_data schema 非当前格式——未加载",
                    "schema": data.get("schema"),
                })
            return tracker
        if pricing is None:
            p = data.get("pricing")
            p = p if isinstance(p, dict) else {}
            if not p:
                # A′5 2026-09-12：未配置定价 → tokens-only（不再静默 MiMo 汇率）
                pricing = ModelPricing.unpriced()
            else:
                pricing = ModelPricing(
                    # 2026-10-16 审计 A：快照缺项 = 该项**未记录**价 ⇒ 0.0
                    # （此前静默补 MiMo 价——会与用户实配价混算）；
                    # to_dict 恒写全 5 项 ⇒ 新快照逐字节同旧行为
                    input_price=p.get("input_price", 0.0),
                    output_price=p.get("output_price", 0.0),
                    reasoning_price=p.get("reasoning_price", 0.0),
                    cache_read_price=p.get("cache_read_price", 0.0),
                    cache_write_price=p.get("cache_write_price"),
                    symbol=p.get("symbol", "$"),
                    unit=p.get("unit", ""),
                    priced=p.get("priced", True),
                )
        tracker = cls(pricing=pricing)
        _total = data.get("total")
        tracker.total = Usage.from_dict(_total if isinstance(_total, dict) else None)
        per_turn = data.get("per_turn")
        per_turn = per_turn if isinstance(per_turn, list) else []
        tracker.per_turn = [Usage.from_dict(u) for u in per_turn if isinstance(u, dict)]
        # 展示恢复：turn_usage 是 per_turn 的末项（不另存字段，避免双表示）。
        tracker.turn_usage = (tracker.per_turn[-1] if tracker.per_turn
                              else None)
        tracker.turn_elapsed = float(
            getattr(tracker.turn_usage, "elapsed", 0.0) or 0.0)
        # 结构化恢复（schema=2）；展示行由 structured 派生，不读顶层
        # turn_costs（旧字段即使存在也忽略）。
        _structured = data.get("structured")
        _structured_valid = isinstance(_structured, dict)
        _structured = _structured if isinstance(_structured, dict) else {}
        _st_turns = _structured.get("turn_costs")
        _st_turns_valid = isinstance(_st_turns, list)
        _st_turns = _st_turns if isinstance(_st_turns, list) else []
        tracker.structured_turns = [
            t for t in (TurnCost.from_dict(x) for x in _st_turns
                        if isinstance(x, dict)) if t is not None]
        raw_entry_count = sum(
            len(x.get("entries") or [])
            for x in _st_turns
            if isinstance(x, dict) and isinstance(x.get("entries"), list))
        parsed_entry_count = sum(len(t.entries)
                                 for t in tracker.structured_turns)
        if (not _structured_valid or not _st_turns_valid
                or len(tracker.structured_turns) != len(_st_turns)
                or parsed_entry_count != raw_entry_count):
            tracker.ledger_diagnostics.append({
                "kind": "cost_ledger_malformed",
                "message": "cost_data structured 账本损坏或条目丢失",
                "raw_turns": len(_st_turns),
                "parsed_turns": len(tracker.structured_turns),
                "raw_entries": raw_entry_count,
                "parsed_entries": parsed_entry_count,
            })
        if len(tracker.per_turn) != len(tracker.structured_turns):
            tracker.ledger_diagnostics.append({
                "kind": "cost_ledger_inconsistent",
                "message": "cost_data per_turn 与 structured.turn_costs 轮数不一致",
                "per_turn": len(tracker.per_turn),
                "structured_turns": len(tracker.structured_turns),
            })
        _agg = Usage()
        for _u in tracker.per_turn:
            _agg.add(_u)
        _fields = ("input_tokens", "output_tokens", "reasoning_tokens",
                   "cache_read_tokens", "cache_miss_tokens",
                   "cache_write_tokens", "image_tokens", "audio_tokens",
                   "video_tokens", "calls")
        if (any(getattr(_agg, f) != getattr(tracker.total, f) for f in _fields)
                or bool(_agg.estimated) != bool(tracker.total.estimated)):
            tracker.ledger_diagnostics.append({
                "kind": "cost_ledger_inconsistent",
                "message": "cost_data total 与 per_turn 汇总不一致",
            })
        tracker.turn_costs = _display_rows_from_structured(
            tracker.structured_turns)
        _ka = data.get("keepalive")
        _ka = _ka if isinstance(_ka, dict) else {}
        tracker.keepalive_usage = Usage.from_dict(_ka.get("usage"))
        tracker.keepalive_cost = float(_ka.get("cost", 0.0) or 0.0)
        tracker.keepalive_pings = int(_ka.get("pings", 0) or 0)
        _ka_entries_raw = _ka.get("entries")
        tracker.keepalive_entries = [
            e for e in (CostEntry.from_dict(x)
                        for x in (_ka_entries_raw or [])
                        if isinstance(x, dict)) if e is not None]
        if isinstance(_ka_entries_raw, list) and (
                len(tracker.keepalive_entries) != len(_ka_entries_raw)):
            tracker.ledger_diagnostics.append({
                "kind": "cost_ledger_malformed",
                "message": "cost_data keepalive entries 损坏或丢失",
                "raw_entries": len(_ka_entries_raw),
                "parsed_entries": len(tracker.keepalive_entries),
            })
        # 2026-10-30：上下文快照与 totals 分离；旧数据无键不伪造。
        tracker.last_ctx_input = int(data.get("last_ctx_input", 0) or 0)
        _last_call = data.get("last_call_usage")
        tracker.last_call_usage = (Usage.from_dict(_last_call)
                                   if isinstance(_last_call, dict) else None)
        return tracker

    def restore_from(self, data: dict) -> None:
        """原地恢复历史（保持实例身份——A′2 2026-09-12）。

        背景：子代理续接时子循环 usage sink 闭包**绑定原 tracker 实例**——
        用 from_dict 替换实例会让后续记账写到旧对象（成本丢失）。本方法
        在**当前实例上**同步历史（语义与 from_dict 同源；当前定价保持——
        历史成本快照不重估）。

        Args:
            data: to_dict 格式的历史数据（损坏/缺失容错——同 from_dict）
        """
        other = CostTracker.from_dict(data, pricing=self.pricing)
        self.total = other.total
        self.per_turn = other.per_turn
        self.turn_costs = other.turn_costs
        self.structured_turns = other.structured_turns
        self.turn_usage = other.turn_usage
        self.turn_elapsed = other.turn_elapsed
        self.keepalive_usage = other.keepalive_usage
        self.keepalive_cost = other.keepalive_cost
        self.keepalive_pings = other.keepalive_pings
        self.keepalive_entries = other.keepalive_entries
        self.last_ctx_input = other.last_ctx_input
        self.last_call_usage = other.last_call_usage
        self._inconsistent = other._inconsistent
        self.ledger_diagnostics = list(other.ledger_diagnostics)
