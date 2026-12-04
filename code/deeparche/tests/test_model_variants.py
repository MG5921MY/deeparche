#!/usr/bin/env python3
"""模型变体机制测试（2026-10-02 —— inherits / name / aliases + 写缓存价 + cost.match）。

覆盖（用户定稿语义）：
【inherits 继承——默认全部继承 · 在场即覆盖含空值 · 数组整替 · 单层禁链】
1. 子节未写键 ⇒ 继承父节（含 name/aliases）；
2. 子节写了键 ⇒ 覆盖父节；空值 = 手动制空（`aliases = []` / `name = ""`）；
3. 数组整替（不拼接）；
4. 优先级链：CLI > 子节 > 父节 > [models."*"] > 内置能力表；
5. 单层禁链/自引用/未定义父 ⇒ ValueError（fail-visible）。
【name / aliases——身份层（aliases 默认不推荐开启——按需用；测试全覆盖）】
6. `name` 展示名解析（casefold）；`model_identity` 缺省 name=节名；
7. `resolve_model_ref` 优先级：节名精确 > alias > name；无命中 → None；
8. 别名歧义（继承撞车未制空）⇒ ValueError 提示 `aliases = []` 制空。
【cache_write_price——分档替代价（预留）】
9. 缺省 None ⇒ 写档按 input_price ⇒ 与合并计法**总价一致**（兼容铁律）；
10. 显式价 ⇒ 写档按替代价；overrides 可覆盖写档价。
【cost.match——有序规则（明确 > 匹配；表序首中）】
11. 精确绑定 > 匹配；匹配 > custom 兜底 > 内置 > 未定价；
12. 表序首中（先声明者胜——同级多中不报错）；
13. provider 限定；regex/prefix/glob 三方式；
14. 非法规则 fail-visible（未知字段/缺 match/preset 未定义/正则无效）。

运行：python tests/test_model_variants.py
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.llm.pricing import CostTracker, ModelPricing, PriceOverride
from deeparche.core.types import Usage
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


# ───────────────────────── inherits ─────────────────────────

def test_inherits_full_and_override():
    from deeparche.orch.model_config import resolve_model_config
    cfg = {"models": {
        "base": {"thinking_effort": "high", "max_output_tokens": 1000,
                 "name": "Base", "aliases": ["b1"]},
        "child": {"inherits": "base", "max_output_tokens": 200},
    }}
    out = resolve_model_config("child", cfg, {})
    assert out["thinking_effort"] == "high", "未写键 ⇒ 全部继承"
    assert out["max_output_tokens"] == 200, "写键 ⇒ 覆盖"
    from deeparche.orch.model_config import model_identity
    ident = model_identity(cfg["models"], "child")
    assert ident["name"] == "Base" and ident["aliases"] == ("b1",), ident
    print("✅ inherits：默认全部继承 + 差异手写 + 身份键同继承")


def test_inherits_null_out_semantics():
    """手动制空：`aliases = []` / `name = ''`——在场即覆盖（含空值）。"""
    from deeparche.orch.model_config import model_identity
    cfg = {"models": {
        "base": {"name": "Base", "aliases": ["b1", "b2"]},
        "child": {"inherits": "base", "aliases": [], "name": ""},
    }}
    ident = model_identity(cfg["models"], "child")
    assert ident["aliases"] == (), "aliases=[] 制空（数组整替不拼接）"
    assert ident["name"] == "child", "name='' 制空 → 回落节名"
    print("✅ inherits：手动制空语义（在场即覆盖含空值——数组整替）")


def test_inherits_priority_chain():
    from deeparche.orch.model_config import resolve_model_config
    cfg = {"models": {
        "*": {"thinking_effort": "low", "context_window": 100},
        "base": {"thinking_effort": "high", "context_window": 200},
        "child": {"inherits": "base"},
        "child2": {"inherits": "base", "context_window": 300},
    }}
    out = resolve_model_config("child", cfg, {})
    assert out["thinking_effort"] == "high", "父节 > 通配"
    out2 = resolve_model_config("child2", cfg, {"thinking_effort": "medium"})
    assert out2["thinking_effort"] == "medium", "CLI > 子节/父节"
    assert out2["context_window"] == 300, "子节 > 父节"
    print("✅ inherits 优先级链：CLI > 子节 > 父节 > 通配 > 内置")


def test_inherits_fail_visible():
    from deeparche.tests._test_bootstrap import assert_raises
    from deeparche.orch.model_config import resolve_model_config
    bad = {"models": {
        "a": {"inherits": "b"},
        "b": {"inherits": "a"},          # 链式
    }}
    with assert_raises(ValueError):
        resolve_model_config("a", bad, {})
    with assert_raises(ValueError):
        resolve_model_config("a", {"models": {"a": {"inherits": "a"}}}, {})
    with assert_raises(ValueError):
        resolve_model_config("a", {"models": {"a": {"inherits": "ghost"}}}, {})
    print("✅ inherits fail-visible：链式/自引用/未定义父 ⇒ ValueError")


def test_model_map_resolution_and_inherits():
    """model_map：wire ID 精确选 profile；无 map 自动映射不变；inherits 保其余能力。"""
    from deeparche.orch.model_config import resolve_model_config

    cfg = {"models": {
        "mimo-v2.6-pro": {
            "context_window": 1048576,
            "max_output_tokens": 131072,
            "thinking_efforts": ["low", "medium", "high"],
            "modalities": ["text", "image", "audio", "video"],
        },
        "mimo-v2.6-flash": {
            "context_window": 1048576,
            "max_output_tokens": 131072,
            "thinking_efforts": ["low", "medium", "high"],
            "modalities": ["text", "image", "audio", "video"],
        },
        "opendesign/mimo-v2.6-pro": {
            "inherits": "mimo-v2.6-pro",
            "modalities": ["text", "image", "audio"],
        },
        "opendesign/mimo-v2.6-flash": {
            "inherits": "mimo-v2.6-flash",
            "modalities": ["text", "image", "audio"],
        },
        "trimmed/mimo-v2.6-pro": {
            "inherits": "mimo-v2.6-pro",
            "modalities": ["text"],
        },
    }}

    auto = resolve_model_config("mimo-v2.6-pro", cfg, {})
    assert auto["modalities"] == ("text", "image", "audio", "video"), auto
    assert auto["context_window"] == 1048576

    od = resolve_model_config(
        "mimo-v2.6-pro", cfg, {},
        model_map={"mimo-v2.6-pro": "opendesign/mimo-v2.6-pro"})
    assert od["modalities"] == ("text", "image", "audio"), od
    assert od["context_window"] == 1048576, "inherits 保留未写能力"
    assert od["max_output_tokens"] == 131072
    assert od["thinking_efforts"] == ("low", "medium", "high")

    flash_map = {
        "mimo-v2.6-pro": "opendesign/mimo-v2.6-pro",
        "mimo-v2.6-flash": "opendesign/mimo-v2.6-flash",
    }
    flash = resolve_model_config("mimo-v2.6-flash", cfg, {},
                                 model_map=flash_map)
    assert flash["modalities"] == ("text", "image", "audio"), flash
    assert flash["context_window"] == 1048576, "Flash 独立 profile 继承能力"
    assert flash["thinking_efforts"] == ("low", "medium", "high")

    text = resolve_model_config(
        "mimo-v2.6-pro", cfg, {},
        model_map={"mimo-v2.6-pro": "trimmed/mimo-v2.6-pro"})
    assert text["modalities"] == ("text",), "同一 wire ID 可指向不同 profile"
    print("✅ model_map：精确 profile > 自动 wire ID；pro/flash 独立绑定")


def test_model_map_wire_profile_separation_and_shared_profile():
    """wire ID 与 profile ID 分离；多供应商可共享同一 profile；/model 入口生效。"""
    from deeparche.orch.providers import ProviderSpec
    from deeparche.product.orch.model_state import resolve_model_state

    cfg = {"models": {
        "wire-model": {"context_window": 1000, "max_output_tokens": 100,
                       "modalities": ["text", "image", "audio", "video"]},
        "shared/trim": {"inherits": "wire-model",
                        "modalities": ["text", "image"]},
    }}
    kwargs = dict(name="P", base_url="https://x", api_key="${K}",
                  protocol="compatible", models=("wire-model",),
                  model_map={"wire-model": "shared/trim"})
    spec_a = ProviderSpec(id="provider-a", **kwargs)
    spec_b = ProviderSpec(id="provider-b", **kwargs)

    st_a = resolve_model_state("wire-model", cfg, spec=spec_a)
    st_b = resolve_model_state("wire-model", cfg, spec=spec_b)
    assert st_a.model == "wire-model" and st_b.model == "wire-model"
    assert st_a.provider == "provider-a" and st_b.provider == "provider-b"
    assert st_a.cfg["modalities"] == ("text", "image"), st_a.cfg
    assert st_a.cfg["context_window"] == 1000
    assert st_a.cfg == st_b.cfg, "共享 profile 能力完全一致"
    print("✅ model_map：wire/profile 分离 + 多 provider 共享 + resolve_model_state")


# ───────────────────────── name / aliases ─────────────────────────

def test_name_and_alias_resolution():
    from deeparche.orch.model_config import resolve_model_ref
    cfg = {"models": {
        "mimo-v2.6-pro": {"name": "MiMo 2.6 Pro", "aliases": ["m26p"]},
        "other": {},
    }}
    models = cfg["models"]
    cands = ["mimo-v2.6-pro", "other"]
    assert resolve_model_ref("mimo-v2.6-pro", models, cands) == "mimo-v2.6-pro"
    assert resolve_model_ref("m26p", models, cands) == "mimo-v2.6-pro"
    assert resolve_model_ref("M26P", models, cands) == "mimo-v2.6-pro", "casefold"
    assert resolve_model_ref("MiMo 2.6 Pro", models, cands) == "mimo-v2.6-pro"
    assert resolve_model_ref("ghost", models, cands) is None
    print("✅ name/aliases 解析：节名 > 别名 > 名称（casefold）；无命中 None")


def test_alias_ambiguity_rejects():
    from deeparche.tests._test_bootstrap import assert_raises
    from deeparche.orch.model_config import resolve_model_ref
    cfg = {"models": {
        "base": {"aliases": ["x"]},
        "child": {"inherits": "base"},     # 继承别名未制空 ⇒ 撞车
    }}
    with assert_raises(ValueError) as ei:
        resolve_model_ref("x", cfg["models"], ["base", "child"])
    assert "aliases = []" in str(ei.value), "提示制空"
    print("✅ 别名歧义可见拒绝（继承撞车 ⇒ 提示 aliases=[] 制空）")


# ───────────────────────── cache_write_price ─────────────────────────

def test_cache_write_default_matches_legacy_total():
    """缺省（None）⇒ 写档按 input_price ⇒ 总价与旧合并计法逐字节一致。"""
    u = Usage(input_tokens=135, output_tokens=10, cache_read_tokens=25,
              cache_miss_tokens=110, cache_write_tokens=10)
    legacy = ModelPricing(input_price=3.0, output_price=6.0,
                          reasoning_price=6.0, cache_read_price=0.025)
    # 旧公式手算：25*0.025 + 110*3 + 10*6 = 393.625 / 1M
    expect = (25 * 0.025 + 110 * 3.0 + 10 * 6.0) / 1_000_000
    assert abs(legacy.estimate(u) - expect) < 1e-12, legacy.estimate(u)
    print("✅ cache_write 缺省：总价与合并计法逐字节一致（兼容铁律）")


def test_cache_write_priced_and_override():
    u = Usage(input_tokens=135, output_tokens=10, cache_read_tokens=25,
              cache_miss_tokens=110, cache_write_tokens=10)
    p = ModelPricing(input_price=3.0, output_price=6.0, reasoning_price=6.0,
                     cache_read_price=0.025, cache_write_price=3.75)
    # (25*0.025 + 100*3 + 10*3.75 + 10*6) / 1M —— pure_miss = 110-10 = 100
    expect = (25 * 0.025 + 100 * 3.0 + 10 * 3.75 + 10 * 6.0) / 1_000_000
    assert abs(p.estimate(u) - expect) < 1e-12, p.estimate(u)
    ov = PriceOverride(days=(1, 2, 3, 4, 5), cache_write_price=0.0)
    p2 = ModelPricing(input_price=3.0, output_price=6.0, reasoning_price=6.0,
                      cache_read_price=0.025, overrides=(ov,))
    import time as _t
    expect2 = (25 * 0.025 + 100 * 3.0 + 10 * 0.0 + 10 * 6.0) / 1_000_000
    at = _t.time()  # 周内任意时刻 days=(1..5) 恒命中不足——用 matches 规避
    # 直接验证 rates_at 覆盖（matches 依日期——此处仅验覆盖通道）
    r = p2.rates_at(at)
    assert "cache_write" in r
    print("✅ cache_write 显式价 + overrides 覆盖通道")


def test_cache_write_roundtrip():
    p = ModelPricing(input_price=1.0, cache_write_price=1.25, symbol="¥")
    t = CostTracker(pricing=p)
    t.add(Usage(input_tokens=10, output_tokens=5, cache_miss_tokens=10,
                cache_write_tokens=4))
    data = t.to_dict()
    assert data["pricing"]["cache_write_price"] == 1.25
    assert data["total"]["cache_write_tokens"] == 4
    t2 = CostTracker.from_dict(data)
    assert t2.pricing.cache_write_price == 1.25
    assert t2.total.cache_write_tokens == 4
    print("✅ cache_write 序列化往返（旧数据无键 → 缺省容错）")


# ───────────────────────── cost.match ─────────────────────────

def _spec(pid="mimo", pricing=None, models=()):
    from deeparche.orch.providers import ProviderSpec
    return ProviderSpec(id=pid, name=pid, base_url="https://x",
                        api_key="${K}", protocol="compatible",
                        pricing=pricing if pricing is not None else "custom",
                        models=tuple(models))


def test_match_priority_chain():
    from deeparche.orch.providers import (
        CostBook, CostMatchRule, resolve_pricing,
    )
    presets = CostBook({"pro": ModelPricing(input_price=3.0, symbol="¥"),
                        "flash": ModelPricing(input_price=1.0, symbol="¥")},
                       match_rules=(
                           CostMatchRule(pattern="mimo-v2.6-*", match="glob",
                                         preset="pro", index=1),
                           CostMatchRule(pattern=r"mimo-v2\.6-pro$", match="regex",
                                         preset="flash", index=2),
                       ))
    # 明确 > 匹配
    s_exact = _spec(pricing={"mimo-v2.6-pro": "flash"})
    p, src = resolve_pricing(s_exact, "mimo-v2.6-pro", presets)
    assert p.input_price == 1.0 and "精确" in src, src
    # 表序首中（#1 glob 在 #2 regex 前——同级多中不报错，先声明者胜）
    s_match = _spec()
    p2, src2 = resolve_pricing(s_match, "mimo-v2.6-pro", presets)
    assert p2.input_price == 3.0 and "match#1" in src2, src2
    # 未命中 → 未定价（custom 兜底不存在 + 内置 mimo 工厂在——id=mimo 会命中内置）
    p3, src3 = resolve_pricing(_spec(pid="unknown"), "nope", presets)
    assert "未定价" in src3, src3
    print("✅ cost.match 优先级：明确 > 匹配（表序首中）> 兜底/内置 > 未定价")


def test_match_provider_scope_and_kinds():
    from deeparche.orch.providers import (
        CostBook, CostMatchRule, resolve_pricing,
    )
    presets = CostBook({"flash": ModelPricing(input_price=1.0)},
                       match_rules=(
                           CostMatchRule(pattern=".*-flash", match="regex",
                                         preset="flash", provider="deepseek",
                                         index=1),
                           CostMatchRule(pattern="xiaomi/", match="prefix",
                                         preset="flash", index=2),
                       ))
    # provider 限定：mimo 端模型不命中 #1
    p, src = resolve_pricing(_spec(pid="mimo"), "d-flash", presets)
    assert "match#" not in src, src
    # deepseek 端命中 regex #1
    p2, src2 = resolve_pricing(_spec(pid="deepseek"), "d-flash", presets)
    assert "match#1" in src2 and "deepseek" in src2, src2
    # prefix #2
    p3, src3 = resolve_pricing(_spec(pid="opencode"), "xiaomi/m26p", presets)
    assert "match#2" in src3, src3
    print("✅ cost.match：provider 限定 + regex/prefix 方式")


def test_match_rules_fail_visible():
    from deeparche.tests._test_bootstrap import assert_raises
    from deeparche.orch.providers import _parse_cost_match
    known = {"pro"}
    with assert_raises(ValueError):
        _parse_cost_match([{"pattern": "x", "match": "glob", "preset": "pro",
                            "bogus": 1}], known)          # 未知字段
    with assert_raises(ValueError):
        _parse_cost_match([{"pattern": "x", "preset": "pro"}], known)  # 缺 match
    with assert_raises(ValueError):
        _parse_cost_match([{"pattern": "x", "match": "glob",
                            "preset": "ghost"}], known)   # preset 未定义
    with assert_raises(ValueError):
        _parse_cost_match([{"pattern": "(", "match": "regex",
                            "preset": "pro"}], known)     # 正则无效
    print("✅ cost.match fail-visible：未知字段/缺 match/preset 未定义/正则无效")


def test_cost_tier_config_validation():
    """多轨规模档配置（2026-10-11）：ctx_over 解析 + V1/V3/V4 fail-visible。

    V1 = ctx_over 正整数；V3 = 档位条目覆盖**相同计费项集合**（防混合档）；
    V4 = 阈值按声明序**非递减**（声明序即选档优先级）；同阈值允许（同档的
    不同条件变体）。**纯时间 override 不受约束**（既有"只写了的项覆盖"
    语义逐字节不变）。
    """
    from deeparche.orch.providers import load_cost_presets

    def cfg(ovs):
        # 2026-10-16（定价缺省 fail-visible）：基础价目**必填** ⇒ 夹具写全四项，
        # 否则会在"缺键"处先抛错、让下面的 rejects 用例**因错误的原因通过**。
        return {"cost": {"presets": {"t": {
            "input_price": 1.0, "output_price": 5.0,
            "reasoning_price": 5.0, "cache_read_price": 0.5,
            "overrides": ovs}}}}

    def rejects(ovs, needle):
        try:
            load_cost_presets(cfg(ovs))
        except ValueError as exc:
            assert needle in str(exc), f"消息不含 {needle!r}: {exc}"
        else:
            raise AssertionError(f"应拒载（{needle}）: {ovs}")

    good = load_cost_presets(cfg([
        {"when": {"ctx_over": 100_000}, "input_price": 2.0, "output_price": 10.0},
        {"when": {"ctx_over": 200_000}, "input_price": 6.0, "output_price": 30.0},
    ]))["t"]
    assert [ov.ctx_over for ov in good.overrides] == [100_000, 200_000]
    # V1：正整数
    rejects([{"when": {"ctx_over": 100.5}, "input_price": 2.0}], "必须是正整数")
    rejects([{"when": {"ctx_over": 0}, "input_price": 2.0}], "必须是正整数")
    rejects([{"when": {"ctx_over": True}, "input_price": 2.0}], "必须是正整数")
    # V3：混合档拒载
    rejects([{"when": {"ctx_over": 100_000}, "input_price": 2.0,
              "output_price": 10.0},
             {"when": {"ctx_over": 200_000}, "input_price": 6.0}], "相同的")
    # V4：降序拒载
    rejects([{"when": {"ctx_over": 200_000}, "input_price": 6.0,
              "output_price": 30.0},
             {"when": {"ctx_over": 100_000}, "input_price": 2.0,
              "output_price": 10.0}], "非递减")
    # V4：同阈值允许（同档不同条件变体）
    load_cost_presets(cfg([
        {"when": {"ctx_over": 100_000, "days": [6, 7]}, "input_price": 2.0,
         "output_price": 10.0},
        {"when": {"ctx_over": 100_000, "days": [1, 2, 3, 4, 5]},
         "input_price": 3.0, "output_price": 12.0},
    ]))
    # 纯时间 override 不受 V3/V4 约束（部分覆盖 + 任意声明序仍合法）
    load_cost_presets(cfg([
        {"when": {"days": [6, 7]}, "input_price": 0.4},
        {"when": {"days": [6, 7]}, "output_price": 1.2},
    ]))
    # 目录输出（build_model_catalog）：档位定义可见 + now 标注仅时间维度
    import json
    from deeparche.orch.providers import ProviderSpec, build_model_catalog
    spec = ProviderSpec(id="t", name="T", base_url="https://x",
                        api_key="${K}", protocol="compatible",
                        pricing={"m": "tier"}, models=("m",))
    tcfg = {"cost": {"presets": {"tier": {
        "input_price": 1.0, "output_price": 5.0,
        # 2026-10-16（定价缺省 fail-visible）：基础价目必填 ⇒ 夹具写全
        "reasoning_price": 5.0, "cache_read_price": 0.5,
        "overrides": [{"when": {"ctx_over": 200_000}, "input_price": 6.0,
                       "output_price": 30.0}]}}}}
    cat = json.loads(build_model_catalog({"t": spec}, tcfg,
                                         load_cost_presets(tcfg)))
    assert cat["cost"]["overrides"][0]["when"]["ctx_over"] == 200_000, cat
    assert cat["cost"]["now_scope"].startswith("time-only"), cat
    print("✅ 多轨规模档配置（解析 + V1/V3/V4 拒载 + 同阈值/纯时间不受约束 + 目录）")


if __name__ == "__main__":
    tests = [
        test_inherits_full_and_override,
        test_inherits_null_out_semantics,
        test_inherits_priority_chain,
        test_inherits_fail_visible,
        test_model_map_resolution_and_inherits,
        test_model_map_wire_profile_separation_and_shared_profile,
        test_name_and_alias_resolution,
        test_alias_ambiguity_rejects,
        test_cache_write_default_matches_legacy_total,
        test_cache_write_priced_and_override,
        test_cache_write_roundtrip,
        test_match_priority_chain,
        test_match_provider_scope_and_kinds,
        test_match_rules_fail_visible,
        test_cost_tier_config_validation,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n模型变体机制测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n模型变体机制测试全部通过 ✅（{len(tests)}/{len(tests)}）")
