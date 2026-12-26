#!/usr/bin/env python3
"""批 S1 通道 C（SystemModelCallService）测试 —— 2026-09-23。

覆盖（S0 决策口径）：
1. `invoke` **强制 JSON**：纯 JSON / 围栏 / 前后缀容忍；非法取值/非 JSON → fallback
2. kind 语义：decision→ask；assistive→""；structured→按 Spec
3. 配置：唯一真源 `[model_calls.<name>]`；旧 `[approval.reviewer]` 已删除
   （出现即 SpecError，含迁移路径）
4. 错误信息含**完整键路径**（model_calls.reviewer.*）+ 示例文件名指引
5. 成本：`cost_lines()` 独立行（calls/tokens——不并入主会话）
6. 守卫：通道 C **不进 ToolRegistry / list_schemas**（模型不可见）
7. Spec 表：title（S2 已接线）/summarize（S3 已接线）契约——行为测试见
   test_auto_title.py / test_summarize.py

运行：python tests/test_model_calls.py
"""

import contextlib
import json
import os
import sys
import tempfile
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.orch.model_calls import (  # noqa: E402
    ModelCallSpec,
    SpecError,
    SystemModelCallService,
    default_specs,
)
from deeparche.product.tools.registry import register_product_tools  # noqa: E402

PROVIDERS_TOML = """\
[agent]
provider = "fake"
model = "fake-model"

[providers.fake]
base_url = "https://fake.invalid/v1"
api_key = "${MC_FAKE_KEY}"
protocol = "compatible"
default_model = "fake-model"
"""


class _FakeAdapter:
    model = "fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None

    def __init__(self, text: str = "", exc: Exception | None = None):
        self._text = text
        self._exc = exc

    def chat(self, messages, tools=None, capabilities=None, format=None):
        if self._exc is not None:
            raise self._exc
        return self._text, None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        if self._exc is not None:
            raise self._exc
        if self._text:
            yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _fake_adapter(text: str = "", *, exc: Exception | None = None):
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter(text, exc)
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


class _ScriptedAdapter:
    """按脚本依次返回文本的假适配器（记录每次请求的 messages/tools）。"""

    model = "fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None

    def __init__(self, outputs: list, calls: list):
        # 共享调用方列表：同一 Context 内服务可能为每次 invoke 新建 adapter，
        # 脚本必须按调用顺序连续消费（不各自复制成第一项）。
        self._outputs = outputs
        self._calls = calls

    def chat(self, messages, tools=None, capabilities=None, format=None):
        raise AssertionError("侧调用走流式（chat 不应被调用）")

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        self._calls.append({"messages": messages, "tools": tools,
                            "kwargs": kwargs})
        text = self._outputs.pop(0) if self._outputs else ""
        if isinstance(text, Exception):
            raise text
        if text:
            yield {"type": "text", "delta": text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _scripted_adapter(outputs: list):
    """脚本化假适配器（不发真实请求）；yield 已发生的请求记录列表。"""
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    calls: list = []
    providers_mod.build_adapter = lambda **k: _ScriptedAdapter(outputs, calls)
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield calls
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


@contextlib.contextmanager
def _isolated_user_config():
    """单源：`_test_bootstrap.scoped_user_config`（前缀仅诊断）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="mc_home_"):
        yield


def _workdir(*, model_calls: str = "", permissions: str = "") -> Path:
    work = Path(tempfile.mkdtemp(prefix="mc_")).resolve()
    write_config(work, "deeparche.toml", PROVIDERS_TOML + model_calls,
                                         encoding="utf-8")
    if permissions:
        (work / ".deeparche").mkdir(exist_ok=True)
        (work / ".deeparche" / "permissions.toml").write_text(
            permissions, encoding="utf-8")
    return work


_REVIEWER_ON = """\
[model_calls.reviewer]
enabled = true
provider = "fake"
"""


def test_invoke_forced_json_and_fallbacks():
    """强制 JSON：纯/围栏/前后缀；非法取值/非 JSON → Spec fallback。"""
    work = _workdir(model_calls=_REVIEWER_ON)
    with _isolated_user_config(), _fake_adapter(
            '{"decision": "deny", "reason": "危险"}') as _:
        svc = SystemModelCallService(str(work))
        value = svc.invoke("reviewer", tool="shell_execute", args="cmd:rm",
                           reason="测试")
        assert value == {"decision": "deny", "reason": "危险"}, value
        lines = svc.cost_lines()
        assert lines["reviewer"]["calls"] == 1, lines
        assert lines["reviewer"]["policy"] == "independent_line", lines
    for text in ("gibberish", '{"decision": "maybe"}', ""):
        work = _workdir(model_calls=_REVIEWER_ON)
        with _isolated_user_config(), _fake_adapter(text), \
                warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            svc = SystemModelCallService(str(work))
            res = svc.invoke_detailed("reviewer", tool="t", args="", reason="")
            assert res.ok is False and res.fallback_used is True, (text, res)
            assert res.value["decision"] == "ask", (text, res.value)
            assert any("model_calls.reviewer" in str(w.message) for w in caught)
    # 围栏容忍
    work = _workdir(model_calls=_REVIEWER_ON)
    with _isolated_user_config(), _fake_adapter(
            '前置说明\n```json\n{"decision": "allow"}\n```\n后注'):
        svc = SystemModelCallService(str(work))
        assert svc.invoke("reviewer", tool="t", args="", reason="")["decision"] \
            == "allow"
    print("✅ 强制 JSON（纯/围栏）+ 失败 → fallback（decision→ask）+ 独立成本行")


def test_kind_semantics_and_spec_contract():
    """kind 语义（decision/assistive/structured）+ 失败策略表 + Spec 契约。"""
    specs = default_specs()
    assert specs["reviewer"].kind == "decision"
    assert specs["reviewer"].fallback == "ask"
    assert specs["title"].kind == "assistive" and specs["title"].fallback == ""
    assert specs["summarize"].kind == "assistive"
    assert specs["title"].audit_source == "", "命名不落审批审计"
    # title/reviewer 的 JSON 契约不变（PLAN-000428 C1）
    assert specs["reviewer"].output_mode == "json"
    assert specs["title"].output_mode == "json"
    assert specs["title"].output_schema.get("required") == ["title"]
    # S3 已接线：summarize 契约（默认开/text 输出/隔离请求/输入映射）
    sm = specs["summarize"]
    assert sm.enabled_default is True, "S3：summarize 默认开（可显式关闭）"
    assert sm.output_mode == "text", "C1：摘要直接消费文本（不 parse JSON）"
    assert sm.output_schema == {}, "C1：text 模式不再声明 JSON 必填键"
    assert sm.session_prefixed is False, "C1：摘要为隔离请求（无会话前缀）"
    assert set(sm.input_fields()) == {"turns", "guidance"}, sm.input_map
    assert sm.max_retries == 3, "transport 默认重试保留 3（0 = 不重试）"
    assert sm.retry_transport is True, \
        "C1：summarize 必须把 max_retries 下发给传输层"
    assert specs["title"].retry_transport is False
    assert specs["reviewer"].retry_transport is False
    # ⚠ 2026-10-16：**不再有魔法预算**。原 `timeout_s=90.0 / max_tokens=1024`
    # 是无官方背书的常量（本项目审计把这类列为 P1——见
    # .tasks/PLAN/审计-双轨与无背书回退-20260913.md）。现在缺省 = `None` =
    # **继承配置真源**：超时取连接层单源、输出上限取目标模型的 max_output_tokens。
    assert sm.no_response_timeout_s is None and sm.max_tokens is None, \
        f"内置 Spec 不得再带魔法预算: {(sm.no_response_timeout_s, sm.max_tokens)}"
    assert specs["title"].max_tokens is None \
        and specs["title"].no_response_timeout_s is None
    assert specs["reviewer"].max_tokens is None \
        and specs["reviewer"].no_response_timeout_s is None
    assert sm.audit_source == "", "摘要不落审批审计"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        work = _workdir(model_calls='[model_calls.title]\nenabled = true\n'
                                   'provider = "fake"\n')
        with _isolated_user_config(), _fake_adapter("不是 JSON"):
            svc = SystemModelCallService(str(work))
            res = svc.invoke_detailed("title", first_user_message="你好",
                                      assistant_summary="")
            assert res.value == "" and res.fallback_used, res
    # structured：按 Spec fallback 解析
    spec = ModelCallSpec(name="digest", kind="structured", fallback='{"x": 1}')
    work = _workdir(model_calls='[model_calls.digest]\nenabled = true\n'
                               'provider = "fake"\n')
    with _isolated_user_config(), _fake_adapter("乱码"):
        svc = SystemModelCallService(str(work), specs={"digest": spec})
        assert svc.invoke("digest") == {"x": 1}
    print("✅ kind 语义（decision→ask / assistive→空 / structured→按 Spec）+ 挂点")


def test_config_true_source_and_legacy_rejected():
    """唯一真源 `[model_calls.*]` 可用；旧 `[approval.reviewer]` → fail-visible。"""
    # 真源单独可用（无旧别名）
    work = _workdir(model_calls=_REVIEWER_ON)
    with _isolated_user_config(), _fake_adapter('{"decision": "allow"}'):
        svc = SystemModelCallService(str(work))
        assert svc.is_enabled("reviewer") is True
        assert svc.invoke("reviewer", tool="t", args="", reason="")["decision"] \
            == "allow"
    # 旧键出现 → SpecError（含迁移路径；不双读/不静默忽略）
    perms = ('[approval]\ntool_confirmation = true\n[approval.reviewer]\n'
             'enabled = true\nprovider = "fake"\n')
    work2 = _workdir(model_calls=_REVIEWER_ON, permissions=perms)
    with _isolated_user_config():
        svc2 = SystemModelCallService(str(work2))
        try:
            svc2.is_enabled("reviewer")
            assert False, "旧 [approval.reviewer] 应 fail-visible"
        except SpecError as exc:
            assert "[approval.reviewer]" in str(exc), exc
            assert "[model_calls.reviewer]" in str(exc), exc
    print("✅ 真源可用 + 旧 [approval.reviewer] fail-visible（含迁移路径）")


def test_errors_carry_key_path_and_discoverability():
    """错误信息含完整键路径 + 示例文件名（可发现性硬要求）。"""
    # 未知 Spec
    work = _workdir()
    with _isolated_user_config():
        svc = SystemModelCallService(str(work))
        try:
            svc.invoke("nope")
            assert False, "未知 Spec 应报错"
        except SpecError as exc:
            assert "[model_calls.<name>]" in str(exc), exc
    # 缺 provider / 未知 provider / 双 prompt / 非法 timeout → 键路径 + 示例指引
    cases = [
        # (toml, 期望键路径, 是否应带示例文件名指引——连接类错误带)
        ('[model_calls.reviewer]\nenabled = true\n',
         "model_calls.reviewer.provider", True),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "ghost"\n',
         "model_calls.reviewer.provider", True),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'prompt_system = "x"\nprompt_system_file = "p.md"\n',
         "model_calls.reviewer.prompt_system", False),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'no_response_timeout_s = -1\n',
         "model_calls.reviewer.no_response_timeout_s", False),
    ]
    for toml_text, want, want_example in cases:
        work = _workdir(model_calls=toml_text)
        with _isolated_user_config():
            svc = SystemModelCallService(str(work))
            try:
                svc.validate("reviewer")
                assert False, f"{want}: 应 fail-visible"
            except SpecError as exc:
                assert want in str(exc), (want, str(exc))
                if want_example:
                    assert "deeparche.example.toml" in str(exc), exc
    print("✅ 错误含完整键路径 + 示例指引（可发现性）")


def test_no_tool_leak_guard():
    """守卫：通道 C 不进 ToolRegistry / list_schemas（模型不可见）。"""
    work = tempfile.mkdtemp(prefix="mc_tools_")
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=work)
    blob = json.dumps(reg.list_schemas(), ensure_ascii=False).lower()
    # 通道 C 专有 token（title/summarize 属通用词——工具参数可能合法出现，
    # 不作为泄漏判据；专有面 = model_calls/systemmodelcall/reviewer）
    for token in ("model_calls", "systemmodelcall", "reviewer"):
        assert token not in blob, f"{token} 泄漏进 tools JSON"
    assert all("model_call" not in t.name for t in reg.list_all())
    # 服务本身不是工具（无 ToolDef/register 接口——仅守卫表达）
    svc = SystemModelCallService(work)
    assert not hasattr(svc, "list_schemas"), "通道 C 不得暴露工具面"
    print("✅ 守卫：无 ToolDef 泄漏（model_calls/reviewer 不进 tools JSON）")


@contextlib.contextmanager
def _spy_client(captured: list):
    """记录 `build_llm_client` 的实参，**同时真构造客户端**（适配器打桩）。

    为什么要"真构造"：服务调用的是**客户端**接口（`complete`），裸 `_FakeAdapter`
    没有它 ⇒ 打桩 `build_llm_client` 本身会让调用失败（首版踩到）。
    这里只把 `build_adapter` 打桩（与既有 `_fake_adapter` 同款），参数照常记录。
    """
    import deeparche.orch.providers as providers_mod
    real_client = providers_mod.build_llm_client
    real_adapter = providers_mod.build_adapter

    def _spy(**kw):
        captured.append(kw)
        return real_client(**kw)

    providers_mod.build_llm_client = _spy
    providers_mod.build_adapter = lambda **k: _FakeAdapter('{"title": "T"}')
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield
    finally:
        providers_mod.build_llm_client = real_client
        providers_mod.build_adapter = real_adapter
        os.environ.pop("MC_FAKE_KEY", None)


def test_inherits_session_model_and_model_config():
    """通道 C **不发明隐含配置**（2026-10-16 用户裁定）。

    ① 未配 provider/model ⇒ 模型名继承 `fallback_model`（**会话当前模型**），
       不是供应商的 `default_model`；
    ② 输出上限 / 思考 / 思考档位取自**目标模型配置** `[models."<名>"]`
       （与主对话、与子代理同一条规则）；
    ③ 超时取**连接层单源**（不再有本模块与 Spec 各写一份的 30/90）。
    """
    captured: list = []
    work = _workdir(model_calls=(
        '[models."fake-model"]\n'
        'max_output_tokens = 12345\n'
        'thinking = false\n'
        'thinking_effort = "medium"\n'))
    with _spy_client(captured), _isolated_user_config():
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     fallback_model="fake-model")
        assert svc.invoke("title", first_user_message="你好",
                          assistant_summary="") == {"title": "T"}
    assert captured, "未构造客户端"
    kw = captured[0]
    assert kw["model"] == "fake-model", f"模型名未继承会话模型: {kw['model']}"
    assert kw["max_output_tokens"] == 12345, \
        f"输出上限未取模型配置（是否又发明了常量？）: {kw['max_output_tokens']}"
    assert kw["thinking"].enabled is False, kw["thinking"]
    assert kw["thinking"].effort == "medium", kw["thinking"].effort
    from deeparche.core.compaction import DEFAULT_NO_RESPONSE_TIMEOUT_S
    assert kw["timeout"] == DEFAULT_NO_RESPONSE_TIMEOUT_S, kw["timeout"]
    print("✅ 继承：会话模型 + 模型配置（输出上限/思考/档位/无响应阈值）")


def test_explicit_overrides_win():
    """显式收紧项优先于继承（`[model_calls.<name>]` 的 `max_tokens` / `thinking`）。"""
    captured: list = []
    work = _workdir(model_calls=(
        '[models."fake-model"]\nmax_output_tokens = 12345\nthinking = true\n'
        '[model_calls.title]\nenabled = true\nmax_tokens = 999\n'
        'thinking = false\nthinking_effort = "low"\n'))
    with _spy_client(captured), _isolated_user_config():
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     fallback_model="fake-model")
        svc.invoke("title", first_user_message="你好", assistant_summary="")
    kw = captured[0]
    assert kw["max_output_tokens"] == 999, kw["max_output_tokens"]
    assert kw["thinking"].enabled is False, kw["thinking"]
    assert kw["thinking"].effort == "low", kw["thinking"].effort
    print("✅ 显式收紧优先（max_tokens / thinking / thinking_effort）")


def test_affinity_header_and_body():
    """title 隔离 key / summarize 隔离 key；headers + request_extensions 同源渲染。"""
    work = _workdir(model_calls=(
        '\n[providers.fake.headers]\n'
        '"x-opencode-session" = "{affinity_key}"\n'
        '\n[providers.fake.request_extensions]\n'
        '"prompt_cache_key" = "{affinity_key}"\n'
        '\n[model_calls.title]\nenabled = true\nprovider = "fake"\n'
        '\n[model_calls.summarize]\nenabled = true\nprovider = "fake"\n'))
    import deeparche.orch.providers as providers_mod
    captured: list = []
    real = providers_mod.build_llm_client

    def _spy(**kw):
        captured.append(kw)
        return object()

    providers_mod.build_llm_client = _spy
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     session_id="s-1")
        spec = svc.spec("title")
        cfg = svc.call_config("title")
        targets = svc._resolve_targets(spec, cfg)
        key = svc._affinity_key(spec, False)
        assert key == "s-1:title", key
        clients, err, no_response = svc._build_clients(
            spec, cfg, targets, affinity_key=key)
        assert clients and not err, (clients, err)
        assert no_response > 0
        kw = captured[-1]
        assert kw["headers_render"](kw["headers"])["x-opencode-session"] == "s-1:title"
        assert (kw["request_extensions_render"](kw["request_extensions"])
                ["prompt_cache_key"] == "s-1:title")

        sspec = svc.spec("summarize")
        scfg = svc.call_config("summarize")
        stargets = svc._resolve_targets(sspec, scfg)
        skey = svc._affinity_key(sspec, False)
        assert skey == "s-1:summarize", skey
        sclients, serr, s_no_response = svc._build_clients(
            sspec, scfg, stargets, affinity_key=skey)
        assert sclients and not serr, (sclients, serr)
        assert s_no_response > 0
        skw = captured[-1]
        assert skw["headers_render"](skw["headers"])["x-opencode-session"] \
            == "s-1:summarize"
        assert (skw["request_extensions_render"](skw["request_extensions"])
                ["prompt_cache_key"] == "s-1:summarize")
        print("✅ affinity header/body（title/summarize 均为隔离 key）")
    finally:
        providers_mod.build_llm_client = real
        os.environ.pop("MC_FAKE_KEY", None)


def test_cache_keeper_config_and_timer():
    """保活配置：默认 off；provider 覆盖；smart 缺 ttl 可见报错。"""
    from deeparche.product.orch.cache_keeper import resolve_cache_config
    cfg = resolve_cache_config({}, "x")
    assert cfg.keepalive == "off", cfg
    cfg2 = resolve_cache_config(
        {"cache": {"keepalive": "smart", "ttl_s": 300},
         "providers": {"x": {"cache": {"ttl_s": 600, "max_pings": 3}}}},
        "x")
    assert cfg2.keepalive == "smart" and cfg2.ttl_s == 600 and cfg2.max_pings == 3
    try:
        resolve_cache_config({"cache": {"keepalive": "smart"}}, "x")
    except ValueError as exc:
        assert "ttl_s" in str(exc), exc
    else:
        raise AssertionError("smart 缺 ttl 必须报错")
    print("✅ cache keepalive 配置（off 默认/覆盖/校验）")


def test_cache_keeper_ping_budget_busy_low_hit():
    """Ping 原样快照 + 单飞 busy + 预算/低命中止损。"""
    from types import SimpleNamespace
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.product.orch.cache_keeper import CacheConfig, CacheKeeper

    class _P:
        def __init__(self, usage):
            self.adapter = object()
            self.usage = usage
            self.calls = []

        def complete(self, messages, tools=None, capabilities=None, *,
                     max_tokens=None):
            self.calls.append((messages, tools, max_tokens))
            return "k", [], self.usage, "", "stop"

    msg = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    usage = Usage(input_tokens=1000, output_tokens=1,
                  cache_read_tokens=1000, cache_miss_tokens=0, calls=1)
    p = _P(usage)
    loop = SimpleNamespace(llm=p)
    pricing = ModelPricing(input_price=0.27, output_price=1.1,
                           cache_read_price=0.07)
    tracker = CostTracker(pricing=pricing)
    keeper = CacheKeeper(
        loop=loop, pricing_getter=lambda: pricing,
        config=CacheConfig(keepalive="smart", ttl_s=300, interval_s=300,
                           budget_ratio=0.5, max_pings=3,
                           min_recompute_savings=0),
        session_id="s-1",
        usage_sink=lambda u, c: tracker.add_keepalive(u, cost=c))
    keeper.on_request_success(msg, tools, usage, provider=p)
    keeper.on_turn_end()
    keeper._cancel()                      # 测试直接调 _ping，不跑真实 timer
    msg[0]["content"] = "mutated"         # 快照必须不受调用方后续修改影响
    keeper.on_turn_start()                # busy：绝不 Ping
    keeper._ping()
    assert not p.calls, "busy 期间不得 Ping"
    keeper.on_turn_end()
    keeper._cancel()
    keeper._ping()
    assert len(p.calls) == 1, p.calls
    sent_msgs, sent_tools, max_tokens = p.calls[0]
    assert sent_msgs[0]["content"] == "hi", "Ping 必须原样快照"
    assert sent_tools == tools and max_tokens == 1
    assert tracker.keepalive_pings == 1, "keepalive ping 必须进独立账本"
    assert tracker.keepalive_cost > 0
    assert abs(tracker.total_cost - tracker.keepalive_cost) < 1e-12
    assert "保活" in tracker.format_full(), tracker.format_full()
    keeper._ping()                        # 预算 50% → 第二次前停
    assert len(p.calls) == 1, "预算应阻止第二次 Ping"
    assert keeper.status()["stopped_reason"] == "budget", keeper.status()

    low = Usage(input_tokens=1000, output_tokens=1,
                cache_read_tokens=100, cache_miss_tokens=900, calls=1)
    p2 = _P(low)
    k2 = CacheKeeper(
        loop=SimpleNamespace(llm=p2), pricing_getter=lambda: ModelPricing(
            input_price=0.27, output_price=1.1, cache_read_price=0.07),
        config=CacheConfig(keepalive="smart", ttl_s=300, interval_s=300,
                           min_recompute_savings=0),
        session_id="s-1")
    k2.on_request_success(msg, tools, low, provider=p2)
    k2.on_turn_end()
    k2._cancel()
    k2._ping()
    assert k2.status()["stopped_reason"] == "low_hit", k2.status()
    print("✅ cache keeper（原样快照/busy 单飞/预算/低命中）")
def test_side_call_request_intent_fail_closed():
    """M1.1：side call `sys_request` 写失败 ⇒ 不发送、不记成本。"""
    work = _workdir(model_calls=(
        "\n[model_calls.title]\nenabled = true\nprovider = \"fake\"\n"))

    class _Bad:
        def append_request_intent(self, *a, **k):
            raise RuntimeError("disk full")

    with _fake_adapter('{"title": "不应发生"}'):
        svc = SystemModelCallService(str(work), event_context=_Bad())
        res = svc.invoke_detailed("title", first_user_message="hi",
                                  assistant_summary="")
        assert res.ok is False and res.fallback_used, res
        assert "请求意图" in res.error, res.error
        assert svc.cost_lines().get("title", {}).get("calls", 0) == 0
    print("✅ side call：sys_request 写失败 ⇒ fail-closed（不发送/不记成本）")


def test_side_call_request_result_and_crash_unknown():
    """M1.1：成功有 request+result；异常只有 request（unknown，不伪造）。"""
    from deeparche.core.context import ContextManager
    work = _workdir(model_calls=(
        "\n[model_calls.title]\nenabled = true\nprovider = \"fake\"\n"))
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    with _fake_adapter('{"title": "T"}'):
        svc = SystemModelCallService(str(work), event_context=lambda: ctx)
        value = svc.invoke("title", first_user_message="hi",
                           assistant_summary="")
        assert value.get("title") == "T", value
        req = [e for e in ctx.events if e.kind == "sys_request"]
        res = [e for e in ctx.events if e.kind == "sys_model_result"]
        assert req and res, [e.kind for e in ctx.events]
        assert res[-1].payload["request_id"] == req[-1].payload["call_id"]
    ctx2 = ContextManager("SYS")
    ctx2.ensure_epoch("SYS", [])
    with _fake_adapter(exc=RuntimeError("boom")):
        svc2 = SystemModelCallService(str(work), event_context=lambda: ctx2)
        res2 = svc2.invoke_detailed("title", first_user_message="hi",
                                    assistant_summary="")
        assert res2.ok is False, res2
    assert any(e.kind == "sys_request" for e in ctx2.events)
    assert not any(e.kind == "sys_model_result" for e in ctx2.events)
    print("✅ side call：request/result 成对；崩溃仅 request（unknown）")


def test_no_response_timeout_unified_default_and_override():
    """摘要/标题/审批同一 inactivity 默认 180；任务级显式可覆盖。"""
    from deeparche.core.compaction import DEFAULT_NO_RESPONSE_TIMEOUT_S

    work = _workdir()
    with _isolated_user_config(), _fake_adapter("{}"):
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     fallback_model="fake-model")
        for name in ("title", "reviewer", "summarize"):
            spec = svc.spec(name)
            cfg = svc.call_config(name)
            timeout, _max_tokens, _retries = svc._resolve_limits(spec, cfg)
            assert timeout is None, (name, timeout)
            runtime = svc._runtime_for(spec, cfg)
            assert runtime.no_response_timeout_s == DEFAULT_NO_RESPONSE_TIMEOUT_S, \
                (name, runtime.no_response_timeout_s)

    work2 = _workdir(model_calls=(
        '[model_calls.title]\nenabled = true\nprovider = "fake"\n'
        'no_response_timeout_s = 0.25\n'))
    with _isolated_user_config(), _fake_adapter("{}"):
        svc2 = SystemModelCallService(str(work2), fallback_provider="fake",
                                      fallback_model="fake-model")
        spec = svc2.spec("title")
        runtime = svc2._runtime_for(spec, svc2.call_config("title"))
        assert runtime.no_response_timeout_s == 0.25, runtime
    print("✅ 无响应 inactivity：三通道默认 180 + 任务级覆盖")


def test_side_call_no_response_no_cost_or_result():
    """无响应 abort：失败可见；不记成本、不写模型结果事件（无后台）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.compaction import NoResponseTimeout

    work = _workdir(model_calls=(
        "\n[model_calls.title]\nenabled = true\nprovider = \"fake\"\n"))
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    with _isolated_user_config(), _fake_adapter(
            exc=NoResponseTimeout("mock 180s 无数据")):
        svc = SystemModelCallService(str(work), event_context=lambda: ctx)
        res = svc.invoke_detailed("title", first_user_message="hi",
                                  assistant_summary="")
        assert res.ok is False and res.fallback_used, res
        assert "NoResponseTimeout" in res.error, res.error
        assert "title" not in svc.cost_lines(), svc.cost_lines()
    kinds = [e.kind for e in ctx.events]
    assert "sys_request" in kinds, kinds
    assert "sys_model_result" not in kinds, kinds
    print("✅ 无响应 abort：无成本行/结果事件（失败可见）")


def test_output_mode_text_and_json_contract():
    """C1：text 模式直接返回文本；空输出不重试；json 模式契约不变。"""
    work = _workdir()
    text_spec = ModelCallSpec(
        name="digest", kind="assistive",
        prompt_user="历史:\n{text}", input_map={"text": "text"},
        output_mode="text", fallback="")
    json_spec = ModelCallSpec(
        name="digest", kind="assistive",
        prompt_user="历史:\n{text}", input_map={"text": "text"},
        output_schema={"required": ["summary"]})

    def _svc(spec):
        return SystemModelCallService(
            str(work), specs={"digest": spec},
            fallback_provider="fake", fallback_model="fake-model")

    # text：非 JSON 的 Markdown 直接作为结果（不 parse/不做 JSON fallback）
    with _isolated_user_config(), _scripted_adapter(
            ["## Goal\n- [GOAL] 隔离摘要"]) as calls:
        svc = _svc(text_spec)
        value = svc.invoke("digest", text="待摘要")
        assert value == "## Goal\n- [GOAL] 隔离摘要", value
        assert calls[-1]["tools"] == [], calls[-1]["tools"]
        assert len(calls[-1]["messages"]) == 1, calls[-1]["messages"]
        assert "待摘要" in calls[-1]["messages"][0]["content"]
        assert svc.cost_lines()["digest"]["calls"] == 1

    # text：空/纯空白 = 语义失败 → fallback；只调用一次（无语义重试）
    with _isolated_user_config(), _scripted_adapter(["   "]) as calls:
        svc = _svc(text_spec)
        res = svc.invoke_detailed("digest", text="待摘要")
        assert res.ok is False and res.fallback_used, res
        assert res.value == "", res.value
        assert len(calls) == 1, f"语义失败不得重试: {len(calls)}"
        assert svc.cost_lines()["digest"]["calls"] == 1

    # json：Markdown（非 JSON）仍按 fallback（title/reviewer 契约不变）
    with _isolated_user_config(), _scripted_adapter(["Markdown 不是 JSON"]) as calls:
        svc = _svc(json_spec)
        res = svc.invoke_detailed("digest", text="待摘要")
        assert res.ok is False and res.fallback_used, res
        assert len(calls) == 1
    print("✅ output_mode：text 直接返回/空输出不重试；json 契约不变")


def test_output_mode_invalid_fail_visible():
    """非法 output_mode → SpecError（含完整键路径）。"""
    try:
        ModelCallSpec(name="bad", kind="assistive", output_mode="yaml")
    except SpecError as exc:
        assert "model_calls.bad.output_mode" in str(exc), exc
    else:
        raise AssertionError("非法 output_mode 应 fail-visible")
    print("✅ 非法 output_mode → SpecError（完整键路径）")


def test_retry_zero_is_not_unlimited():
    """transport 默认 3 保留；0 = 不重试（不是 unlimited）；负数 fail-visible。"""
    work = _workdir()
    with _isolated_user_config(), _fake_adapter("{}"):
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     fallback_model="fake-model")
        spec = svc.spec("summarize")
        assert svc._resolve_limits(spec, svc.call_config("summarize"))[2] == 3

        svc0 = SystemModelCallService(
            str(work), fallback_provider="fake", fallback_model="fake-model",
            overrides={"summarize": {"max_retries": 0}})
        assert svc0._resolve_limits(
            svc0.spec("summarize"), svc0.call_config("summarize"))[2] == 0

        svc_bad = SystemModelCallService(
            str(work), fallback_provider="fake", fallback_model="fake-model",
            overrides={"summarize": {"max_retries": -1}})
        try:
            svc_bad._resolve_limits(
                svc_bad.spec("summarize"), svc_bad.call_config("summarize"))
        except SpecError as exc:
            assert "model_calls.summarize.max_retries" in str(exc), exc
        else:
            raise AssertionError("负数 max_retries 应 fail-visible")
    print("✅ transport 默认 3；0 = 不重试；负数 fail-visible")


def test_summarize_transport_retries_propagation():
    """C1：summarize 把有效 max_retries 下发给传输层；title 保持旧语义。"""
    work = _workdir()
    with _isolated_user_config(), _scripted_adapter(
            ["摘要正文", '{"title": "T"}']) as calls:
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     fallback_model="fake-model")
        assert svc.invoke("summarize", turns="X") == "摘要正文"
        assert calls[-1]["kwargs"].get("max_retries") == 3, calls[-1]["kwargs"]
        assert calls[-1]["kwargs"].get("timeout") == 180.0, calls[-1]["kwargs"]
        assert svc.invoke("title", first_user_message="hi",
                          assistant_summary="") == {"title": "T"}
        assert "max_retries" not in calls[-1]["kwargs"], \
            f"title 保持旧语义（timeout ⇒ 0 重试）: {calls[-1]['kwargs']}"
    # 显式 max_retries=0 → 下发 0（不重试；不是 unlimited/3）
    with _isolated_user_config(), _scripted_adapter(["摘要正文"]) as calls0:
        svc0 = SystemModelCallService(
            str(work), fallback_provider="fake", fallback_model="fake-model",
            overrides={"summarize": {"max_retries": 0}})
        assert svc0.invoke("summarize", turns="X") == "摘要正文"
        assert calls0[-1]["kwargs"].get("max_retries") == 0, calls0[-1]["kwargs"]
    print("✅ summarize 传输层重试下发（默认 3 / 显式 0）；title 不变")


def test_llm_transport_retry_fake_sdk():
    """C1：fake SDK 验证无输出重试；None/0 不重试；重试耗尽早失败。"""
    from types import SimpleNamespace

    from deeparche.core.compaction import NoResponseTimeout, collect_stream
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
    from deeparche.llm.client import LLMClient

    class _Chunk:
        def __init__(self, content=None, finish=None):
            self.usage = None
            self.choices = [SimpleNamespace(
                finish_reason=finish,
                delta=SimpleNamespace(content=content, reasoning_content=None,
                                      tool_calls=None))]

    class _Stream:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __iter__(self):
            return iter(self._chunks)

        def close(self):
            self.closed = True

    class _State:
        def __init__(self, failures):
            self.failures = failures
            self.attempts = 0
            self.configured = []

    class _SDK:
        """模拟 SDK：create 按 max_retries 重试连接/超时失败。"""

        def __init__(self, state, max_retries=0):
            self._state = state
            self.max_retries = max_retries
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create))

        def with_options(self, *, max_retries):
            self._state.configured.append(max_retries)
            return _SDK(self._state, max_retries)

        def _create(self, **kwargs):
            for attempt in range(self.max_retries + 1):
                self._state.attempts += 1
                if self._state.failures > 0:
                    self._state.failures -= 1
                    if attempt >= self.max_retries:
                        raise TimeoutError("fake no response")
                    continue
                return _Stream([_Chunk("OK"), _Chunk(None, "stop")])
            raise TimeoutError("fake no response")

    def _client(failures):
        adapter = ProtocolAdapter(
            protocol="compatible", base_url="https://fake.invalid/v1",
            api_key="k", model="m", append_suffix=False,
            thinking=ThinkingConfig(enabled=False),
            timeout=5.0, max_retries=3)
        client = LLMClient(adapter, read_timeout=5, max_retries=3)
        adapter._client = _SDK(_State(failures))
        return adapter._client._state, client

    msgs = [{"role": "user", "content": "hi"}]
    # ① max_retries=3：失败 2 次后成功（无输出/网络失败被重试）
    state, client = _client(failures=2)
    content, _calls, _usage, _reasoning, finish = collect_stream(
        client.stream(msgs, no_response_timeout_s=180, max_retries=3))
    assert content == "OK" and finish == "stop", (content, finish)
    assert state.attempts == 3, state.attempts
    assert state.configured == [3], state.configured

    # ② max_retries=3：重试耗尽 → NoResponseTimeout（共 1+3 次尝试）
    state, client = _client(failures=4)
    try:
        collect_stream(client.stream(msgs, no_response_timeout_s=180,
                                     max_retries=3))
    except NoResponseTimeout:
        pass
    else:
        raise AssertionError("重试耗尽必须 NoResponseTimeout")
    assert state.attempts == 4, state.attempts

    # ③ 不传 max_retries（title/reviewer 旧语义）：timeout ⇒ 0 重试
    state, client = _client(failures=1)
    try:
        collect_stream(client.stream(msgs, no_response_timeout_s=180))
    except NoResponseTimeout:
        pass
    else:
        raise AssertionError("旧语义应无重试并中止")
    assert state.attempts == 1, state.attempts
    assert state.configured == [0], state.configured

    # ④ max_retries=0：不重试（不是 unlimited）
    state, client = _client(failures=1)
    try:
        collect_stream(client.stream(msgs, no_response_timeout_s=180,
                                     max_retries=0))
    except NoResponseTimeout:
        pass
    else:
        raise AssertionError("0 必须不重试")
    assert state.attempts == 1, state.attempts
    assert state.configured == [0], state.configured
    print("✅ fake SDK：无输出重试 3 / 耗尽失败 / None 与 0 均不重试")


def _invoke_layers(work: Path, name: str, *, adapter_text: str,
                   **fields) -> tuple[list[dict], list, SystemModelCallService]:
    """调用并返回实际 messages/tools（请求形状矩阵证据）。"""
    with _isolated_user_config(), _scripted_adapter([adapter_text]) as calls:
        svc = SystemModelCallService(str(work), fallback_provider="fake",
                                     fallback_model="fake-model")
        res = svc.invoke_detailed(name, **fields)
        assert res.ok, (name, res.error)
        return calls[-1]["messages"], calls[-1]["tools"], svc


def test_reviewer_title_layered_request_shape():
    """默认 reviewer/title：system=策略/契约，user=数据（不互串）。"""
    work = _workdir(model_calls=(
        '[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
        '\n[model_calls.title]\nprovider = "fake"\n'))
    msgs, tools, _ = _invoke_layers(
        work, "reviewer", adapter_text='{"decision": "allow"}',
        tool="t-review", args="A-ARGS", reason="R-REASON", risk="只读")
    assert [m["role"] for m in msgs] == ["system", "user"], msgs
    assert tools == []
    system, user = msgs[0]["content"], msgs[1]["content"]
    assert "只输出 JSON" in system and "不确定" in system, system
    assert "工具: t-review" not in system and "A-ARGS" not in system, system
    assert "工具: t-review" in user and "参数摘要: A-ARGS" in user, user
    assert "风险: 只读" in user and "系统判定原因: R-REASON" in user, user

    msgs, tools, _ = _invoke_layers(
        work, "title", adapter_text='{"title": "标题"}',
        first_user_message="FIRST-MSG", assistant_summary="SUMMARY-DATA")
    assert [m["role"] for m in msgs] == ["system", "user"], msgs
    assert tools == []
    system, user = msgs[0]["content"], msgs[1]["content"]
    assert "标题" in system and "只输出 JSON" in system, system
    assert "FIRST-MSG" not in system and "SUMMARY-DATA" not in system, system
    assert "FIRST-MSG" in user and "SUMMARY-DATA" in user, user

    work = _workdir(model_calls='\n[model_calls.summarize]\nenabled = true\n'
                               'provider = "fake"\n')
    msgs, tools, _ = _invoke_layers(
        work, "summarize", adapter_text="摘要正文", turns="TURNS-DATA")
    assert [m["role"] for m in msgs] == ["system", "user"], msgs
    assert tools == []
    system, user = msgs[0]["content"], msgs[1]["content"]
    assert "[GOAL]" in system and "{turns}" not in system, system[:400]
    assert "TURNS-DATA" not in system, system[:400]
    assert "TURNS-DATA" in user, user[:400]
    print("✅ 默认分层：reviewer/title/summarize = [system, user]（数据不串层）")


def test_prompt_layer_selector_matrix():
    """内部 selector：默认/仅 system/仅 user/双层（不引入 prompt_scope）。"""
    base = ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n')
    fields = {"tool": "t", "args": "A", "reason": "R", "risk": "只读"}
    out = '{"decision": "allow"}'

    # 只配 system → 只替换 system；user 用内置默认
    work = _workdir(model_calls=base + 'prompt_system = "CUSTOM-SYSTEM"\n')
    msgs, _, _ = _invoke_layers(work, "reviewer", adapter_text=out, **fields)
    assert msgs[0]["content"] == "CUSTOM-SYSTEM", msgs[0]
    assert "工具: t" in msgs[1]["content"], msgs[1]

    # 只配 user → 只替换 user；system 用内置默认
    work = _workdir(model_calls=(
        base + 'prompt_user = "CUSTOM-USER {tool}/{args}/{reason}/{risk}"\n'))
    msgs, _, _ = _invoke_layers(work, "reviewer", adapter_text=out, **fields)
    assert "只输出 JSON" in msgs[0]["content"], msgs[0]
    assert msgs[1]["content"] == "CUSTOM-USER t/A/R/只读", msgs[1]

    # 两层都配 → 同时替换
    work = _workdir(model_calls=(
        base + 'prompt_system = "SYS-BOTH"\n'
               'prompt_user = "USER-BOTH {tool}"\n'))
    msgs, _, _ = _invoke_layers(work, "reviewer", adapter_text=out, **fields)
    assert msgs[0]["content"] == "SYS-BOTH", msgs[0]
    assert msgs[1]["content"] == "USER-BOTH t", msgs[1]

    # 都不配 → 内置 system + user（请求仍两条、tools=[]）
    work = _workdir(model_calls=base)
    msgs, tools, _ = _invoke_layers(work, "reviewer", adapter_text=out, **fields)
    assert len(msgs) == 2 and tools == [], (msgs, tools)
    print("✅ 内部 selector：默认/仅 system/仅 user/双层（无 prompt_scope）")


def test_prompt_layer_files_and_conflicts():
    """文件键生效（每层独立）；同层 inline+file → fail-visible。"""
    work = _workdir(model_calls=(
        '[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
        'prompt_system_file = "sys.md"\nprompt_user_file = "usr.md"\n'))
    (work / "sys.md").write_text("FILE-SYSTEM", encoding="utf-8")
    (work / "usr.md").write_text("FILE-USER {tool}", encoding="utf-8")
    msgs, _, _ = _invoke_layers(
        work, "reviewer", adapter_text='{"decision": "allow"}',
        tool="t-file", args="", reason="", risk="")
    assert msgs[0]["content"] == "FILE-SYSTEM", msgs[0]
    assert msgs[1]["content"] == "FILE-USER t-file", msgs[1]

    # 只配 system_file → user 用内置默认
    work = _workdir(model_calls=(
        '[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
        'prompt_system_file = "sys.md"\n'))
    (work / "sys.md").write_text("FILE-SYSTEM-ONLY", encoding="utf-8")
    msgs, _, _ = _invoke_layers(
        work, "reviewer", adapter_text='{"decision": "allow"}',
        tool="t", args="", reason="", risk="")
    assert msgs[0]["content"] == "FILE-SYSTEM-ONLY", msgs[0]
    assert "工具: t" in msgs[1]["content"], msgs[1]

    # 同层 inline + file → 构造期 fail-visible
    cases = [
        ('prompt_system = "x"\nprompt_system_file = "sys.md"\n', "prompt_system"),
        ('prompt_user = "x"\nprompt_user_file = "usr.md"\n', "prompt_user"),
    ]
    for extra, key in cases:
        work = _workdir(model_calls=(
            '[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n' + extra))
        with _isolated_user_config():
            svc = SystemModelCallService(str(work), fallback_provider="fake",
                                         fallback_model="fake-model")
            try:
                svc.validate("reviewer")
            except SpecError as exc:
                assert f"model_calls.reviewer.{key}" in str(exc), exc
                assert "二选一" in str(exc), exc
            else:
                raise AssertionError(f"{key} inline+file 应 fail-visible")
    print("✅ prompt_*_file 生效（每层独立）+ 同层双源 fail-visible")


def test_prompt_layers_reject_data_and_unknown_placeholders():
    """system 数据占位符 / user 未知占位符 / summarize 缺 turns → fail-visible。"""
    cases = [
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'prompt_system = "策略 {tool}"\n', "prompt_system", "数据占位符"),
        ('[model_calls.title]\nprovider = "fake"\n'
         'prompt_system = "格式 {first_user_message}"\n',
         "prompt_system", "数据占位符"),
        ('\n[model_calls.summarize]\nenabled = true\nprovider = "fake"\n'
         'prompt_system = "协议 {turns}"\n', "prompt_system", "数据占位符"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'prompt_user = "X {bogus}"\n', "prompt_user", "未知占位符"),
        ('\n[model_calls.summarize]\nenabled = true\nprovider = "fake"\n'
         'prompt_user = "总结: {guidance}"\n',
         "prompt_user", "缺少必需占位符"),
    ]
    for toml_text, key, marker in cases:
        work = _workdir(model_calls=toml_text)
        name = next(n for n in ("reviewer", "title", "summarize")
                    if toml_text.find(f"model_calls.{n}]") >= 0)
        with _isolated_user_config():
            svc = SystemModelCallService(str(work), fallback_provider="fake",
                                         fallback_model="fake-model")
            try:
                svc.validate(name)
            except SpecError as exc:
                assert f"model_calls.{name}.{key}" in str(exc), exc
                assert marker in str(exc), exc
            else:
                raise AssertionError(f"{key}/{marker} 应 fail-visible")
    print("✅ 模板边界：system 禁数据占位符 / user 未知占位符 / 缺 turns 均 fail-visible")


def test_system_template_accepts_static_braces():
    """system 不执行 format：JSON/未知/未配对花括号 → 接受且原样发送。"""
    out = '{"decision": "allow"}'
    for system_text in ('策略 {"a": 1} 原样', '规则 {foo} 保持静态',
                        '未配对 { 也接受'):
        toml_escape = system_text.replace("\\", "\\\\").replace('"', '\\"')
        work = _workdir(model_calls=(
            '[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
            f'prompt_system = "{toml_escape}"\n'))
        msgs, _, _ = _invoke_layers(
            work, "reviewer", adapter_text=out,
            tool="t", args="", reason="", risk="只读")
        assert msgs[0]["role"] == "system", msgs
        assert msgs[0]["content"] == system_text, (system_text, msgs[0])
        assert "工具: t" in msgs[1]["content"], msgs[1]
    print("✅ system 静态花括号（JSON/未知/未配对）接受且原样发送")


def test_prompt_old_keys_rejected_with_migration_hint():
    """旧 prompt/prompt_file → 装配期 fail-visible（0 兼容；提示新键）。"""
    for old, new in (('prompt = "x"', "prompt_user"),
                     ('prompt_file = "p.md"', "prompt_user_file")):
        work = _workdir(model_calls=(
            '[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
            f'{old}\n'))
        with _isolated_user_config():
            svc = SystemModelCallService(str(work), fallback_provider="fake",
                                         fallback_model="fake-model")
            try:
                svc.validate("reviewer")
            except SpecError as exc:
                assert f"model_calls.reviewer.{old.split(' ')[0]}" in str(exc), exc
                assert new in str(exc), exc
                assert "已删除" in str(exc), exc
            else:
                raise AssertionError(f"旧键 {old!r} 应 fail-visible（不静默忽略）")
    print("✅ 旧 prompt/prompt_file fail-visible（迁移到 prompt_user/prompt_user_file）")


if __name__ == "__main__":
    tests = [
        test_invoke_forced_json_and_fallbacks,
        test_kind_semantics_and_spec_contract,
        test_config_true_source_and_legacy_rejected,
        test_errors_carry_key_path_and_discoverability,
        test_no_tool_leak_guard,
        test_inherits_session_model_and_model_config,
        test_explicit_overrides_win,
        test_affinity_header_and_body,
        test_cache_keeper_config_and_timer,
        test_cache_keeper_ping_budget_busy_low_hit,
        test_side_call_request_intent_fail_closed,
        test_side_call_request_result_and_crash_unknown,
        test_no_response_timeout_unified_default_and_override,
        test_side_call_no_response_no_cost_or_result,
        test_output_mode_text_and_json_contract,
        test_output_mode_invalid_fail_visible,
        test_retry_zero_is_not_unlimited,
        test_summarize_transport_retries_propagation,
        test_llm_transport_retry_fake_sdk,
        test_reviewer_title_layered_request_shape,
        test_prompt_layer_selector_matrix,
        test_prompt_layer_files_and_conflicts,
        test_prompt_layers_reject_data_and_unknown_placeholders,
        test_system_template_accepts_static_braces,
        test_prompt_old_keys_rejected_with_migration_hint,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nmodel_calls 测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\nmodel_calls 测试全部通过 ✅（{len(tests)} 项）")
