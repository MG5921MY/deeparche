"""多供应商测试——注册表解析/凭证/模型选择/运行时切换（零会话重建）。"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


def test_load_providers_empty():
    """未配置任何供应商 → 空注册表（main 层引导配置）。"""
    from deeparche.orch.providers import load_providers

    assert load_providers(None) == {}
    assert load_providers({"providers": {}}) == {}


def test_load_providers_parse():
    """toml [providers.*] 解析：字段映射 + 默认值 + 模型列表。"""
    from deeparche.orch.providers import load_providers

    toml = {
        "providers": {
            "deepseek": {
                "name": "DeepSeek", "base_url": "https://api.deepseek.com",
                "api_key": "${DEEPSEEK_API_KEY}", "protocol": "compatible",
                "pricing": "deepseek",
                "models": ["deepseek-v4-pro", "deepseek-flash"],
            },
            "openai": {
                "base_url": "https://api.openai.com/v1/",
                "api_key": "${OPENAI_API_KEY}", "protocol": "responses",
            },
        }
    }
    reg = load_providers(toml)
    ds = reg["deepseek"]
    assert ds.base_url == "https://api.deepseek.com"  # 尾斜杠去除
    assert ds.name == "DeepSeek"
    assert ds.default_model == "deepseek-v4-pro"      # models 首项为默认
    assert ds.protocol == "compatible"
    oa = reg["openai"]
    assert oa.name == "openai"                        # name 缺省 = id
    assert oa.pricing == "custom"                     # pricing 缺省 = custom
    assert oa.models == () and oa.default_model == ""


def test_load_providers_validation():
    """配置校验：缺必填/非法协议/非配置节 → 明确报错（pricing 运行时宽容解析）。"""
    from deeparche.orch.providers import load_providers

    for bad in (
        {"providers": {"x": {"api_key": "${K}"}}},                     # 缺 base_url
        {"providers": {"x": {"base_url": "u", "api_key": "${K}",
                             "protocol": "bad"}}},                      # 非法协议
        {"providers": {"x": "not-a-section"}},                          # 非配置节
    ):
        try:
            load_providers(bad)
            assert False, f"应拒绝: {bad}"
        except ValueError:
            pass
    # 未知 pricing 不拒绝（可能引用 [cost.presets.*] 自定义预设，运行时解析）
    reg = load_providers({"providers": {"x": {"base_url": "u", "api_key": "${K}",
                                              "pricing": "my-model"}}})
    assert reg["x"].pricing == "my-model"


def test_provider_connection_keys():
    """R1 尾巴 2026-09-16：[providers.<id>].timeout/max_retries 单源。

    解析（含校验）→ spec 字段；缺省 = llm.constants；切换供应商时
    rebuild_llm 采用目标 spec 的连接配置（含 llm.read_timeout 权威存储同步）。
    """
    import tempfile
    from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S
    from deeparche.orch.bootstrap import build_agent
    from deeparche.orch.providers import ProviderSpec, load_providers, rebuild_llm
    from deeparche.llm.adapter import ThinkingConfig

    # ① 解析：显式键 + 缺省
    reg = load_providers({"providers": {
        "p1": {"base_url": "https://a/v1", "api_key": "${P1_KEY}",
               "timeout": 30, "max_retries": 2},
        "p2": {"base_url": "https://b/v1", "api_key": "${P2_KEY}"}}})
    assert reg["p1"].timeout == 30.0 and reg["p1"].max_retries == 2
    assert reg["p2"].timeout == DEFAULT_TIMEOUT_S
    assert reg["p2"].max_retries == DEFAULT_MAX_RETRIES

    # ② 校验：非法值明确报错（不静默回默认）
    for bad in ({"timeout": 0}, {"timeout": -1}, {"timeout": "30"},
                {"timeout": True}, {"max_retries": -1}, {"max_retries": 1.5},
                {"max_retries": True}):
        cfg = {"base_url": "u", "api_key": "${K}", **bad}
        try:
            load_providers({"providers": {"x": cfg}})
            assert False, f"应拒绝: {bad}"
        except ValueError:
            pass

    # ③ 切换：rebuild_llm 采用目标供应商连接配置（R1 尾巴语义——可配即生效）
    components = build_agent(api_key="sk-test", base_url="https://a/v1",
                             model="m", work_dir=tempfile.mkdtemp(prefix="provk_"))
    spec = ProviderSpec(id="p2", name="P2", base_url="https://b/v1",
                        api_key="${P2_KEY}", protocol="compatible",
                        timeout=45.0, max_retries=4)
    os.environ["P2_KEY"] = "sk-p2"
    try:
        rebuild_llm(components, spec, "m",
                    thinking=ThinkingConfig(enabled=True, effort="high"),
                    max_output_tokens=None)
    finally:
        os.environ.pop("P2_KEY", None)
    assert components.llm.adapter.timeout == 45.0
    assert components.llm.adapter.max_retries == 4
    assert components.llm.read_timeout == 45, "llm.read_timeout 权威存储同步"
    assert components.llm.max_retries == 4

    # ④ 缺省 spec 切换 → constants（不配不改行为）
    spec2 = ProviderSpec(id="p2", name="P2", base_url="https://b/v1",
                         api_key="${P2_KEY}", protocol="compatible")
    os.environ["P2_KEY"] = "sk-p2"
    try:
        rebuild_llm(components, spec2, "m",
                    thinking=ThinkingConfig(enabled=True, effort="high"),
                    max_output_tokens=None)
    finally:
        os.environ.pop("P2_KEY", None)
    assert components.llm.adapter.timeout == DEFAULT_TIMEOUT_S
    assert components.llm.max_retries == DEFAULT_MAX_RETRIES
    print("✅ 供应商连接键（解析/校验/切换生效/缺省=constants——R1 尾巴）")


def test_default_model_field():
    """default_model 显式字段优先于 models 首项。"""
    from deeparche.orch.providers import load_providers

    reg = load_providers({"providers": {"x": {
        "base_url": "u", "api_key": "${K}",
        "models": ["m1", "m2"], "default_model": "m2"}}})
    assert reg["x"].default_model == "m2"
    reg2 = load_providers({"providers": {"y": {"base_url": "u", "api_key": "${K}",
                                               "models": ["m1"]}}})
    assert reg2["y"].default_model == "m1"  # 缺省 = models 首项


def test_model_level_pricing():
    """按模型定价：pricing 字典 {模型名: 预设名}；未知模型/预设回退默认。"""
    from deeparche.orch.providers import ProviderSpec, load_providers, pricing_for

    reg = load_providers({"providers": {"mimo": {
        "base_url": "u", "api_key": "${K}",
        "pricing": {"mimo-v2.5-pro": "mimo-pro", "mimo-v2.5": "mimo"},
        "models": ["mimo-v2.5-pro", "mimo-v2.5"]}}})
    spec = reg["mimo"]
    assert isinstance(spec.pricing, dict)

    presets = {"mimo-pro": __import__("deeparche.llm.pricing", fromlist=["ModelPricing"]).ModelPricing(
        input_price=3.0, cache_read_price=0.025, output_price=6.0, symbol="¥"),
        "mimo": __import__("deeparche.llm.pricing", fromlist=["ModelPricing"]).ModelPricing(
            input_price=1.0, cache_read_price=0.02, output_price=2.0, symbol="¥")}
    p = pricing_for(spec, "mimo-v2.5-pro", presets)
    assert p.input_price == 3.0 and p.cache_read_price == 0.025 and p.symbol == "¥"
    p2 = pricing_for(spec, "mimo-v2.5", presets)
    assert p2.input_price == 1.0 and p2.cache_read_price == 0.02
    # 未知模型 → 默认价格（不阻断）
    p3 = pricing_for(spec, "unknown-model", presets)
    assert p3 is not None

    # 字符串 pricing（全模型同价）兼容
    spec2 = ProviderSpec(id="x", name="X", base_url="u", api_key="${K}",
                         protocol="compatible", pricing="deepseek")
    assert pricing_for(spec2, "any", None).input_price == 0.27  # 内置预设


def test_load_cost_presets():
    """[cost.presets.*] 自定义成本预设注册表。"""
    from deeparche.orch.providers import load_cost_presets, pricing_from_name

    presets = load_cost_presets({"cost": {"presets": {"my-model": {
        "input_price": 0.5, "output_price": 1.5, "reasoning_price": 1.5,
        "cache_read_price": 0.1, "symbol": "¥"}}}})
    assert "my-model" in presets
    assert presets["my-model"].input_price == 0.5
    assert presets["my-model"].symbol == "¥"
    # 解析优先级：自定义 > 内置
    assert pricing_from_name("my-model", presets).input_price == 0.5
    assert pricing_from_name("deepseek", presets).input_price == 0.27
    assert pricing_from_name("nope", presets) is None  # 未知 → None（调用方回退默认）
    try:
        load_cost_presets({"cost": {"presets": {"bad": "not-a-section"}}})
        assert False, "应拒绝非配置节"
    except ValueError:
        pass


def test_load_cost_presets_overrides():
    """[cost.presets.*] v2 解析（2026-09-11）：offset/overrides/when + 错误可见。"""
    from deeparche.orch.providers import load_cost_presets

    presets = load_cost_presets({"cost": {"presets": {"dp": {
        "input_price": 4.5, "output_price": 13.5, "symbol": "¥",
        # 2026-10-16（定价缺省 fail-visible）：基础价目**必填** ⇒ 夹具写全
        # （此前缺键会被静默补内置 MiMo 价——正是本次要消除的行为）
        "reasoning_price": 13.5, "cache_read_price": 0.45,
        "offset": "+00:00",
        "overrides": [
            {"when": {"days": [1, 2, 3, 4, 5], "time": "01:00-04:00"},
             "input_price": 9.0, "cache_read_price": 0.30},
            {"when": {"from": "2026-09-01", "to": "2026-10-01"},
             "output_price": 12.0},
        ],
    }}}})
    p = presets["dp"]
    assert p.offset == "+00:00" and len(p.overrides) == 2
    ov = p.overrides[0]
    assert ov.time_start == "01:00" and ov.time_end == "04:00"
    assert ov.days == (1, 2, 3, 4, 5)
    assert ov.input_price == 9.0 and ov.cache_read_price == 0.30
    assert ov.output_price is None and ov.reasoning_price is None  # 部分覆盖继承
    # 错误必须可见（ValueError——调用方提示后回退默认价格）
    # 2026-10-16（定价缺省 fail-visible）：预设基础价目**必填** ⇒ 每个用例的
    # 夹具都要写全四项，否则会在"缺键"处先抛错，让这些用例**因错误的原因通过**
    # （看似绿、实际没验到目标校验）。
    _base = {"input_price": 1.0, "output_price": 5.0,
             "reasoning_price": 5.0, "cache_read_price": 0.5}

    def _case(**extra):
        return {"cost": {"presets": {"x": {**_base, **extra}}}}

    bad_cases = [
        ("overrides 非数组", _case(overrides="no")),
        ("when 缺失", _case(overrides=[{"input_price": 1}])),
        ("when 空表", _case(overrides=[{"when": {}, "input_price": 1}])),
        ("days 越界", _case(overrides=[{"when": {"days": [8]}, "input_price": 1}])),
        ("time 非法", _case(overrides=[{"when": {"time": "25:00-26:00"}, "input_price": 1}])),
        ("offset 非法", _case(offset="8:00")),
        ("when 未知键", _case(overrides=[{"when": {"foo": 1}, "input_price": 1}])),
        ("未覆盖任何价", _case(overrides=[{"when": {"time": "01:00-02:00"}}])),
        ("from 晚于 to", _case(overrides=[{"when": {"from": "2026-10-01", "to": "2026-09-01"}, "input_price": 1}])),
        ("预设未知字段", _case(inpout_price=1)),
    ]
    for label, cfg in bad_cases:
        try:
            load_cost_presets(cfg)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝配置（{label}）: {cfg}")
    print("✅ 成本预设 v2 解析（offset/overrides/部分覆盖 + 十类错误可见）")


def test_select_model():
    """模型选择（0.8.0 审计 B2）：精确匹配 only——部分名/错误名一律报错。"""
    from deeparche.orch.providers import ProviderSpec, select_model

    spec = ProviderSpec(id="d", name="D", base_url="u", api_key="${K}",
                        protocol="compatible", pricing="mimo",
                        models=("deepseek-v4-pro", "deepseek-flash"),
                        default_model="deepseek-v4-pro")
    assert select_model(spec, "deepseek-v4-pro") == "deepseek-v4-pro"   # 精确
    assert select_model(spec, None) == "deepseek-v4-pro"                # 默认
    for bad in ("v4-pro", "deepseek", "mimo-v2.5-pro"):                 # 部分名/错误名
        try:
            select_model(spec, bad)
            assert False, f"{bad!r} 应报错（不做模糊猜测）"
        except ValueError:
            pass

    # 未限定列表 → 任意模型直传（信任用户）
    free = ProviderSpec(id="f", name="F", base_url="u", api_key="${K}",
                        protocol="compatible", pricing="custom")
    assert select_model(free, "any-model") == "any-model"
    try:
        select_model(free, None)                                         # 无默认 → 报错
        assert False
    except ValueError:
        pass


def test_rebuild_llm_zero_session_loss():
    """运行时切换：adapter 替换 + 成本更新；loop/context/tools 引用不变。"""
    import tempfile
    from deeparche.orch.bootstrap import build_agent
    from deeparche.orch.providers import ProviderSpec, rebuild_llm
    from deeparche.llm.adapter import ThinkingConfig

    # 2026-08-19（污染修复）：临时目录——此前 work_dir="." 在代码目录建
    # .deeparche（全量测试在 code\deeparche 跑——污染）
    components = build_agent(api_key="sk-test", base_url="https://a/v1",
                             model="mimo-v2.5-pro",
                             work_dir=tempfile.mkdtemp(prefix="prov_"))
    old_loop, old_context, old_tools = components.loop, components.context, components.tools

    spec = ProviderSpec(id="deepseek", name="DeepSeek", base_url="https://api.deepseek.com",
                        api_key="${DEEPSEEK_API_KEY}", protocol="compatible",
                        pricing="deepseek", models=("deepseek-v4-pro",),
                        default_model="deepseek-v4-pro")
    os.environ["DEEPSEEK_API_KEY"] = "sk-ds"
    try:
        rebuild_llm(components, spec, "deepseek-v4-pro",
                    thinking=ThinkingConfig(enabled=True, effort="high"),
                    max_output_tokens=None)
    finally:
        os.environ.pop("DEEPSEEK_API_KEY", None)

    assert components.llm.adapter.model == "deepseek-v4-pro"             # 新模型
    assert components.llm.adapter.base_url == "https://api.deepseek.com/v1"  # 新端点（自动补全 /v1）
    assert components.llm.adapter.api_key == "sk-ds"                      # 新凭证
    assert components.llm.adapter.thinking.effort == "high"               # 思考档位保持
    assert components.cost_tracker.pricing.input_price == 0.27            # 成本随供应商
    # 零会话重建：核心组件引用不变
    assert components.loop is old_loop
    assert components.context is old_context
    assert components.tools is old_tools


def test_rebuild_llm_keeps_effort_from_previous():
    """切换时继承当前 thinking 配置（effort 会话级透传）。"""
    import tempfile
    from deeparche.orch.bootstrap import build_agent
    from deeparche.orch.providers import ProviderSpec, rebuild_llm

    # 2026-08-19（污染修复）：临时目录——此前 work_dir="." 污染代码目录
    components = build_agent(api_key="sk-test", base_url="https://a/v1",
                             model="mimo-v2.5-pro",
                             work_dir=tempfile.mkdtemp(prefix="prov_"),
                             thinking_effort="max")
    spec = ProviderSpec(id="x", name="X", base_url="https://x/v1", api_key="${X_API_KEY}",
                        protocol="compatible", pricing="custom")
    os.environ["X_API_KEY"] = "sk-x"
    try:
        rebuild_llm(components, spec, "m", thinking=components.adapter.thinking,
                    max_output_tokens=8192)
    finally:
        os.environ.pop("X_API_KEY", None)
    assert components.llm.adapter.thinking.effort == "max"
    assert components.llm.adapter.max_output_tokens == 8192


def test_fallback_midstream_error_no_switch():
    """FallbackLLM：流中途异常不切换、不重发（2026-08-14 P2 边角）。

    背景：此前 `yield from gen` 在 try 内——provider A 交付部分 delta 后
    抛异常被吞 → 切换到 B 从头重发（输出重复/拼接错乱 + 请求静默重执行）。
    修复：try 收窄到首项试探——首项已交付后异常向调用方传播。
    """
    from deeparche.llm.fallback import FallbackLLM
    from deeparche.core.types import StreamEvent

    calls_b = []

    class ProviderA:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="A1")
            raise RuntimeError("mid-stream boom")

    class ProviderB:
        def stream(self, messages, tools=None, capabilities=None):
            calls_b.append(1)
            yield StreamEvent(type="text", delta="B1")

    llm = FallbackLLM([ProviderA(), ProviderB()])
    got = []
    try:
        for e in llm.stream([{"role": "user", "content": "hi"}]):
            got.append(e)
        assert False, "流中途异常应上抛"
    except RuntimeError as exc:
        assert "mid-stream" in str(exc)
    assert [e.delta for e in got] == ["A1"], "只应交付 A 的已产出部分"
    assert calls_b == [], "provider B 不应被调用（不切换不重发）"
    print("✅ FallbackLLM 流中途异常不切换（异常上抛 + B 零调用）")


def test_fallback_first_item_failure_switches():
    """首项产出前失败（启动失败/空流）→ 切换；首项成功 → 锁定不切换。"""
    from deeparche.llm.fallback import FallbackLLM
    from deeparche.core.types import StreamEvent

    class BoomStart:
        def stream(self, messages, tools=None, capabilities=None):
            if False:
                yield None
            raise RuntimeError("startup fail")

    class EmptyStream:
        def stream(self, messages, tools=None, capabilities=None):
            if False:
                yield None

    class ProviderB:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            yield StreamEvent(type="text", delta="B1")
            yield StreamEvent(type="done", content="B")

    # ① 启动失败 → 切换
    b1 = ProviderB()
    llm = FallbackLLM([BoomStart(), b1])
    events = list(llm.stream([{"role": "user", "content": "hi"}]))
    assert b1.calls == 1 and events[0].delta == "B1"

    # ② 空流 → 切换
    b2 = ProviderB()
    llm = FallbackLLM([EmptyStream(), b2])
    events = list(llm.stream([{"role": "user", "content": "hi"}]))
    assert b2.calls == 1 and events[0].delta == "B1"

    # ③ 全部失败 → 抛最后一个异常
    try:
        list(FallbackLLM([BoomStart(), BoomStart()]).stream(
            [{"role": "user", "content": "hi"}]))
        assert False
    except RuntimeError as exc:
        assert "startup fail" in str(exc)
    print("✅ FallbackLLM 首项失败切换（启动失败/空流/全败上抛）")


def test_build_model_catalog():
    """模型目录构建（2026-08-19 P3'——model_info 数据源）：JSONL 每模型
    一行——成本（toml [cost] 值/未配置 null——诚实标记）/能力完整（resolve
    _model_config 全键——含 [models.*] 覆盖）/未限定列表 *任意* 占位；
    2026-09-11 v2：时段覆盖 offset/overrides + 查询时刻生效价 now（固定
    时钟确定性——高峰/空闲两态）。"""
    import json
    from datetime import datetime, timezone

    from deeparche.llm.pricing import ModelPricing  # noqa: F401  # 类型检查用
    from deeparche.orch.providers import ProviderSpec, build_model_catalog, load_cost_presets

    providers = {
        "mimo": ProviderSpec(
            id="mimo", name="MiMo", base_url="https://x",
            api_key="${K}", protocol="compatible",
            pricing={"mimo-v2.5": "mimo"},
            models=("mimo-v2.5", "mimo-v2.5-pro"),
            default_model="mimo-v2.5"),
        "ds": ProviderSpec(
            id="ds", name="DeepSeek", base_url="https://x",
            api_key="${K}", protocol="compatible",
            pricing={"deepseek-flash": "ds-flash"},
            models=("deepseek-flash",),
            default_model="deepseek-flash"),
        "openai": ProviderSpec(  # 未限定列表——*任意* 占位
            id="openai", name="OpenAI", base_url="https://x",
            api_key="${K}", protocol="responses"),
    }
    toml = {
        "models": {
            "mimo-v2.5": {"thinking_efforts": ["low", "medium", "high"]},
        },
        "cost": {"presets": {
            # 2026-10-16（定价缺省 fail-visible）：基础价目必填 ⇒ 夹具写全
            "mimo": {"input_price": 1.0, "output_price": 2.0,
                     "reasoning_price": 2.0, "cache_read_price": 0.2,
                     "symbol": "¥"},
            "ds-flash": {
                "input_price": 1.0, "cache_read_price": 0.02,
                "output_price": 4.0, "reasoning_price": 4.0, "symbol": "¥",
                "offset": "+00:00",
                "overrides": [
                    {"when": {"days": [1, 2, 3, 4, 5], "time": "01:00-04:00"},
                     "input_price": 2.0, "cache_read_price": 0.04,
                     "output_price": 8.0, "reasoning_price": 8.0},
                ],
            },
        }},
    }
    presets = load_cost_presets(toml)
    catalog = build_model_catalog(providers, toml, presets)
    lines = catalog.splitlines()
    assert len(lines) == 4, f"3 模型 + 1 未限定占位 = 4 行: {catalog}"

    # ① mimo-v2.5：成本来自 toml [cost] 配置（¥1.0/2.0——每百万 token）
    row = json.loads(lines[0])
    assert row["provider"] == "mimo" and row["model"] == "mimo-v2.5"
    assert row["cost"] == {"symbol": "¥", "input": 1.0, "output": 2.0,
                           "reasoning": 2.0, "cache_read": 0.2,
                           "unit": "per 1M tokens"}, row["cost"]
    # 能力完整（ModelDescriptor 同源——含 [models.*] 覆盖档位与协议状态）
    assert row["efforts"] == ["low", "medium", "high"], row
    assert "thinking" in row["caps"] and "modalities" in row["caps"] \
        and "context_window" in row["caps"] and "max_output_tokens" in row["caps"], \
        "能力字段完整（判断适配的根本——不遗漏）"
    statuses = {s["modality"]: s["status"]
                for s in row["caps"]["modality_statuses"]}
    assert set(statuses) == {"text", "image", "audio", "video"}, statuses
    assert set(statuses.values()) == {"available"}, \
        f"compatible 下应全 available: {statuses}"
    assert row["caps"]["protocol_modalities"] == [
        "image", "audio", "video"], row["caps"]["protocol_modalities"]

    # ② mimo-v2.5-pro：无成本配置 → null（诚实标记——不显示兜底默认价）
    row2 = json.loads(lines[1])
    assert row2["model"] == "mimo-v2.5-pro"
    assert row2["cost"] is None, f"未配置成本应 null: {row2['cost']}"

    # ②' deepseek-flash：时段覆盖目录（v2——基础 + overrides + now）
    row_ds = json.loads(lines[2])
    assert row_ds["model"] == "deepseek-flash"
    c = row_ds["cost"]
    assert c["input"] == 1.0 and c["offset"] == "+00:00", c
    assert c["overrides"] == [{
        "when": {"time": "01:00-04:00", "days": [1, 2, 3, 4, 5]},
        "input": 2.0, "output": 8.0, "reasoning": 8.0, "cache_read": 0.04,
    }], c["overrides"]
    # 固定时钟两态：周一 02:00 UTC 高峰 / 05:00 UTC 空闲
    peak = datetime(2026, 9, 14, 2, tzinfo=timezone.utc).timestamp()
    off = datetime(2026, 9, 14, 5, tzinfo=timezone.utc).timestamp()
    c_peak = json.loads(
        build_model_catalog(providers, toml, presets, at=peak).splitlines()[2])["cost"]
    assert c_peak["now"]["input"] == 2.0 and \
        c_peak["now"]["at"] == "2026-09-14T02:00+00:00", c_peak["now"]
    c_off = json.loads(
        build_model_catalog(providers, toml, presets, at=off).splitlines()[2])["cost"]
    assert c_off["now"]["input"] == 1.0 and \
        c_off["now"]["at"] == "2026-09-14T05:00+00:00", c_off["now"]

    # ③ 未限定列表 → *任意* 占位（不编造档位/能力）
    row3 = json.loads(lines[3])
    assert row3["provider"] == "openai" and "任意" in row3["model"]
    assert row3["caps"] == {} and row3["cost"] is None

    # ④ 空注册表 → 空串（不崩）
    assert build_model_catalog(None) == ""
    # ⑤ 2026-11-13（OUT-000233）：top/offset 分页——JSONL 每行仍是模型对象，
    #    分页时追加单独 _page；不超页时保持原样（无 _page 噪声）。
    page1 = build_model_catalog(providers, toml, presets, top=2).splitlines()
    assert len(page1) == 3, page1
    meta = json.loads(page1[-1])["_page"]
    assert meta == {"total": 4, "offset": 0, "shown": 2,
                    "remaining": 2}, meta
    page2 = build_model_catalog(
        providers, toml, presets, top=2, offset=2).splitlines()
    meta2 = json.loads(page2[-1])["_page"]
    assert meta2["offset"] == 2 and meta2["shown"] == 2 \
        and meta2["remaining"] == 0, meta2
    whole = build_model_catalog(providers, toml, presets, top=200)
    assert "_page" not in whole and len(whole.splitlines()) == 4
    only_ds = build_model_catalog(providers, toml, presets,
                                  provider="ds", top=200).splitlines()
    assert len(only_ds) == 1 and json.loads(only_ds[0])["provider"] == "ds"
    print("✅ 模型目录（JSONL/成本与 null/能力完整/时段覆盖 now 两态/"
          "未限定占位/分页 _page）")


def test_provider_headers_parse():
    """[providers.<id>.headers] 子表：原始模板 + ${ENV} 惰性解析（A′5）。

    A′5 2026-09-12：load_providers 只存原始模板（未选中供应商引用缺失
    变量不再导致启动失败）；resolve_headers 在使用点插值（缺失仍显式报错）。
    """
    from deeparche.orch.providers import load_providers, resolve_headers

    os.environ["TEST_SESSION_TOKEN"] = "tok-123"
    try:
        toml = {"providers": {"go": {
            "base_url": "https://go.example.com", "api_key": "${GO_KEY}",
            "headers": {"x-opencode-session": "${TEST_SESSION_TOKEN}",
                        "x-client": "deeparche"},
        }}}
        spec = load_providers(toml)["go"]
        # 原始模板保留（惰性——不在加载期插值）
        assert spec.headers == {"x-opencode-session": "${TEST_SESSION_TOKEN}",
                                "x-client": "deeparche"}, spec.headers
        # 使用点解析
        assert resolve_headers(spec) == {"x-opencode-session": "tok-123",
                                         "x-client": "deeparche"}
        # 缺失环境变量：加载不报错（惰性），解析时显式报错
        bad = {"providers": {"go": {
            "base_url": "https://go.example.com", "api_key": "${GO_KEY}",
            "headers": {"x-token": "${NOT_SET_VAR_XYZ}"},
        }}}
        bad_spec = load_providers(bad)["go"]  # A′5：不再此处崩
        try:
            resolve_headers(bad_spec)
            raise AssertionError("解析缺失环境变量应报错")
        except ValueError as exc:
            assert "NOT_SET_VAR_XYZ" in str(exc)
        # 非字符串值 → 报错
        bad2 = {"providers": {"go": {
            "base_url": "https://go.example.com", "api_key": "${GO_KEY}",
            "headers": {"x-n": 1},
        }}}
        try:
            load_providers(bad2)
            raise AssertionError("非字符串头值应报错")
        except ValueError:
            pass
        print("✅ 供应商请求头（原始模板 + ${ENV} 使用点解析 + 缺失/类型报错）")
    finally:
        os.environ.pop("TEST_SESSION_TOKEN", None)


def test_unselected_provider_missing_env_no_crash():
    """A′5：未选中供应商引用缺失 ${ENV} 不再导致加载失败（选中才硬失败）。"""
    from deeparche.orch.providers import load_providers, resolve_headers

    toml = {"providers": {
        "broken": {"base_url": "https://b.local", "api_key": "${B_KEY}",
                   "headers": {"x-t": "${DEFINITELY_NOT_SET_QQ}"}},
        "ok": {"base_url": "https://ok.local", "api_key": "${OK_KEY}"},
    }}
    providers = load_providers(toml)  # 不应抛（此前 P1：库场景硬失败）
    assert "broken" in providers and "ok" in providers
    try:
        resolve_headers(providers["ok"])
        resolve_headers(providers["broken"])
        raise AssertionError("选中坏供应商应报错")
    except ValueError as exc:
        assert "DEFINITELY_NOT_SET_QQ" in str(exc)
    print("✅ 未选中供应商缺失 env 不崩（选中才硬失败）")


def test_adapter_default_headers():
    """请求头经 SDK default_headers 注入（三协议 × 两模式单点覆盖）。"""
    from unittest import mock
    from deeparche.llm.adapter import ProtocolAdapter, build_adapter

    a = build_adapter(protocol="compatible", base_url="https://api.x.com",
                      api_key="k", headers={"x-a": "b"})
    with mock.patch("openai.OpenAI") as m:
        a._sdk()
        assert m.call_args.kwargs.get("default_headers") == {"x-a": "b"}, m.call_args
    b = ProtocolAdapter(protocol="claude", base_url="https://api.y.com",
                        api_key="k")
    with mock.patch("anthropic.Anthropic") as m2:
        b._sdk()
        assert m2.call_args.kwargs.get("default_headers") is None, m2.call_args
    print("✅ adapter default_headers（配置注入 + 未配置 None）")


def test_restore_llm_settings_single_source():
    """2026-09-14：会话级 LLM 设置恢复单源（/sessions resume 与 --task 共用）。

    无保存 → 兜底解析（restored=False，状态原样）；有保存且凭证可用 →
    重建 llm（供应商/模型/思考/定价）并返回 restored=True。
    """
    import tempfile
    from deeparche.orch.bootstrap import build_agent
    from deeparche.orch.providers import ProviderSpec
    from deeparche.product.orch.actions.base import restore_llm_settings

    components = build_agent(api_key="sk-test", base_url="https://a/v1",
                             model="mimo-v2.5-pro",
                             work_dir=tempfile.mkdtemp(prefix="llmrestore_"))
    spec = ProviderSpec(id="deepseek", name="DeepSeek",
                        base_url="https://api.deepseek.com",
                        api_key="${DEEPSEEK_API_KEY}", protocol="compatible",
                        pricing="deepseek", models=("deepseek-v4-pro",),
                        default_model="deepseek-v4-pro")
    providers = {"deepseek": spec}
    os.environ["DEEPSEEK_API_KEY"] = "sk-ds"
    try:
        st = restore_llm_settings(components=components, providers=providers,
                                  toml_config={}, cost_presets=None,
                                  checkpoint={}, model="mimo-v2.5-pro")
        assert st.restored is False and st.model == "mimo-v2.5-pro", st
        st2 = restore_llm_settings(
            components=components, providers=providers, toml_config={},
            cost_presets=None,
            checkpoint={"provider": "deepseek", "model": "deepseek-v4-pro"})
        assert st2.restored is True, st2
        assert st2.provider == "deepseek"
        assert st2.model == "deepseek-v4-pro"
        # 2026-10-20：返回 ModelState 的六项派生状态必须齐备（审计 F3）
        assert st2.max_output_tokens and st2.context_window, st2
        assert components.llm.adapter.model == "deepseek-v4-pro"
        print("✅ restore_llm_settings（/sessions resume 与 --task 单源——兜底/恢复）")
    finally:
        os.environ.pop("DEEPSEEK_API_KEY", None)


def test_adapter_append_suffix_forwarded():
    """append_suffix 经唯一工厂生效（此前仅切换路径生效的漂移锁定）。"""
    from deeparche.llm.adapter import build_adapter

    a = build_adapter(protocol="compatible", base_url="https://api.z.com",
                      api_key="k", append_suffix=False)
    assert a.base_url == "https://api.z.com", a.base_url
    assert a.append_suffix is False
    b = build_adapter(protocol="compatible", base_url="https://api.z.com",
                      api_key="k")
    assert b.base_url == "https://api.z.com/v1", b.base_url
    print("✅ append_suffix（禁用原样 + 默认补全 + 实例记录供子代理继承）")


def test_build_llm_client_timeout_single_source():
    """R1 2026-09-16：LLM 构造单源——timeout/max_retries 透传。

    主装配经本函数（BuildConfig.timeout/max_retries——此前主装配不可配、
    仅子代理路径可传——参数面漂移过）；透传到达 adapter 与 LLMClient。
    """
    from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S
    from deeparche.orch.providers import build_llm_client

    c = build_llm_client(protocol="compatible", base_url="https://api.x.com",
                         api_key="k", model="m")
    assert c.adapter.timeout == DEFAULT_TIMEOUT_S, c.adapter.timeout
    assert c.adapter.max_retries == DEFAULT_MAX_RETRIES
    c2 = build_llm_client(protocol="compatible", base_url="https://api.x.com",
                          api_key="k", model="m", timeout=55.0, max_retries=1)
    assert c2.adapter.timeout == 55.0 and c2.adapter.max_retries == 1
    import deeparche.orch.bootstrap as bs
    cfg = bs.BuildConfig(timeout=55.0, max_retries=1)
    assert cfg.timeout == 55.0 and cfg.max_retries == 1, "BuildConfig 可配"
    print("✅ build_llm_client 超时/重试透传（R1 构造单源）")


def test_provider_prompt_cache_config():
    """TTL 配置解析：[providers.<id>.prompt_cache]（claude 5m/1h）。"""
    from deeparche.orch.providers import load_providers
    ps = load_providers({"providers": {"p": {
        "base_url": "https://x.test", "api_key": "k", "protocol": "claude",
        "prompt_cache": {"ttl": "1h"}}}})
    assert ps["p"].prompt_cache["ttl"] == "1h", ps["p"].prompt_cache
    assert ps["p"].prompt_cache["options"]["ttl"] == "1h"
    try:
        load_providers({"providers": {"p": {
            "base_url": "https://x.test", "api_key": "k", "protocol": "claude",
            "prompt_cache": {"ttl": "2h"}}}})
    except ValueError as exc:
        assert "5m|1h" in str(exc), exc
    else:
        raise AssertionError("非法 claude TTL 必须报错")
    print("✅ provider prompt_cache TTL 解析（claude 5m|1h）")


def test_provider_model_map_parse_and_validate():
    """供应商 model_map：解析成功 + 非法配置 fail-visible（含键路径）。"""
    from deeparche.orch.providers import load_providers

    toml = {
        "models": {
            "mimo-v2.6-pro": {"modalities": ["text", "image", "audio", "video"]},
            "opendesign/mimo-v2.6-pro": {
                "inherits": "mimo-v2.6-pro",
                "modalities": ["text", "image", "audio"],
            },
        },
        "providers": {
            "official": {
                "base_url": "u", "api_key": "${K}",
                "models": ["mimo-v2.6-pro"],
            },
            "opendesign-go": {
                "base_url": "u", "api_key": "${K}",
                "models": ["mimo-v2.6-pro"],
                "model_map": {"mimo-v2.6-pro": "opendesign/mimo-v2.6-pro"},
            },
        },
    }
    reg = load_providers(toml)
    assert reg["official"].model_map == {}
    assert reg["opendesign-go"].model_map == {
        "mimo-v2.6-pro": "opendesign/mimo-v2.6-pro"}

    base = {"base_url": "u", "api_key": "${K}", "models": ["wire"]}
    cases = [
        ({"model_map": ["not-a-table"]}, "必须是表"),
        ({"model_map": {"wire": 1}}, "value 必须是非空字符串"),
        ({"model_map": {"wire": ""}}, "value 必须是非空字符串"),
        ({"model_map": {1: "profile"}}, "key 必须是非空字符串"),
        ({"model_map": {"wire": "*"}}, '不允许 "*"'),
        ({"model_map": {"*": "profile"}}, '不允许 "*"'),
        ({"model_map": {"other": "profile"}}, "不在 models 列表内"),
        ({"model_map": {"wire": "ghost"}}, "指向未定义的"),
    ]
    for extra, needle in cases:
        cfg = {"models": {"profile": {}}, "providers": {"p": {**base, **extra}}}
        try:
            load_providers(cfg)
        except ValueError as exc:
            text = str(exc)
            assert "[providers.p].model_map" in text, text
            assert needle in text, text
        else:
            raise AssertionError(f"应拒绝非法 model_map: {extra}")

    # models 为空（不限定列表）时也必须拒绝 "*" key——通配不是'任意模型'
    try:
        load_providers({
            "models": {"profile": {}},
            "providers": {"p": {
                "base_url": "u", "api_key": "${K}",
                "model_map": {"*": "profile"},
            }},
        })
    except ValueError as exc:
        text = str(exc)
        assert "[providers.p].model_map" in text and '不允许 "*"' in text, text
    else:
        raise AssertionError("models 为空时也应拒绝 model_map key='*'")
    print("✅ provider model_map 解析/校验（目标 profile + key/models + 通配/类型）")


def test_model_map_catalog_profile_and_caps():
    """catalog：同一 wire ID 可因 provider.model_map 使用不同 profile 能力。"""
    import json
    from deeparche.orch.providers import build_model_catalog, load_providers

    toml = {
        "models": {
            "mimo-v2.6-pro": {
                "context_window": 1048576,
                "max_output_tokens": 131072,
                "thinking_efforts": ["low", "medium", "high"],
                "modalities": ["text", "image", "audio", "video"],
            },
            "opendesign/mimo-v2.6-pro": {
                "inherits": "mimo-v2.6-pro",
                "modalities": ["text", "image", "audio"],
            },
        },
        "providers": {
            "official": {
                "base_url": "u", "api_key": "${K}",
                "protocol": "responses",
                "models": ["mimo-v2.6-pro"],
            },
            "opendesign-a": {
                "base_url": "u", "api_key": "${K}",
                "models": ["mimo-v2.6-pro"],
                "model_map": {"mimo-v2.6-pro": "opendesign/mimo-v2.6-pro"},
            },
            "opendesign-b": {
                "base_url": "u", "api_key": "${K}",
                "models": ["mimo-v2.6-pro"],
                "model_map": {"mimo-v2.6-pro": "opendesign/mimo-v2.6-pro"},
            },
        },
    }
    providers = load_providers(toml)
    rows = {
        (r["provider"], r["model"]): r
        for r in map(json.loads, build_model_catalog(providers, toml).splitlines())
    }
    official = rows[("official", "mimo-v2.6-pro")]
    assert official["caps"]["modalities"] == [
        "text", "image", "audio", "video"], official
    assert "profile" not in official, "未映射不输出 profile"
    official_statuses = {s["modality"]: s["status"]
                         for s in official["caps"]["modality_statuses"]}
    assert official_statuses["text"] == "available"
    assert official_statuses["image"] == "available"
    assert official_statuses["audio"] == "blocked", official_statuses
    assert official_statuses["video"] == "blocked", official_statuses

    a = rows[("opendesign-a", "mimo-v2.6-pro")]
    b = rows[("opendesign-b", "mimo-v2.6-pro")]
    for row in (a, b):
        assert row["profile"] == "opendesign/mimo-v2.6-pro", row
        assert row["caps"]["modalities"] == ["text", "image", "audio"], row
        assert row["caps"]["context_window"] == 1048576, "inherits 保留其余能力"
    assert a["caps"] == b["caps"], "多供应商共享同一 profile"
    print("✅ catalog model_map（profile 字段 + 供应商裁切 + 共享 profile）")


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
