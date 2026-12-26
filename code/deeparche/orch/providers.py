"""
多供应商注册与运行时切换（对齐 Kilo provider 机制）。

职责（编排层，仅做三件事）：
1. ProviderSpec —— 供应商描述（端点/凭证/协议/成本/模型列表）
2. load_providers() —— toml [providers.*] 解析 + 校验 + 默认回退
3. rebuild_llm() —— 运行时切换供应商/模型（零会话重建）

理论依据（kilocode-main 生产级实现）：
- auth.json + provider.env：凭证按供应商隔离（我们简化为 api_key 环境变量，更透明）
- models.dev：模型目录 + 能力表（我们为 orch/model_config.py 的 MODEL_LIMITS）
- config [provider.*]：自定义供应商（我们为 [providers.*] 节）

设计纪律：
- ProviderSpec 不可变（frozen）——切换时整体替换，杜绝半更新状态
- 切换替换三个引用（llm.adapter + components.adapter + cost_tracker.pricing
    ——2026-08-19 注释修正），
  loop/context/tools/会话消息不动——下一轮请求即走新供应商
- 凭证缺失时拒绝切换并明确提示（不静默降级）
"""

from __future__ import annotations

import math
import os
import re
import time as _time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

from deeparche.llm.adapter import ThinkingConfig, build_adapter
from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S
from deeparche.llm.pricing import ModelPricing, PriceOverride, local_time

# 协议**登记面**（2026-10-14 用户裁定）——`[providers.<id>].protocol` 允许填写的
# 取值，用于配置校验。**与 `llm.adapter.DIALOGUE_PROTOCOLS`（实现面）分属两层**：
#
#   · 本表（orch）= 供应商配置的合法取值（含**非对话**协议）
#   · `llm.adapter.DIALOGUE_PROTOCOLS` = llm 层**真正实现**的协议（只有对话协议）
#
# `systemone` = **判别型**（TypeSafe Jev / Laya 的 `/v1/systemone` 契约）——
# **非对话协议**：只经 `[model_calls.reviewer].backend="discriminator"` 使用；
# `build_adapter` 按**实现面**正向校验，故它天然不被对话路径接受。
_PROTOCOLS = ("compatible", "responses", "claude", "systemone")

# 成本预设名 → ModelPricing 工厂（与 cli 的 pricing 参数同源）
_PRICING_FACTORIES: dict[str, Any] = {
    "mimo": ModelPricing.mimo,
    "deepseek": ModelPricing.deepseek,
    "gpt4o": ModelPricing.gpt4o,
    "claude-sonnet": ModelPricing.claude_sonnet,
}

_MATCH_KINDS = ("glob", "regex", "prefix")


@dataclass(frozen=True)
class CostMatchRule:
    """`[[cost.match]]` 有序匹配规则（2026-10-02 定稿 C——默认不匹配，显式配置才启用）。

    语义（用户定稿）：只对**未明确定价**的模型/供应商生效；优先级
    **明确 > 匹配**；同级多中 ⇒ **表序首中**（先声明者胜——表序=显式优先级，
    同防火墙/ACL 直觉；更具体规则写前面、兜底写后面）。

    字段：
        pattern: 匹配式（语法随 match）
        match: 匹配方式（**必填显式**——glob/regex/prefix）
        preset: 目标预设名（[cost.presets.<名>] 或内置工厂名）
        provider: 限定供应商 id（可选——不填 = 全供应商）
        index: 表序（1 起——打印命中来源用）
    """

    pattern: str
    match: str
    preset: str
    provider: str | None = None
    index: int = 0
    reason: str = ""      # 说明性注记（可选——打印/诊断随 describe 可见）

    def matches(self, model: str, provider: str = "") -> bool:
        """模型名是否命中（provider 限定在前；glob 用 fnmatchcase——跨平台确定）。"""
        if self.provider and self.provider != provider:
            return False
        if self.match == "prefix":
            return model.startswith(self.pattern)
        if self.match == "glob":
            import fnmatch
            return fnmatch.fnmatchcase(model, self.pattern)
        import re
        return re.search(self.pattern, model) is not None

    def describe(self) -> str:
        """命中来源描述（打印/诊断用——规则透明）。"""
        scope = f" 限定 {self.provider}" if self.provider else ""
        return f"match#{self.index} {self.match} \"{self.pattern}\"{scope}"


class CostBook(dict):
    """成本注册表：预设名 → ModelPricing **携带**有序匹配规则（[[cost.match]]）。

    dict 子类（携带式——防穿线漂移）：`pricing_for` 6 处调用**零签名变化**；
    传普通 dict 同样工作（无规则 = 行为逐字节不变——兼容铁律）。
    """

    match_rules: tuple = ()

    def __init__(self, presets: dict | None = None, match_rules: tuple = ()) -> None:
        super().__init__(presets or {})
        self.match_rules = tuple(match_rules)


def _parse_cost_match(raw: Any, known: set[str]) -> tuple:
    """解析 [[cost.match]]（配置错误 fail-visible 拒载——不静默丢规则）。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("[cost.match] 必须是数组表（[[cost.match]]…）")
    out: list[CostMatchRule] = []
    for i, item in enumerate(raw):
        where = f"[[cost.match]][{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} 必须是配置节")
        unknown = set(item) - {"pattern", "match", "preset", "provider", "reason"}
        if unknown:
            raise ValueError(f"{where} 未知字段: {', '.join(sorted(unknown))}")
        kind = item.get("match")
        if kind not in _MATCH_KINDS:
            raise ValueError(
                f"{where}.match 必填且为 {'/'.join(_MATCH_KINDS)} 之一"
                f"（显式指定匹配方式——实际: {kind!r}）")
        pattern = item.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"{where}.pattern 必填（非空字符串）")
        if kind == "regex":
            import re
            try:
                re.compile(pattern)
            except Exception as exc:
                raise ValueError(f"{where}.pattern 正则无效: {exc}") from exc
        preset = item.get("preset")
        if not isinstance(preset, str) or not preset:
            raise ValueError(f"{where}.preset 必填（预设名）")
        if preset not in known:
            raise ValueError(
                f"{where}.preset 未定义: {preset!r}（可用: {', '.join(sorted(known))}）")
        provider = item.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ValueError(f"{where}.provider 必须是字符串（供应商 id）")
        out.append(CostMatchRule(pattern=pattern, match=kind, preset=preset,
                                provider=provider or None, index=i + 1,
                                reason=str(item.get("reason") or "")))
    return tuple(out)


# ── [cost.presets.*] 校验工具（2026-09-11 定价 v2——配置错误必须可见）──
_OVERRIDE_PRICE_KEYS = ("input_price", "output_price", "reasoning_price",
                        "cache_read_price", "cache_write_price")
# when 条件的**选择维度**（多轨计费——2026-10-11 加 ctx_over 规模档）：
# time/days/dates/from/to = 时刻维度；ctx_over = 请求规模维度（本次调用
# input_tokens 严格大于阈值）。未来维度（channel/tier/cache-ttl）在此扩展
# ——求值侧统一走 RateContext（llm/pricing），机制不变。
_WHEN_KEYS = ("time", "days", "dates", "from", "to", "ctx_over")
# 预设**必填**基础价目（2026-10-16 审计 A）：此前缺键**静默补内置 MiMo 价**
# （0.8/2.0/2.0/0.2）⇒ 用户以为配了自己的价、实际混入他人价；现改为**拒载**
# （见 load_cost_presets）。cache_write_price 不在内——其缺省是**语义**
# （None = 同 input_price），取的是用户自己的 input_price，不是别人的价。
_REQUIRED_PRESET_PRICE_KEYS = ("input_price", "output_price", "reasoning_price",
                               "cache_read_price")


def _valid_hhmm(s: str) -> bool:
    return (len(s) == 5 and s[2] == ":" and s[:2].isdigit()
            and s[3:].isdigit() and int(s[:2]) < 24 and int(s[3:]) < 60)


def _valid_date(s: str) -> bool:
    try:
        datetime.strptime(s, "%Y-%m-%d")  # 真实日历校验（拒 2026-13-40）
        return True
    except (TypeError, ValueError):
        return False


def _valid_offset(s: str) -> bool:
    return (isinstance(s, str) and len(s) == 6 and s[0] in "+-"
            and s[3] == ":" and s[1:3].isdigit() and s[4:].isdigit()
            and int(s[1:3]) < 24 and int(s[4:]) < 60)


def _parse_overrides(preset: str, raw: Any) -> list[PriceOverride]:
    """解析 [[cost.presets.X.overrides]]（条件覆盖条目——配置错误可见）。

    语义：when 条件（AND）× 绝对单价（只写了的计费项覆盖）。
    条件维度：时刻（time/days/dates/from/to）+ 请求规模（ctx_over——
    2026-10-11 多轨计费：本次调用 input_tokens **严格大于**阈值即命中；
    含 ctx_over 的条目为"档位条目"，另经 V3/V4 一致性校验——见 _check_tiers）。
    """
    if not isinstance(raw, list):
        raise ValueError(f"[cost.presets.{preset}.overrides] 必须是数组表（[[...]]）")
    out: list[PriceOverride] = []
    for i, item in enumerate(raw):
        where = f"[cost.presets.{preset}.overrides][{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} 必须是配置节")
        unknown = set(item) - set(_OVERRIDE_PRICE_KEYS) - {"when"}
        if unknown:
            raise ValueError(f"{where} 未知字段: {', '.join(sorted(unknown))}")
        when = item.get("when")
        if not isinstance(when, dict) or not when:
            raise ValueError(
                f"{where}.when 必填（条件表——time/days/dates/from/to）")
        unknown_w = set(when) - set(_WHEN_KEYS)
        if unknown_w:
            raise ValueError(
                f"{where}.when 未知字段: {', '.join(sorted(unknown_w))}")
        ts = te = None
        if "time" in when:
            t = when["time"]
            if not isinstance(t, str) or t.count("-") != 1:
                raise ValueError(
                    f"{where}.when.time 格式无效: {t!r}（期望 HH:MM-HH:MM）")
            ts, te = t.split("-")
            if not (_valid_hhmm(ts) and _valid_hhmm(te)):
                raise ValueError(
                    f"{where}.when.time 格式无效: {t!r}（期望 HH:MM-HH:MM）")
        days_raw = when.get("days") or []
        if not isinstance(days_raw, list) or not all(
                isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= 7
                for d in days_raw):
            raise ValueError(
                f"{where}.when.days 必须是 1-7 整数数组（ISO：1=周一…7=周日）")
        dates_raw = when.get("dates") or []
        if not isinstance(dates_raw, list) or not all(
                isinstance(d, str) and _valid_date(d) for d in dates_raw):
            raise ValueError(f"{where}.when.dates 必须是 YYYY-MM-DD 字符串数组")
        fd, td = when.get("from"), when.get("to")
        if fd is not None and not (isinstance(fd, str) and _valid_date(fd)):
            raise ValueError(f"{where}.when.from 必须是 YYYY-MM-DD")
        if td is not None and not (isinstance(td, str) and _valid_date(td)):
            raise ValueError(f"{where}.when.to 必须是 YYYY-MM-DD")
        if fd and td and fd >= td:
            raise ValueError(f"{where}.when.from 必须早于 when.to（to 为开区间）")
        # 规模档阈值（2026-10-11 多轨——V1：正整数 token 数）
        ctx_over = when.get("ctx_over")
        if ctx_over is not None and (isinstance(ctx_over, bool)
                                     or not isinstance(ctx_over, int)
                                     or ctx_over <= 0):
            raise ValueError(
                f"{where}.when.ctx_over 必须是正整数（token 数）——"
                f"实际: {ctx_over!r}")
        prices = {k: item[k] for k in _OVERRIDE_PRICE_KEYS if k in item}
        if not prices:
            raise ValueError(f"{where} 未覆盖任何价格（至少写一个 *_price）")
        out.append(PriceOverride(
            ctx_over=ctx_over,
            time_start=ts, time_end=te, days=tuple(days_raw),
            dates=tuple(dates_raw), from_date=fd, to_date=td, **prices))
    _check_tiers(preset, out)
    return out


_PRICE_KEY_SHORT = {"input_price": "input", "output_price": "output",
                    "reasoning_price": "reasoning",
                    "cache_read_price": "cache_read",
                    "cache_write_price": "cache_write"}


def _check_tiers(preset: str, overrides: list[PriceOverride]) -> None:
    """档位条目一致性校验（2026-10-11 多轨计费——**仅存在 ctx_over 时生效**）。

    含 ctx_over 的条目 = **档位条目**。多档命中时求值按"声明序后者覆盖"，
    故须保证两条不变量（否则静默给出混合档/低档价）：

    - V3：**档位条目覆盖相同的计费项集合**——否则"档1 改 input、档2 改
      output"会让 250K 请求得到混合价（input 取档1、output 取档2）；
    - V4：**ctx_over 按声明序非递减**——否则降序声明时"后者胜"取到低档
      （阈值相同 = 同档的不同条件变体，允许）。

    纯时间 override 不受任何约束（既有"只写了的项覆盖、其余继承"语义不变）。
    """
    tiered = [(i, ov) for i, ov in enumerate(overrides)
              if ov.ctx_over is not None]
    if not tiered:
        return
    ref_keys: frozenset[str] | None = None
    ref_idx = 0
    prev: int | None = None
    for i, ov in tiered:
        keys = frozenset(k for k in _OVERRIDE_PRICE_KEYS
                         if getattr(ov, k) is not None)
        if ref_keys is None:
            ref_keys, ref_idx = keys, i
        elif keys != ref_keys:
            _ref = "/".join(_PRICE_KEY_SHORT[k] for k in _OVERRIDE_PRICE_KEYS
                            if k in ref_keys)
            _cur = "/".join(_PRICE_KEY_SHORT[k] for k in _OVERRIDE_PRICE_KEYS
                            if k in keys)
            raise ValueError(
                f"[cost.presets.{preset}.overrides][{i}] 档位条目必须覆盖相同的"
                f"计费项集合（档位 [{ref_idx}]: {_ref}；本条: {_cur}）")
        if prev is not None and ov.ctx_over < prev:
            raise ValueError(
                f"[cost.presets.{preset}.overrides][{i}] 档位阈值必须按声明序"
                f"非递减（前档 {prev} ⇒ 本条 {ov.ctx_over}）——声明序即选档"
                f"优先级（后者胜 = 最高命中档）")
        prev = ov.ctx_over


def load_cost_presets(toml_config: dict | None) -> dict[str, ModelPricing]:
    """解析 [cost.presets.*] 自定义成本预设注册表。

    基础价目（绝对单价——旧配置零改动）：
    ```toml
    [cost.presets.my-model]
    input_price = 0.5
    output_price = 1.5
    reasoning_price = 1.5
    cache_read_price = 0.1
    symbol = "$"
    offset = "+08:00"                  # 条件求值的当地时区（可选）
    ```

    条件覆盖条目（2026-09-11 v2——峰谷/周末/限时/节假日；绝对单价——
    只写了的计费项覆盖，其余继承基础价目；多条目按声明序后者覆盖）：
    ```toml
    [[cost.presets.my-model.overrides]]
    when = { days = [1, 2, 3, 4, 5], time = "01:00-04:00" }
    input_price = 9.0
    output_price = 27.0
    ```

    规模档（2026-10-11 多轨计费——上下文长度分档，与 Claude/Gemini/GPT
    长上下文计费同构）：基础价目 = 低档；含 `ctx_over` 的条目 = 高档
    （本次调用 input_tokens **严格大于**阈值 ⇒ **整档换价**）。多档按阈值
    **升序**声明（声明序后者胜 = 最高命中档），且各档必须覆盖**相同的
    计费项集合**（V3/V4 校验——违反即拒载）：
    ```toml
    [[cost.presets.claude-long.overrides]]
    when = { ctx_over = 200000 }
    input_price = 6.0
    output_price = 30.0
    reasoning_price = 30.0
    cache_read_price = 0.6
    cache_write_price = 7.5
    ```

    返回：
        预设名 → ModelPricing（供 [providers.*] pricing 引用）

    异常：
        ValueError: 非配置节/未知字段/取值无效（调用方可见提示——不静默）
    """
    presets_cfg = ((toml_config or {}).get("cost") or {}).get("presets", {})
    # 2026-09-16（U1 暴露修复）：presets 容器类型校验——此前写成字符串等
    # 非表值时 .items() 抛 AttributeError（违反本函数文档契约"ValueError：
    # 非配置节"——配置错误语义应显式）
    if not isinstance(presets_cfg, dict):
        raise ValueError(
            "[cost.presets] 必须是配置表（[cost.presets.<名称>] 节）——"
            f"实际: {type(presets_cfg).__name__}")
    out: dict[str, ModelPricing] = {}
    for name, cfg in presets_cfg.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"[cost.presets.{name}] 必须是配置节（键值对）")
        unknown = (set(cfg) - set(_OVERRIDE_PRICE_KEYS)
                   - {"symbol", "offset", "overrides"})
        if unknown:
            raise ValueError(
                f"[cost.presets.{name}] 未知字段: {', '.join(sorted(unknown))}")
        offset = cfg.get("offset", "+00:00")
        if not _valid_offset(offset):
            raise ValueError(f"[cost.presets.{name}] offset 格式无效: {offset!r}"
                             f"（期望 +HH:MM/-HH:MM，如 +08:00）")
        # 覆盖条目先解析（其校验更具体）：错误只报一次——不让结构校验
        # （基础价目缺键）盖掉 override 细则
        overrides = tuple(_parse_overrides(name, cfg.get("overrides") or []))
        # 2026-10-16 审计 A（配置错误必须可见）：基础价目**必填**——缺键此前
        # 静默补内置 MiMo 价（0.8/2.0/2.0/0.2）⇒ 用户以为配了自己的价、实际
        # 混入了别人的价。缺键 ⇒ 拒载（点名缺哪个键 + 完整清单）；纪律与
        # `_parse_overrides` 的 V3/V4 同源（可见报错，不静默回退）。
        # cache_write_price **不在必填内**：其缺省是**语义**（None = 同
        # input_price——见 ModelPricing 字段注释），取用户自己的 input_price。
        missing = [k for k in _REQUIRED_PRESET_PRICE_KEYS if k not in cfg]
        if missing:
            raise ValueError(
                f"[cost.presets.{name}] 缺少计费项: {', '.join(missing)}"
                f"（必须写全: {', '.join(_REQUIRED_PRESET_PRICE_KEYS)}"
                "——缺键不再套用内置 MiMo 价）")
        out[name] = ModelPricing(
            input_price=cfg["input_price"],
            output_price=cfg["output_price"],
            reasoning_price=cfg["reasoning_price"],
            cache_read_price=cfg["cache_read_price"],
            cache_write_price=cfg.get("cache_write_price"),
            symbol=cfg.get("symbol", "$"),
            offset=offset,
            overrides=overrides,
        )
    # [[cost.match]] 有序匹配规则（默认无 = 行为逐字节不变；preset 引用校验：
    # 自定义预设 ∪ 内置工厂名——指向不存在的预设 fail-visible 拒载）
    rules = _parse_cost_match(
        ((toml_config or {}).get("cost") or {}).get("match"),
        set(out) | set(_PRICING_FACTORIES))
    return CostBook(out, rules)


def pricing_from_name(name: str, presets: dict[str, ModelPricing] | None = None) -> ModelPricing | None:
    """按名称解析成本配置：自定义预设 > 内置预设；未知返回 None（调用方回退）。"""
    if presets and name in presets:
        return presets[name]
    factory = _PRICING_FACTORIES.get(name)
    return factory() if factory else None


def resolve_pricing(spec: ProviderSpec, model: str,
                    presets: dict[str, ModelPricing] | None = None) -> tuple[ModelPricing, str]:
    """解析成本配置 + **来源描述**（定价规则透明——2026-10-02 定稿 C）。

    优先级链（用户定稿："明确 大于 匹配"；同级多中=表序首中）：
    1. **精确**：`spec.pricing` 明确绑定（dict 按模型键 / 字符串全模型——
       字符串 "custom" 是缺省哨兵不算绑定）
    2. **匹配**：`[[cost.match]]` 表序首中（仅未明确指定时——默认无规则=跳过）
    3. **custom 兜底**：预设名 "custom"（dict 未命中键的历史语义）
    4. **供应商身份内置**：`pricing_from_name(spec.id)`（mimo→mimo() 等）
    5. **未定价**：`ModelPricing.unpriced()`（tokens-only——不猜测汇率）

    Returns:
        (ModelPricing, 来源描述)——描述含命中规则/预设名（启动与切换打印用）
    """
    rules = getattr(presets, "match_rules", ()) or ()
    pricing_cfg = spec.pricing
    name = (pricing_cfg.get(model) if isinstance(pricing_cfg, dict)
            else pricing_cfg)
    explicit = ((name is not None) if isinstance(pricing_cfg, dict)
                else bool(name) and name != "custom")
    p = pricing_from_name(name, presets) if name else None
    if p is not None and explicit:
        return p, f"精确（{name}）"
    # 2. 匹配（[[cost.match]] 表序首中——明确未命中才进）
    for rule in rules:
        if rule.matches(model, getattr(spec, "id", "") or ""):
            rp = pricing_from_name(rule.preset, presets)
            if rp is not None:
                return rp, f"{rule.describe()} → {rule.preset}"
    # 3. custom 兜底（历史语义——dict 未命中键 = 预设名 "custom"）
    if p is not None:
        return p, f"兜底（{name}）"
    # 4. 供应商身份内置
    p = pricing_from_name(getattr(spec, "id", "") or "", presets)
    if p is not None:
        return p, f"内置（{getattr(spec, 'id', '')}）"
    return ModelPricing.unpriced(), "未定价（tokens-only）"


def pricing_for(spec: ProviderSpec, model: str, presets: dict[str, ModelPricing] | None = None) -> ModelPricing:
    """按供应商+模型解析成本配置（模型级定价）——`resolve_pricing` 的价格面。

    spec.pricing 形态：
    - 字符串：全模型同价
    - {模型名: 预设名}：按模型定价（未知模型 → 默认价格，不阻断）

    兜底链（2026-08-19 A3——用户定稿"寻找其配置模型供应商计费——否则
    使用默认"）：
    1. spec.pricing 配置（模型级 dict/字符串名）→ pricing_from_name
       （[cost.presets.*] → 内置工厂按名）
    2. 未命中 → 按**供应商身份**找内置计费：pricing_from_name(spec.id)
       —— spec.id="mimo" → ModelPricing.mimo()；"deepseek" → deepseek()
       —— 此前 spec.pricing 缺省 "custom" 不在内置工厂——即使供应商有
       内置定价也不会被用上——直接掉通用默认（主/子计费不一致）
    3. 仍未命中（未知供应商 id）→ ModelPricing.unpriced()（tokens-only——
       A′5 2026-09-12 用户决策：未配置定价不折算金额、不猜测汇率——
       此前通用默认 MiMo 汇率会让跨模型成本静默失真）

    主/子智能体同一加载逻辑（main.py 与子代理均调本函数——差异只有传入
    spec：主=active_spec/子=parsed_spec 或 active_spec——各自供应商计费）。

    返回：
        ModelPricing（恒非 None——配置/供应商内置/通用默认三阶兜底）
    """
    return resolve_pricing(spec, model, presets)[0]


def _override_entry(ov: PriceOverride) -> dict:
    """覆盖条目 → 目录 JSON（when 条件 + 覆盖单价——省略未写项）。"""
    when: dict[str, Any] = {}
    if ov.ctx_over is not None:
        when["ctx_over"] = ov.ctx_over
    if ov.time_start and ov.time_end:
        when["time"] = f"{ov.time_start}-{ov.time_end}"
    if ov.days:
        when["days"] = list(ov.days)
    if ov.dates:
        when["dates"] = list(ov.dates)
    if ov.from_date:
        when["from"] = ov.from_date
    if ov.to_date:
        when["to"] = ov.to_date
    entry: dict[str, Any] = {"when": when}
    for key, val in (("input", ov.input_price), ("output", ov.output_price),
                     ("reasoning", ov.reasoning_price),
                     ("cache_read", ov.cache_read_price),
                     ("cache_write", ov.cache_write_price)):
        if val is not None:
            entry[key] = val
    return entry


def build_model_catalog(providers: dict | None, toml_config: dict | None = None,
                        cost_presets: dict | None = None,
                        at: float | None = None, *,
                        provider: str = "", top: int | None = None,
                        offset: int = 0) -> str:
    """构建模型目录文本（2026-08-19 P3'——model_info 工具数据源）。

    格式：JSONL——每个模型单独一行（一个 JSON 对象）——模型最易解析形态
    （字段全名——无分隔歧义——token 开销可控——provider 过滤可减）。
    能力字段 = resolve_model_config 全部键（**完整被配置的能力——不遗漏——
    判断模型适配的根本**——2026-08-19 用户明确——含 [models.*] 用户覆盖
    非仅内置表）。成本 = spec.pricing 名 → [cost.presets.*]/内置工厂解析
    （每百万 token 单位——未配置 null——诚实标记——不显示兜底默认价）。

    时变定价（2026-09-11 v2）：
    - 基础价目为平铺字段；有条件覆盖时追加 `offset` + `overrides`
      （when 条件 + 绝对单价）与 `now`（**查询时刻生效价**——`at` 标注）；
    - `now` 语义：查询时刻参考值；**实际计费按每次调用完成时刻快照**——
      由展示层每次查询时调用本函数生成（model_info 的 catalog_provider）。

    Args:
        providers: [providers.*] 解析产物（id → ProviderSpec）
        toml_config: 合并后配置（[models.*] 覆盖/档位解析用）
        cost_presets: [cost.presets.*] 解析产物（成本预设注册表）
        at: epoch 秒（None = 当前——`now` 渲染用；测试注入固定时钟保证确定性）

    Returns:
        JSONL 文本（每行一个模型 JSON 对象；空注册表 = 空串）
    """
    import json

    from deeparche.orch.model_descriptor import build_model_descriptor

    lines: list[str] = []
    for pid, spec in (providers or {}).items():
        models = tuple(getattr(spec, "models", ()) or ())
        if not models:
            # 未限定列表——任意模型名直传——占位行（不编造档位/能力）
            lines.append(json.dumps({
                "provider": pid, "model": "*任意*（未限定列表——任意模型名直传）",
                "thinking": None, "efforts": [],
                "cost": None, "caps": {},
            }, ensure_ascii=False))
            continue
        for m in models:
            # 2026-11-13（OUT-000231 T1）：目录能力与展示面同源——声明模态
            # 不裁剪；协议只改 status（available/blocked/unknown）；video/
            # context/output/thinking 是配置值。sampling/extra 不进目录。
            desc = build_model_descriptor(
                spec, m, toml_config, protocol=getattr(spec, "protocol", ""))
            # 成本（toml [cost] 配置——每百万 token 单位——未配置 null：
            # pricing_from_name None = 预设/内置工厂均未命中——诚实标记）
            pname = (spec.pricing.get(m, "") if isinstance(spec.pricing, dict)
                     else (spec.pricing or ""))
            p = pricing_from_name(pname, cost_presets) if pname else None
            cost = None
            if p is not None:
                cost = {
                    "symbol": p.symbol, "input": p.input_price,
                    "output": p.output_price, "reasoning": p.reasoning_price,
                    "cache_read": p.cache_read_price, "unit": "per 1M tokens",
                }
                if p.cache_write_price is not None:
                    cost["cache_write"] = p.cache_write_price  # 缺省=同 input（不占位）
                if p.overrides:
                    # 时段规则 + 查询时刻生效价（2026-09-11 v2）
                    cost["offset"] = p.offset
                    cost["overrides"] = [_override_entry(ov) for ov in p.overrides]
                    # 规模档（2026-10-11 多轨计费）：`now` **不含规模维度**
                    # ——无调用 usage 无法判档（诚实标注，不猜）
                    if any(ov.ctx_over is not None for ov in p.overrides):
                        cost["now_scope"] = "time-only（规模档按调用 usage 判定）"
                    _at = at if at is not None else _time.time()
                    _rates = p.rates_at(_at)
                    cost["now"] = {
                        "at": local_time(_at, p.offset).isoformat(timespec="minutes"),
                        "input": _rates["input"],
                        "output": _rates["output"],
                        "reasoning": _rates["reasoning"],
                        "cache_read": _rates["cache"],
                    }
                    if _rates.get("cache_write") is not None:
                        cost["now"]["cache_write"] = _rates["cache_write"]
            caps = {
                "thinking": desc.thinking,
                "thinking_effort": desc.thinking_effort,
                "thinking_efforts": list(desc.thinking_efforts),
                "max_output_tokens": desc.max_output_tokens,
                "context_window": desc.context_window,
                "modalities": list(desc.declared_modalities),
                "protocol_modalities": list(desc.protocol_modalities),
                "modality_statuses": [
                    {"modality": st.modality, "status": st.status}
                    for st in desc.modality_statuses
                ],
                "video_fps": desc.video_fps,
                "video_resolution": desc.video_resolution,
            }
            row = {
                "provider": pid, "model": m,
                "thinking": desc.thinking,
                "efforts": list(desc.thinking_efforts),
                "cost": cost,
                "caps": caps,
            }
            if desc.model_map_applied:
                row["profile"] = desc.profile
            lines.append(json.dumps(row, ensure_ascii=False))
    # 2026-11-13（OUT-000233）：provider 过滤后分页——JSONL 保持每行一个
    # 模型对象；仅在**分页生效**时追加单独 `_page` 元数据行，不混入非 JSON。
    rows = lines
    if provider:
        marker = f'"provider": "{provider}"'
        rows = [ln for ln in rows if marker in ln]
    total = len(rows)
    page_offset = max(0, int(offset or 0))
    page_top = int(top or 0)
    if not (page_top or page_offset):
        return "\n".join(rows)
    if not rows:
        return ""
    if page_top and total <= page_top and not page_offset:
        return "\n".join(rows)          # 不超页 => 原样（无 _page 噪声）
    page = (rows[page_offset:page_offset + page_top] if page_top
            else rows[page_offset:])
    meta = {"_page": {
        "total": total, "offset": page_offset, "shown": len(page),
        "remaining": max(0, total - page_offset - len(page)),
    }}
    return "\n".join(page + [json.dumps(meta, ensure_ascii=False)])


@dataclass(frozen=True)
class ProviderSpec:
    """供应商描述（不可变）。

    属性：
        id: 供应商标识（toml 节名，如 mimo / deepseek）
        name: 显示名称（选择器展示用）
        base_url: API 端点
        api_key: 凭证——**两种写法都支持**（2026-10-14 收束 + 用户裁定）：
            ① `"${MIMO_API_KEY}"` = **环境变量加载语句**（从环境读）；
            ② 其他字符串 = **直接当凭证**（明文——用户自己配置、自己负责）。
            旧 `api_key = "${MIMO_API_KEY}"` 的裸名字属**隐含设计**，已废除：
            "读环境变量"必须写成 `${VAR}`，但**明文仍允许**（不限制用户）
        protocol: 协议（compatible | responses | claude | systemone）
            —— 前三种为**对话协议**；`systemone` 为**判别型**（非对话）
        pricing: 成本预设名（ModelPricing 键）
        models: 可用模型列表（空元组 = 不限定，接受任意模型名）
        default_model: 默认模型（models 首项；未限定列表时需显式指定）
        model_map: wire model ID → `[models]` profile ID 的精确映射
            （只影响能力解析，不改变发给 API 的 wire ID / pricing）
        append_suffix: 自动补全 base_url 路径后缀开关
        headers: 供应商级自定义请求头**原始模板**（值可含 ${ENV}——密钥
            不进 toml）；A′5 2026-09-12 起**惰性解析**：构建 adapter 时经
            resolve_headers(spec) 插值——未选中供应商引用缺失变量不再
            导致启动失败（选中仍硬失败——配置错误可见）
        request_extensions: 顶层 body 扩展原始模板（2026-10-21 affinity；
            如 prompt_cache_key；只做顶层键，值支持 {affinity_key}）
    """

    id: str
    name: str
    base_url: str
    api_key: str
    protocol: str
    pricing: str | dict[str, str] = "custom"  # 预设名（全模型）或 {模型名: 预设名}（按模型）
    models: tuple[str, ...] = field(default_factory=tuple)
    default_model: str = ""
    model_map: dict[str, str] = field(default_factory=dict)
    append_suffix: bool = True  # 自动补全 base_url 路径后缀（/v1、/anthropic）；特殊 API 可禁用
    headers: dict[str, str] = field(default_factory=dict)  # 自定义请求头（如 x-opencode-session）
    # 顶层请求 body 扩展（2026-10-21 affinity）：如 prompt_cache_key；
    # 值支持 ${ENV}/{affinity_key} 等占位符；只做顶层键（点路径后续）。
    request_extensions: dict[str, str] = field(default_factory=dict)
    # 供应商显式缓存配置（2026-10-21 TTL）：
    # OpenAI: {"options": {"mode": "explicit", "ttl": "30m"}}
    # Claude:  {"ttl": "5m"|"1h", "breakpoints": {...}}
    prompt_cache: dict | None = None
    # 连接细节（R1 尾巴 2026-09-16——[providers.<id>].timeout/max_retries
    # 配置键单源；与 append_suffix/headers 同层：装配 → BuildConfig →
    # build_llm_client；默认 = llm.constants——不配不改行为）
    timeout: float = DEFAULT_TIMEOUT_S
    max_retries: int = DEFAULT_MAX_RETRIES

    def affinity_fields(self) -> tuple[str, ...]:
        """配置中实际使用 `{affinity_key}` 的字段（headers/request_extensions）。"""
        out: list[str] = []
        for section, mapping in (
                ("headers", self.headers),
                ("request_extensions", self.request_extensions)):
            for key, value in (mapping or {}).items():
                if "{affinity_key}" in str(value):
                    out.append(f"{section}.{key}")
        return tuple(out)

    @property
    def display(self) -> str:
        """选择器标题：名称 (id)。"""
        return f"{self.name} ({self.id})"


#: 环境变量名模式（**单源**——B4 2026-10-16）：`${ENV}` 插值的两处消费方
#: 共用它。两处正则**形态不同**（正当分流）：本模块的 `_ENV_RE` 整体匹配
#: `${ENV}`；`product/orch/template.py::_TOKEN_RE` 把它与 `{{`/`{name}`
#: 合并成**单遍模式**（命名组）。统一的是**名字模式**，不是整条正则。
ENV_NAME_PATTERN = r"[A-Za-z_][A-Za-z0-9_]*"

_ENV_RE = re.compile(r"\$\{(" + ENV_NAME_PATTERN + r")\}")

_MISSING_POLICIES = ("warn", "error", "ignore")


@dataclass(frozen=True)
class EnvPolicy:
    """环境变量解析策略（平台级通用机制——不携带产品配置语义）。

    `env=None` 使用 `os.environ`；传入 Mapping 时**只读该映射**（不双读
    os.environ）。`missing` 三档：warn（默认，告警并保留原样）/ error（抛
    ValueError）/ ignore（静默保留原样）。
    """

    env: Mapping[str, str] | None = None
    missing: str = "warn"

    def __post_init__(self) -> None:
        if self.missing not in _MISSING_POLICIES:
            raise ValueError(
                f"EnvPolicy.missing 只能是 {'/'.join(_MISSING_POLICIES)}，"
                f"实际 {self.missing!r}")


@dataclass(frozen=True)
class ValueProvenance:
    """配置值来源标签（sidecar——只记录 env 变量名，绝不记录值）。

    kind：literal（字面量）/ env（整串 `${VAR}`）/ mixed（串内插值）/
    missing（缺失保留原样）/ template（headers 延迟模板）/ default（代码默认）。
    """

    kind: str
    env_refs: tuple[str, ...] = ()
    resolved: bool = True

    @property
    def env_derived(self) -> bool:
        """是否 env-derived（隐私候选：env/mixed/missing）。"""
        return self.kind in ("env", "mixed", "missing")


def _env_mapping(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def resolve_env_value(value: str, where: str, *,
                      env: Mapping[str, str] | None = None) -> str:
    """值 ${ENV} 插值（2026-09-10——密钥/会话令牌不进 toml）。

    缺失或空值 → ValueError（显式——配置错误不可见是更大的坑）。
    A′5 2026-09-12：供应商请求头仅经 resolve_headers 在**使用点**调用（惰性）；
    2026-09-15：提升为公共（MCP headers 复用同源——装配侧启动点插值）。
    `env` 给定则只读该映射（有效 env 由读取方传入，不双读 os.environ）。
    """
    source = _env_mapping(env)

    def _sub(m: "re.Match[str]") -> str:
        name = m.group(1)
        env_val = source.get(name)
        if not env_val:
            raise ValueError(f"{where} 引用的环境变量 {name} 未设置")
        return env_val
    return _ENV_RE.sub(_sub, value)


def resolve_headers(spec: ProviderSpec,
                    render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
                    *, env: Mapping[str, str] | None = None
                    ) -> dict[str, str]:
    """供应商请求头解析（A′5 2026-09-12 惰性；H1 2026-09-25 统一渲染接入）。

    - `render=None`（平台路径）：仅 `${ENV}` 插值（既有行为——使用点硬失败）；
    - `render` 给定（产品路径）：返回**原始模板**——由注入的渲染器在请求前
      统一 render（`${ENV}` + `{占位符}` 同一遍——单源；错误含键路径）。

    load_providers 阶段只保留原始模板——未选中供应商引用缺失变量不会
    导致启动失败；选中并在构建 adapter 时仍硬失败（配置错误可见）。
    """
    if render is not None:
        return dict(spec.headers or {})
    where = f"[providers.{spec.id}] headers"
    return {hk: resolve_env_value(hv, f"{where}.{hk}", env=env)
            for hk, hv in (spec.headers or {}).items()}


def resolve_request_extensions(
    spec: ProviderSpec,
    render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    *, env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """供应商顶层 body 扩展解析（2026-10-21 affinity）。

    与 `resolve_headers` 同语义：render=None → 仅 ${ENV} 插值；
    render 给定 → 返回原始模板，请求前统一渲染。
    """
    raw = getattr(spec, "request_extensions", {}) or {}
    if render is not None:
        return dict(raw)
    where = f"[providers.{getattr(spec, 'id', '')}] request_extensions"
    return {k: resolve_env_value(v, f"{where}.{k}", env=env)
            for k, v in raw.items()}


def _parse_provider(pid: str, cfg: dict) -> ProviderSpec:
    """解析单个 [providers.<pid>] 节（含字段校验，缺必填明确报错）。"""
    missing = [k for k in ("base_url", "api_key") if not cfg.get(k)]
    if missing:
        raise ValueError(f"[providers.{pid}] 缺少必填字段: {', '.join(missing)}")
    protocol = cfg.get("protocol", "compatible")
    if protocol not in _PROTOCOLS:
        raise ValueError(f"[providers.{pid}] 非法 protocol: {protocol!r}（可用: {'/'.join(_PROTOCOLS)}）")
    pricing = cfg.get("pricing", "custom")
    # pricing 支持两种形态：预设名（全模型同价）或 {模型名: 预设名}（按模型定价）
    if isinstance(pricing, dict):
        for m, name in pricing.items():
            if not isinstance(name, str):
                raise ValueError(f"[providers.{pid}] pricing 值必须是预设名字符串")
    elif not isinstance(pricing, str):
        raise ValueError(f"[providers.{pid}] pricing 必须是预设名或 {{模型名: 预设名}} 字典")
    models = tuple(cfg.get("models") or ())
    # 精确模型映射（wire ID → [models] profile ID）：只选能力配置，
    # 不改变 API wire ID / pricing。目标 profile 的存在性由 load_providers
    # 在完整 toml（含 [models]）上校验。
    model_map_raw = cfg.get("model_map")
    model_map: dict[str, str] = {}
    if model_map_raw is not None:
        if not isinstance(model_map_raw, dict):
            raise ValueError(
                f"[providers.{pid}].model_map 必须是表"
                "（[providers.<id>.model_map] 或内联表）")
        for wire, profile in model_map_raw.items():
            if not isinstance(wire, str) or not wire.strip():
                raise ValueError(
                    f"[providers.{pid}].model_map 的 key 必须是非空字符串"
                    f"（实际: {wire!r}）")
            if not isinstance(profile, str) or not profile.strip():
                raise ValueError(
                    f"[providers.{pid}].model_map[{wire!r}] 的 value 必须是非空字符串"
                    f"（实际: {profile!r}）")
            if wire == "*" or profile == "*":
                raise ValueError(
                    f"[providers.{pid}].model_map[{wire!r}] 不允许 \"*\""
                    "（key 是 wire ID，value 是 profile ID；均不得通配）")
            if models and wire not in models:
                raise ValueError(
                    f"[providers.{pid}].model_map[{wire!r}] 的 key 不在 models 列表内"
                    f"（可用: {', '.join(models)}）")
            model_map[wire] = profile
    # 自定义请求头（2026-09-10）：[providers.<id>.headers] 子表；值字符串
    # + ${ENV} 插值（A′5 2026-09-12 惰性——原始模板存 spec，使用点解析）
    headers_raw = cfg.get("headers") or {}
    if not isinstance(headers_raw, dict):
        raise ValueError(f"[providers.{pid}] headers 必须是键值对表（[providers.{pid}.headers]）")
    headers: dict[str, str] = {}
    for hk, hv in headers_raw.items():
        if not isinstance(hv, str):
            raise ValueError(f"[providers.{pid}] headers.{hk} 值必须是字符串")
        headers[str(hk)] = hv
    # 顶层 body 扩展（2026-10-21）：只接受顶层键；点路径暂不支持（fail-visible）
    ext_raw = cfg.get("request_extensions") or {}
    if not isinstance(ext_raw, dict):
        raise ValueError(
            f"[providers.{pid}] request_extensions 必须是键值对表"
            "（[providers.<id>.request_extensions]）")
    request_extensions: dict[str, str] = {}
    for ek, ev in ext_raw.items():
        key = str(ek).strip()
        if not key:
            raise ValueError(f"[providers.{pid}] request_extensions 键不能为空")
        if "." in key:
            raise ValueError(
                f"[providers.{pid}] request_extensions.{key} 暂不支持点路径"
                "（当前只做顶层键）")
        if not isinstance(ev, str):
            raise ValueError(
                f"[providers.{pid}] request_extensions.{key} 值必须是字符串")
        request_extensions[key] = ev
    # 显式缓存配置（2026-10-21 TTL）：[providers.<id>.prompt_cache]
    # - options 子表（OpenAI prompt_cache_options）或 mode/ttl 顶层键；
    # - Claude 的 ttl 只允许 5m/1h（协议能力，配置期可见）；
    # - breakpoints 子表透传（后续按协议扩展）。
    prompt_cache: dict | None = None
    pc_raw = cfg.get("prompt_cache")
    if pc_raw is not None:
        if not isinstance(pc_raw, dict):
            raise ValueError(
                f"[providers.{pid}] prompt_cache 必须是表"
                "（[providers.<id>.prompt_cache]）")
        pc = dict(pc_raw)
        opts = pc.get("options")
        if opts is None:
            opts = {}
            if "mode" in pc:
                opts["mode"] = pc["mode"]
            if "ttl" in pc:
                opts["ttl"] = pc["ttl"]
            if opts:
                pc["options"] = opts
        elif not isinstance(opts, dict):
            raise ValueError(
                f"[providers.{pid}] prompt_cache.options 必须是表")
        bps = pc.get("breakpoints")
        if bps is not None and not isinstance(bps, dict):
            raise ValueError(
                f"[providers.{pid}] prompt_cache.breakpoints 必须是表")
        ttl = pc.get("ttl") or (pc.get("options") or {}).get("ttl")
        if protocol == "claude" and ttl and str(ttl) not in ("5m", "1h"):
            raise ValueError(
                f"[providers.{pid}] claude prompt_cache.ttl 只支持 5m|1h"
                f"——实际: {ttl!r}")
        prompt_cache = pc
    # 连接细节（R1 尾巴 2026-09-16）：timeout 正数（秒）；max_retries ≥ 0
    # 整数——配置错误可见（拒绝装配，不静默回默认）
    timeout = cfg.get("timeout", DEFAULT_TIMEOUT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError(
            f"[providers.{pid}] timeout 必须是正数（秒）——实际: {timeout!r}")
    max_retries = cfg.get("max_retries", DEFAULT_MAX_RETRIES)
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise ValueError(
            f"[providers.{pid}] max_retries 必须是 ≥0 的整数——实际: {max_retries!r}")
    return ProviderSpec(
        id=pid,
        name=cfg.get("name") or pid,
        base_url=cfg["base_url"].rstrip("/"),
        api_key=cfg["api_key"],
        protocol=protocol,
        pricing=pricing,
        models=models,
        # 默认模型：显式 default_model > models 首项 > 空
        default_model=cfg.get("default_model") or (models[0] if models else ""),
        model_map=model_map,
        append_suffix=cfg.get("append_suffix", True),
        headers=headers,
        request_extensions=request_extensions,
        prompt_cache=prompt_cache,
        timeout=float(timeout),
        max_retries=int(max_retries),
    )


def load_providers(toml_config: dict | None) -> dict[str, ProviderSpec]:
    """从 toml [providers.*] 构建供应商注册表（必配——已删除 .env 单供应商旧设计）。

    参数：
        toml_config: 合并后的配置字典（含 [providers] 节）

    返回：
        id → ProviderSpec 映射；未配置任何供应商时返回空 dict（调用方引导配置）。

    异常：
        ValueError: providers 配置存在但含非法项（缺字段/非法协议/非配置节）
    """
    providers_cfg = (toml_config or {}).get("providers", {})
    if not isinstance(providers_cfg, dict):
        raise ValueError("[providers] 必须是配置节（[providers.<id>]）")
    models_cfg = (toml_config or {}).get("models") or {}
    registry: dict[str, ProviderSpec] = {}
    for pid, cfg in providers_cfg.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"[providers.{pid}] 必须是配置节（键值对）")
        spec = _parse_provider(pid, cfg)
        for wire, profile in spec.model_map.items():
            if not isinstance(models_cfg, dict) or profile not in models_cfg:
                raise ValueError(
                    f"[providers.{pid}].model_map[{wire!r}] 指向未定义的 "
                    f'[models."{profile}"]')
        registry[pid] = spec
    return registry


def api_key_env_name(api_key: str) -> str:
    """从 `api_key` 提取环境变量名（**错误提示与引导用**）。

    仅当值形如 `${VAR}` 时返回变量名；**明文**或空 ⇒ `""`
    （明文场景凭证非空，不会走到"缺失"提示）。
    """
    m = _ENV_RE.fullmatch(str(api_key or "").strip())
    return m.group(1) if m else ""


def resolve_env_ref(raw: object, *,
                    env: Mapping[str, str] | None = None) -> str:
    """取值——**环境变量加载语句 `${VAR}` 的唯一解析实现**（2026-10-14 用户裁定）。

    `[定位]` 本函数是 `${VAR}` 解析的**权威落点**：

    - **不在 `core`**——内核只应接收**已解析的明确值**；"去环境里取值"属
      配置/接入职责，不是内核六件事（用户 2026-10-14 纠正："对于 core 来说难道
      看到的不应该是最明确的信息（解析后）吗？"）；
    - **在 `orch`**——平台层里"供应商 / 配置"的归属层，且与 `_ENV_RE` /
      `resolve_env_value` 同源；`product` 侧（`code_index` / `feishu`）经
      **契约白名单**合法复用；
    - **`protocols/**` 不涉及**——它收 `api_key` **终值**，从不解析。

    语义（**不限制用户怎么配**）：

    - 值形如 `${VAR}` ⇒ 从该环境变量读；
    - 其他值 ⇒ **直接当值用**（明文——用户自己配置、自己负责）；
    - `${VAR}` 所指变量缺失 ⇒ 返回**空串**（调用方决定拒绝还是回退）。

    `env` 给定则只读该映射（有效 env 由读取方传入，不双读 os.environ）。
    `[收束]` 旧写法（字段名带 `_env` 后缀、值为裸名字）属**隐含设计**，已废除：
    "读环境变量"必须写成 `${VAR}`，但**明文仍允许**。
    """
    text = str(raw or "").strip()
    m = _ENV_RE.fullmatch(text)
    if m is None:
        return text
    return _env_mapping(env).get(m.group(1), "")


def resolve_api_key(spec: ProviderSpec, *,
                    env: Mapping[str, str] | None = None) -> str:
    """读取供应商凭证（`api_key` 取值——语义见 `resolve_env_ref`）。"""
    return resolve_env_ref(spec.api_key, env=env)


def api_key_hint(api_key: object, *, where: str = "") -> str:
    """凭证缺失时的**可读指引**（错误消息单源——避免各处拼串/留空变量名）。

    统一解析（2026-10-15）后 `api_key` **通常是终值** ⇒ 无法反查变量名，
    指引退化为**键路径**（如 `[providers.mimo].api_key`）；若值仍形如 `${VAR}`
    （未解析或用户显式写变量引用）⇒ 给出变量名。
    """
    name = api_key_env_name(str(api_key or ""))
    if name:
        return f"环境变量 {name}"
    return f"{where}.api_key" if where else "api_key"


def _typed_type_for(path: str, typed: Mapping[str, str]) -> str | None:
    """按点路径查 typed 目标类型（支持 `*` 单段通配与 `[]` 列表下标）。

    动态键名本身含点号（如 `[models."mimo-v2.6-pro"]`）时回退到多段通配
    匹配（`*` 至少消费一段）；先精确/单段命中，保持既有匹配规则优先。
    """
    if not typed or not path:
        return None
    if path in typed:
        return typed[path]
    norm = re.sub(r"\[\d+\]", "[]", path)
    parts = norm.split(".")
    for pattern, type_name in typed.items():
        pparts = pattern.split(".")
        if len(pparts) != len(parts):
            continue
        if all(p == "*" or p == a for p, a in zip(pparts, parts)):
            return type_name

    def _match(pparts: list[str], ps: list[str]) -> bool:
        if not pparts:
            return not ps
        head = pparts[0]
        if head == "*":
            return any(_match(pparts[1:], ps[i:])
                       for i in range(1, len(ps) + 1))
        return bool(ps) and head == ps[0] and _match(pparts[1:], ps[1:])

    for pattern, type_name in typed.items():
        if _match(pattern.split("."), parts):
            return type_name
    return None


def _coerce_typed_env(text: str, type_name: str, where: str,
                      refs: tuple[str, ...]) -> object:
    """仅对 env-origin 字符串按目标类型解析；非法值 fail-visible（不回显值）。"""
    refs_text = ", ".join(refs)
    if type_name == "int":
        if not re.fullmatch(r"[+-]?[0-9]+", text.strip()):
            raise ValueError(
                f"{where} 来自环境变量 {refs_text} 的值无法解析为 int")
        return int(text.strip())
    if type_name == "float":
        try:
            value = float(text.strip())
        except ValueError:
            raise ValueError(
                f"{where} 来自环境变量 {refs_text} 的值无法解析为 float"
            ) from None
        if not math.isfinite(value):
            raise ValueError(
                f"{where} 来自环境变量 {refs_text} 的值不是有限 float")
        return value
    if type_name == "bool":
        low = text.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
        raise ValueError(
            f"{where} 来自环境变量 {refs_text} 的值无法解析为 bool"
            "（只接受 true/false）")
    raise ValueError(f"{where} 未知 typed env 目标类型 {type_name!r}")


def _collect_env_refs(node: object) -> tuple[str, ...]:
    refs: list[str] = []

    def _walk(value: object) -> None:
        if isinstance(value, str):
            refs.extend(m.group(1) for m in _ENV_RE.finditer(value))
        elif isinstance(value, dict):
            for v in value.values():
                _walk(v)
        elif isinstance(value, list):
            for v in value:
                _walk(v)

    _walk(node)
    return tuple(refs)


def _record_template_leaves(node: object, path: str,
                            provenance: dict[str, ValueProvenance] | None) -> None:
    if provenance is None:
        return
    if isinstance(node, dict):
        if not node:
            provenance[path] = ValueProvenance("template", (), False)
            return
        for key, val in node.items():
            child = f"{path}.{key}" if path else str(key)
            _record_template_leaves(val, child, provenance)
        return
    if isinstance(node, list):
        if not node:
            provenance[path] = ValueProvenance("template", (), False)
            return
        for i, val in enumerate(node):
            _record_template_leaves(val, f"{path}[{i}]", provenance)
        return
    refs = tuple(m.group(1) for m in _ENV_RE.finditer(node)) \
        if isinstance(node, str) else ()
    provenance[path] = ValueProvenance("template", refs, False)


def resolve_env_tree(node: object, *, where: str = "",
                     skip_keys: frozenset[str] = frozenset({"headers"}),
                     strict: bool = True,
                     env: Mapping[str, str] | None = None,
                     missing: str | None = None,
                     provenance: dict[str, ValueProvenance] | None = None,
                     typed: Mapping[str, str] | None = None,
                     path: str = "") -> object:
    """递归解析配置树里的 `${VAR}`（**配置加载出口的唯一应用点**—2026-10-15 用户裁定）。

    `[解析器单一]` 对每个字符串使用 `_ENV_RE`（与 `resolve_env_value` 同源）。
    规则：整串 `"${VAR}"` ⇒ env；串内含 `${VAR}` ⇒ mixed 插值；无 `${VAR}` ⇒
    literal；引用缺失/为空 ⇒ 按 `missing` 策略（warn 告警保留原样 / error 抛
    ValueError / ignore 静默保留原样）。`strict` 为旧参数：`missing=None` 时
    `strict=True → error`、`strict=False → warn`。

    `[env]` `None` 使用 `os.environ`；传入 Mapping 时**只读该映射**（不双读）。

    `[skip_keys]` 默认跳过 `headers`：其 `${ENV}` 属**模板**契约（延迟到使用点
    渲染），原样保留并在 provenance 标 `template`。

    `[provenance]` 传入 dict 时写入 `path → ValueProvenance`（只记 env 变量名，
    绝不记值）。`[typed]` 路径 → int/float/bool：**仅 env-origin** 字符串按目标
    类型解析；字面量不做类型转换（字面类型错误仍由下游 fail-visible）。
    """
    if missing is None:
        missing = "error" if strict else "warn"
    if missing not in _MISSING_POLICIES:
        raise ValueError(
            f"missing 只能是 {'/'.join(_MISSING_POLICIES)}，实际 {missing!r}")
    source = _env_mapping(env)
    typed_map = typed or {}

    def _record(p: str, kind: str, refs: tuple[str, ...], resolved: bool) -> None:
        if provenance is not None:
            provenance[p] = ValueProvenance(kind, refs, resolved)

    if isinstance(node, str):
        key_path = where or "配置"
        refs = tuple(m.group(1) for m in _ENV_RE.finditer(node))
        if not refs:
            _record(path, "literal", (), True)
            return node
        missing_names = [name for name in refs if not source.get(name)]
        if missing_names:
            if missing == "error":
                return resolve_env_value(node, key_path, env=source)
            if missing == "warn":
                import warnings
                warnings.warn(
                    f"[配置] {key_path} 引用的环境变量 {missing_names[0]} "
                    "未设置（该字段保留原样）",
                    RuntimeWarning, stacklevel=2)
            _record(path, "missing", refs, False)
            return node
        resolved = _ENV_RE.sub(lambda m: source[m.group(1)], node)
        kind = "env" if _ENV_RE.fullmatch(node) else "mixed"
        target_type = _typed_type_for(path, typed_map)
        if target_type is not None:
            resolved = _coerce_typed_env(resolved, target_type, key_path, refs)
        _record(path, kind, refs, True)
        return resolved
    if isinstance(node, dict):
        out: dict[object, object] = {}
        if not node:
            _record(path, "literal", (), True)
            return out
        for key, val in node.items():
            child = f"{where}.{key}" if where else str(key)
            child_path = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and key in skip_keys:
                out[key] = val            # 模板契约字段：原样留给各自单源
                refs = _collect_env_refs(val)
                _record(child_path, "template", refs, False)
                _record_template_leaves(val, child_path, provenance)
                continue
            out[key] = resolve_env_tree(
                val, where=child, skip_keys=skip_keys, strict=strict,
                env=source, missing=missing, provenance=provenance,
                typed=typed_map, path=child_path)
        return out
    if isinstance(node, list):
        if not node:
            _record(path, "literal", (), True)
            return []
        return [resolve_env_tree(
                    v, where=f"{where}[{i}]", skip_keys=skip_keys,
                    strict=strict, env=source, missing=missing,
                    provenance=provenance, typed=typed_map,
                    path=f"{path}[{i}]")
                for i, v in enumerate(node)]
    _record(path, "literal", (), True)
    return node


def select_model(spec: ProviderSpec, requested: str | None) -> str:
    """解析模型选择（0.8.0 审计 B2——精确匹配 only，不猜测）。

    规则（按优先级）：
    1. requested 在 spec.models 中精确匹配 → 直用
    2. requested 存在但 spec.models 为空（未限定列表）→ 直传（显式语义）
    3. requested 为空 → spec.default_model（未限定且无默认 → 报错）

    异常：
        ValueError: 无法解析（不在可用列表 / 无默认）
    """
    if requested:
        if requested in spec.models:
            return requested
        if spec.models:
            raise ValueError(
                f"模型 {requested!r} 不在供应商 {spec.id} 的可用列表"
                f"（可用: {', '.join(spec.models)}）")
        return requested  # 未限定列表 → 直传（显式配置语义）
    if spec.default_model:
        return spec.default_model
    raise ValueError(
        f"供应商 {spec.id!r} 未限定模型列表且未指定默认模型，请使用 /model <名称> 指定")


def build_llm_client(
    *,
    protocol: str,
    base_url: str,
    api_key: str,
    model: str,
    thinking: ThinkingConfig | None = None,
    max_output_tokens: int | None = None,
    sampling: Any = None,
    append_suffix: bool = True,
    headers: dict[str, str] | None = None,
    headers_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    headers_render_child: "Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]] | None" = None,
    request_extensions: dict[str, str] | None = None,
    request_extensions_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    prompt_cache: dict | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_retries: int = DEFAULT_MAX_RETRIES,
):
    """构建独立 LLM 客户端（2026-08-19——子代理 model 覆盖用）。

    与 rebuild_llm 的 adapter 构造同源（协议/端点/凭证/思考参数）——
    但不触碰 components（独立实例——子代理场景——父会话零影响）。
    模型覆盖语义对齐 /model：同供应商换模型（继承传入的协议/端点/凭证）。

    Args:
        protocol/base_url/api_key/model: 供应商连接参数（子代理场景传父 adapter 值）
        thinking/max_output_tokens/sampling: 行为参数（子代理场景传父 adapter 值——
            保持行为一致——None 用默认）
        append_suffix/headers/timeout/max_retries: 连接细节——子代理场景
            继承父 adapter/LLMClient（2026-09-10 单源修复——此前遗漏）

    Returns:
        LLMClient（流式/非流式接口——子代理 AgentLoop 用）
    """
    from deeparche.llm.client import LLMClient
    adapter = build_adapter(
        protocol=protocol,
        base_url=base_url,
        api_key=api_key,
        model=model,
        thinking=thinking or ThinkingConfig(),
        max_output_tokens=max_output_tokens,
        sampling=sampling,
        append_suffix=append_suffix,
        headers=headers,
        headers_render=headers_render,
        headers_render_child=headers_render_child,
        request_extensions=request_extensions,
        request_extensions_render=request_extensions_render,
        prompt_cache=prompt_cache,
        timeout=timeout,
        max_retries=max_retries,
    )
    # 2026-09-13 权威单源修复：read_timeout 与 adapter.timeout 同值传入——
    # 此前 LLMClient 默认 120 会覆盖自定义 timeout（静默回置）
    return LLMClient(
        adapter,
        read_timeout=int(timeout) if timeout is not None else int(DEFAULT_TIMEOUT_S),
        max_retries=max_retries,
    )


def build_fallback_llm(
    *,
    primary_spec: ProviderSpec,
    primary_model: str,
    fallback_specs: list[ProviderSpec],
    thinking: ThinkingConfig,
    max_output_tokens: int | None,
    sampling: Any = None,
    exclude_ids: tuple[str, ...] = (),
    headers_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    headers_render_child: "Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]] | None" = None,
) -> Any:
    """构建主 + 备连接链（FallbackLLM——S1 2026-09-19 单源）。

    供**两处**共用（单一构造路径）：产品装配（`assemble_session`）与运行期
    切换（`rebuild_llm` 链分支）。

    参数语义：
    - 连接参数按各自 spec（`build_llm_client` 契约——timeout/max_retries/
      headers/append_suffix）；代际参数（thinking/max_output_tokens/sampling）
      全链同参；
    - 备连接模型 = 该 spec 的 default_model（未声明 → 主模型）；
    - `exclude_ids`：从备列表剔除的 id——切换后主供应商去重（避免 [p, p] 死链）。

    链上元数据（运行期提示与重建基准——实例属性）：
    - `primary_id`：主供应商 id；
    - `fallback_specs`：当前备 spec 列表（rebuild_llm 重建用）。

    Returns:
        FallbackLLM（建立期失败按 F1 语义切换；失败交付末位 error 事件）。
    """
    from deeparche.llm.fallback import FallbackLLM

    def _client(spec: ProviderSpec, model: str):
        return build_llm_client(
            protocol=spec.protocol,
            base_url=spec.base_url,
            api_key=resolve_api_key(spec),
            model=model,
            thinking=thinking,
            max_output_tokens=max_output_tokens,
            sampling=sampling,
            append_suffix=spec.append_suffix,
            # H1：渲染器存在 → 原始模板（请求前统一 render）；否则 ${ENV} 单源
            headers=resolve_headers(spec, render=headers_render) or None,
            headers_render=headers_render,
            headers_render_child=headers_render_child,
            request_extensions=(
                resolve_request_extensions(spec, render=headers_render) or None
            ),
            request_extensions_render=headers_render,
            prompt_cache=getattr(spec, "prompt_cache", None),
            timeout=spec.timeout,
            max_retries=spec.max_retries,
        )

    exclude = set(exclude_ids)
    kept = [s for s in fallback_specs if s.id not in exclude]
    chain = [_client(primary_spec, primary_model)]
    chain.extend(_client(s, getattr(s, "default_model", "") or primary_model)
                 for s in kept)
    llm = FallbackLLM(chain)
    llm.primary_id = primary_spec.id
    llm.fallback_specs = kept
    return llm


def rebuild_llm(
    components,
    spec: ProviderSpec,
    model: str,
    *,
    thinking: ThinkingConfig,
    max_output_tokens: int | None,
    presets: dict[str, ModelPricing] | None = None,
    sampling: Any = None,
    headers_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    headers_render_child: "Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]] | None" = None,
) -> None:
    """运行时切换供应商+模型（零会话重建，对齐 Kilo session 级 model 切换）。

    只替换三个引用：
    1. components.llm.adapter —— 新供应商/模型的 ProtocolAdapter
       （LLMClient.adapter 是公开可变属性；loop 每次请求经 llm 读 adapter）
    2. components.adapter —— 同步引用（修复 H3：切换后 /thinking 等写
       components.adapter 的死对象问题——必须指向同一实例）
    3. components.cost_tracker.pricing —— 成本预设随供应商切换
       （[cost.presets.*] 自定义预设优先；未知预设回退默认价格——成本配置错误不阻断运行）

    另同步连接细节（R1 尾巴 2026-09-16）：LLMClient.read_timeout/max_retries
    为权威存储（2026-09-13 单源不变量——与 adapter.timeout/max_retries 同值；
    子代理 model 覆盖经 llm.read_timeout 继承）——切换采用目标供应商的
    [providers.<id>].timeout/max_retries；默认（未配）= llm.constants。

    **fallback 链（S1 2026-09-19——整链重建）**：components.llm 为 FallbackLLM
    时，就地重建链成员（主 = 目标 spec/model；备 = 链记录的 fallback_specs
    去掉与主重复者，各自按 default_model）——持有者引用不变（loop/session/
    子代理同源对象）；避免 /provider 切到备供应商时 [p, p] 死链；`_active`
    复位。未配置链时走下方单客户端路径（行为不变）。

    loop/context/tools/会话消息不变——下一轮请求即走新供应商，
    对话上下文完整保留（切换不丢会话）。
    """
    from deeparche.llm.fallback import FallbackLLM
    # H1 2026-09-25（统一模板占位符）：请求头渲染器**随会话继承**——
    # /provider /model /sessions resume 切换后头渲染不丢失（产品注入；显式传参优先）
    _prev_adapter = getattr(components, "adapter", None)
    if headers_render is None:
        headers_render = getattr(_prev_adapter, "headers_render", None)
    if headers_render_child is None:
        headers_render_child = getattr(_prev_adapter, "headers_render_child", None)
    if isinstance(components.llm, FallbackLLM):
        # 整链重建（S1）：就地换成员——所有既有引用（loop.llm/压缩器/子代理
        # 父循环）继续指向同一 FallbackLLM 实例
        _rebuilt = build_fallback_llm(
            primary_spec=spec, primary_model=model,
            fallback_specs=list(getattr(components.llm, "fallback_specs", ())),
            thinking=thinking, max_output_tokens=max_output_tokens,
            sampling=sampling, exclude_ids=(spec.id,),
            headers_render=headers_render,
            headers_render_child=headers_render_child)
        components.llm.providers = _rebuilt.providers
        components.llm.primary_id = _rebuilt.primary_id
        components.llm.fallback_specs = _rebuilt.fallback_specs
        components.llm._active = None  # 复位最近成功指针（全链新人）
        components.llm.adapter = _rebuilt.providers[0].adapter  # 展示面
        components.adapter = _rebuilt.providers[0].adapter
        components.llm.read_timeout = int(spec.timeout)
        components.llm.max_retries = spec.max_retries
        components.cost_tracker.pricing = pricing_for(spec, model, presets)
        return
    new_adapter = build_adapter(
        protocol=spec.protocol,
        base_url=spec.base_url,
        api_key=resolve_api_key(spec),
        model=model,
        thinking=thinking,
        max_output_tokens=max_output_tokens,
        sampling=sampling,  # 2026-08-16 A3——切换供应商/模型保持采样面
        append_suffix=spec.append_suffix,
        headers=resolve_headers(spec, render=headers_render),
        headers_render=headers_render,
        headers_render_child=headers_render_child,
        request_extensions=resolve_request_extensions(
            spec, render=headers_render) or None,
        request_extensions_render=headers_render,
        prompt_cache=getattr(spec, "prompt_cache", None),
        # 连接细节随供应商（R1 尾巴 2026-09-16）：timeout/max_retries 新增
        # [providers.<id>] 配置键后，切换必须采用目标供应商的连接配置——
        # 否则该键"可配却配不了"（在切换路径静默失效）；默认（未配）=
        # llm.constants，与旧"保持会话值"行为在未配置时逐字节等价
        timeout=spec.timeout,
        max_retries=spec.max_retries,
    )
    components.llm.adapter = new_adapter
    components.adapter = new_adapter  # H3：同步编排层引用（/thinking 等写入点）
    # 连接细节同步（2026-09-13 权威单源不变量：llm.read_timeout 与
    # adapter.timeout 同值——子代理 model 覆盖经 llm.read_timeout 继承）
    components.llm.read_timeout = int(spec.timeout)
    components.llm.max_retries = spec.max_retries
    components.cost_tracker.pricing = pricing_for(spec, model, presets)
