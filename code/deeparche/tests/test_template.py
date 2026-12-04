"""H1 统一模板占位符（2026-09-25）——render 单源 / 稳定性 / headers 接入契约。

覆盖（批 H1 必做 #5）：
1. 混合串（${ENV} + {name}）/ 转义 / JSON 原样保留
2. 未知占位符可见（键路径 + 文档指路）+ 注册表守卫（重名/非法）
3. 稳定性分级（session 稳 / process 稳 / per_call 变）
4. headers 整表渲染（键路径）+ env 单源
5. adapter 请求级注入（Mock SDK 捕获 extra_headers——静态路径零变化）
6. build_llm_client / build_fallback_llm / build_agent 透传
7. 子代理重绑（{session_id}=自身 id；父 adapter 不变；FallbackLLM 不克隆）
8. 文档同源（注册表 ↔ example.toml / extending.md 表——机械核对）
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）
from deeparche.product.orch.template import (
    DEFAULT_REGISTRY,
    DOC_POINTER,
    STABILITY_PER_CALL,
    STABILITY_PROCESS,
    STABILITY_SESSION,
    PlaceholderError,
    PlaceholderRegistry,
    RenderContext,
    make_child_renderer_factory,
    make_headers_renderer,
    needs_render,
    render,
    render_headers,
)


def _docs_path() -> Path:
    """extending.md（包内——Windows 仓库与 WSL 本地副本同构）。"""
    return Path(__file__).resolve().parents[1] / "docs" / "extending.md"


def _example_toml_path() -> Path:
    """包内示例资产 `examples/config/deeparche.example.toml`（T8b 2026-10-06）。

    路径 = `<包根>/examples/config/`（源码检出 = `code/deeparche/examples/config/`；
    WSL 本地副本同构——不再有"仓库根 vs 副本"两套位置）。
    """
    return (Path(__file__).resolve().parents[1]
            / "examples" / "config" / "deeparche.example.toml")


# ============================================================
# 1. 渲染语义
# ============================================================

def test_render_mixed_escape_and_json():
    """单串混合 / 转义 / 非占位花括号原样 / 空串。"""
    ctx = RenderContext(session_id="s-1", model="m-1", env={"TOKEN": "tok"})
    assert render("${TOKEN}-{session_id}/{model}", ctx) == "tok-s-1/m-1"
    assert render("a{{b}}c{session_id}", ctx) == "a{b}cs-1"
    # 非占位花括号（JSON 片段/中文/空格）原样保留——不误报
    assert render('{"k": 1}', ctx) == '{"k": 1}'
    assert render("{}", ctx) == "{}"
    assert render("", ctx) == "" and render(None, ctx) == ""
    # 值内不再二次扫描（单遍）——替换结果含 {x} 也不再展开
    ctx2 = RenderContext(session_id="{model}", model="M", env={})
    assert render("{session_id}", ctx2) == "{model}"
    print("✅ render 混合/转义/原样保留")


def test_render_unknown_placeholder_visible():
    """未知名 → PlaceholderError（键路径 + 文档指路 + 可用清单）。"""
    ctx = RenderContext(session_id="s")
    try:
        render("{nope}", ctx, where="[providers.x] headers.x-k")
        raise AssertionError("未注册占位符应报错")
    except PlaceholderError as exc:
        msg = str(exc)
        assert "nope" in msg, msg
        assert "[providers.x] headers.x-k" in msg, msg
        assert DOC_POINTER in msg, msg
        assert "session_id" in msg, "应列出可用占位符"
    # 注册表守卫：重名 / 非法名 / 非法稳定性
    reg = PlaceholderRegistry()
    reg.register("a", lambda c: "1", STABILITY_SESSION)
    for call in (
        lambda: reg.register("a", lambda c: "2", STABILITY_SESSION),
        lambda: reg.register("1bad", lambda c: "", STABILITY_SESSION),
        lambda: reg.register("ok2", lambda c: "", "no-grade"),
    ):
        try:
            call()
            raise AssertionError("注册表守卫未触发")
        except ValueError:
            pass
    print("✅ 未知名可见 + 注册表守卫")


def test_stability_grades():
    """稳定性分级：session 稳 / process 稳 / per_call 每次 render 变。"""
    ctx = RenderContext(session_id="s", env={})
    # session：同 ctx 两次 render 相同
    assert render("{session_id}", ctx) == render("{session_id}", ctx)
    assert render("{uuid_session}", ctx) == render("{uuid_session}", ctx)
    assert render("{provider_id}|{model}|{agent_name}", ctx) == \
        render("{provider_id}|{model}|{agent_name}", ctx)
    # process：同 ctx 恒定；run_id 与模块 RUN_ID 同源
    assert render("{run_id}", ctx) == render("{run_id}", ctx)
    assert render("{hostname}", ctx) == render("{hostname}", ctx)
    # per_call：两次 render 不同（随机源）
    assert render("{uuid}", ctx) != render("{uuid}", ctx)
    for name in ("nanoid", "random_hex"):
        a, b = render("{" + name + "}", ctx), render("{" + name + "}", ctx)
        assert a and b and a != b, name
    # 格式：date / iso_time / unix
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", render("{date}", ctx))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00",
                        render("{iso_time}", ctx))
    assert re.fullmatch(r"\d{10,}", render("{unix}", ctx))
    # 分级表（与文档表核对在 test_docs_same_source）
    assert DEFAULT_REGISTRY.stability_of("session_id") == STABILITY_SESSION
    assert DEFAULT_REGISTRY.stability_of("run_id") == STABILITY_PROCESS
    assert DEFAULT_REGISTRY.stability_of("uuid") == STABILITY_PER_CALL
    print("✅ 稳定性分级（session/process/per_call）")


def test_render_env_and_headers_keypath():
    """${ENV} 单源（ctx.env 注入 / 缺省 os.environ）+ headers 键路径。"""
    ctx = RenderContext(env={"A": "1"})
    assert render("${A}", ctx) == "1"
    try:
        render("${MISSING_XYZ}", ctx, where="k1")
        raise AssertionError("缺失环境变量应报错")
    except PlaceholderError as exc:
        assert "MISSING_XYZ" in str(exc) and "k1" in str(exc)
    # headers 整表：错误含具体头名（键路径）
    try:
        render_headers({"x-k": "{nope}"}, ctx, where="[providers.p] headers")
        raise AssertionError("headers 未知占位符应报错")
    except PlaceholderError as exc:
        assert "[providers.p] headers.x-k" in str(exc), str(exc)
    # 缺省 env = os.environ（真实环境变量）
    os.environ["H1_TEST_ENV_VAR"] = "vv"
    try:
        assert render("${H1_TEST_ENV_VAR}", RenderContext()) == "vv"
    finally:
        os.environ.pop("H1_TEST_ENV_VAR", None)
    assert needs_render({"a": "x"}) is False
    assert needs_render({"a": "{session_id}"}) is True
    assert needs_render({"a": "${TOKEN}"}) is True
    print("✅ ${ENV} 单源 + headers 键路径")


# ============================================================
# 2. adapter 请求级注入（Mock SDK）
# ============================================================

class _FakeUsage:
    def model_dump(self):
        return {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


class _FakeMessage:
    content = "ok"
    tool_calls = None
    reasoning_content = None


class _FakeResp:
    choices = [SimpleNamespace(message=_FakeMessage(), finish_reason="stop")]
    usage = _FakeUsage()


class _Capture:
    def __init__(self):
        self.kwargs: list[dict] = []

    def create(self, **kwargs):
        self.kwargs.append(kwargs)
        return _FakeResp()


class _FakeClient:
    def __init__(self, cap: _Capture):
        self.chat = SimpleNamespace(completions=cap)


def _compatible_adapter(headers, renderer=None):
    from deeparche.llm.adapter import ProtocolAdapter
    adapter = ProtocolAdapter(protocol="compatible", api_key="k", model="m",
                              headers=headers, headers_render=renderer)
    cap = _Capture()
    adapter._client = _FakeClient(cap)
    return adapter, cap


def test_adapter_request_headers_injection():
    """混合串 headers 经 Mock SDK 捕获：请求级 extra_headers 已渲染。"""
    ctx = RenderContext(session_id="s-1", env={"TOKEN": "tok"})
    renderer = make_headers_renderer(ctx, where="[providers] headers")
    adapter, cap = _compatible_adapter(
        {"x-mix": "${TOKEN}-{session_id}", "x-u": "{uuid}"}, renderer)
    adapter.chat([{"role": "user", "content": "hi"}])
    h1 = cap.kwargs[0]["extra_headers"]
    assert h1["x-mix"] == "tok-s-1", h1
    assert h1["x-u"]
    adapter.chat([{"role": "user", "content": "hi"}])
    h2 = cap.kwargs[1]["extra_headers"]
    assert h2["x-mix"] == "tok-s-1"
    assert h2["x-u"] != h1["x-u"], "per_call 占位符应每请求变"
    # 静态路径（无渲染器）：客户端级注入——request_headers 返回 None（零变化）
    static, cap2 = _compatible_adapter({"x-a": "1"})
    assert static.request_headers() is None
    static.chat([{"role": "user", "content": "hi"}])
    assert "extra_headers" not in cap2.kwargs[0]
    # 错误可见：未知占位符在请求路径显式报错（不静默）
    bad, _ = _compatible_adapter({"x": "{nope}"},
                                 make_headers_renderer(RenderContext()))
    try:
        bad.chat([{"role": "user", "content": "hi"}])
        raise AssertionError("未知占位符应在请求前报错")
    except PlaceholderError as exc:
        assert "nope" in str(exc)
    print("✅ adapter 请求级注入（Mock 捕获）+ 静态路径零变化")


def test_build_llm_client_and_fallback_passthrough():
    """构建单源透传：原始模板 + 渲染器（含 fallback 链成员各自 raw）。"""
    from deeparche.llm.adapter import ThinkingConfig
    from deeparche.orch.providers import (
        build_fallback_llm,
        build_llm_client,
        load_providers,
        resolve_headers,
    )
    os.environ["TOKEN"] = "t"  # 平台路径 resolve_headers 读 os.environ（用例自足）
    ctx = RenderContext(session_id="s", env={"TOKEN": "t"})
    renderer = make_headers_renderer(ctx, where="[providers] headers")
    factory = make_child_renderer_factory(ctx, where="[providers] headers")
    toml = {"providers": {
        "go": {"base_url": "https://go.example.com", "api_key": "${GO_KEY}",
               "headers": {"x-s": "${TOKEN}-{session_id}"}},
        "bk": {"base_url": "https://bk.example.com", "api_key": "${BK_KEY}",
               "headers": {"x-b": "{session_id}"}},
    }}
    specs = load_providers(toml)
    spec, spec2 = specs["go"], specs["bk"]
    # 无渲染器：既有 ${ENV} 单源（平台层零变化——{name} 不在本层展开）
    assert resolve_headers(spec) == {"x-s": "t-{session_id}"}
    # 有渲染器：原始模板（请求前渲染）
    assert resolve_headers(spec, render=renderer) == {"x-s": "${TOKEN}-{session_id}"}
    client = build_llm_client(
        protocol=spec.protocol, base_url=spec.base_url, api_key="k", model="m",
        headers=resolve_headers(spec, render=renderer),
        headers_render=renderer, headers_render_child=factory)
    ad = client.adapter
    assert ad.headers == {"x-s": "${TOKEN}-{session_id}"}
    assert ad.request_headers() == {"x-s": "t-s"}
    assert ad.headers_render_child is factory
    chain = build_fallback_llm(
        primary_spec=spec, primary_model="m", fallback_specs=[spec2],
        thinking=ThinkingConfig(), max_output_tokens=None,
        headers_render=renderer, headers_render_child=factory)
    members = list(getattr(chain, "providers"))
    assert len(members) == 2
    assert members[0].adapter.request_headers() == {"x-s": "t-s"}
    assert members[1].adapter.request_headers() == {"x-b": "s"}
    for m in members:
        assert m.adapter.headers_render is renderer
        assert m.adapter.headers_render_child is factory
    os.environ.pop("TOKEN", None)
    print("✅ build_llm_client / build_fallback_llm 透传")


def test_build_agent_wires_renderer(tmp_path):
    """BuildConfig → build_agent → adapter：渲染器与原始模板同步到位。"""
    from deeparche.orch.bootstrap import BuildConfig, build_agent
    ctx = RenderContext(session_id="s-9", env={"TOKEN": "t"})
    renderer = make_headers_renderer(ctx, where="[providers] headers")
    cfg = BuildConfig(
        work_dir=str(tmp_path), api_key="k", base_url="https://x", model="m",
        headers={"x-s": "${TOKEN}-{session_id}"}, headers_render=renderer,
        request_extensions={"prompt_cache_key": "{affinity_key}"},
        request_extensions_render=renderer,
        prompt_cache={"options": {"mode": "explicit", "ttl": "30m"}},
        register_tools=lambda registry: None)
    comps = build_agent(cfg)
    ad = comps.adapter
    assert ad.headers == {"x-s": "${TOKEN}-{session_id}"}
    assert ad.headers_render is renderer
    assert ad.request_headers() == {"x-s": "t-s-9"}
    assert ad.request_extensions == {"prompt_cache_key": "{affinity_key}"}
    kw = ad._kwargs_compatible([], None, {}, None, stream=False)
    assert kw["extra_body"]["prompt_cache_key"] == "s-9", kw
    assert ad.prompt_cache["options"]["ttl"] == "30m"
    assert kw["extra_body"]["prompt_cache_options"]["ttl"] == "30m", kw
    print("✅ build_agent 接线（BuildConfig → adapter）")


def test_assembly_renderer_resolution():
    """装配点解析：仅当 headers 含占位符且注入 ctx 时接入（静态零变化）。"""
    from deeparche.product.orch.assembly import _resolve_headers_renderers
    ctx = RenderContext(session_id="s")
    static = SimpleNamespace(active_spec=SimpleNamespace(headers={"x": "plain"}),
                             render_ctx=ctx)
    assert _resolve_headers_renderers(static) == (None, None)
    dynamic = SimpleNamespace(active_spec=SimpleNamespace(headers={"x": "{session_id}"}),
                              render_ctx=ctx)
    r, f = _resolve_headers_renderers(dynamic)
    assert r({"x": "{session_id}"}) == {"x": "s"} and callable(f)
    no_ctx = SimpleNamespace(active_spec=SimpleNamespace(headers={"x": "{session_id}"}),
                             render_ctx=None)
    assert _resolve_headers_renderers(no_ctx) == (None, None)
    print("✅ 装配点渲染器解析（静态/动态/无 ctx）")


# ============================================================
# 3. 子代理重绑（{session_id}=自身 id）
# ============================================================

def test_subagent_child_binding():
    """继承路径克隆为子代理绑定；父 adapter 不变；FallbackLLM 不克隆。"""
    from deeparche.llm.adapter import ProtocolAdapter
    from deeparche.orch.subagent_models import SubAgentModelService
    ctx = RenderContext(session_id="main-1", parent_session_id="root-0",
                        provider_id="p", model="m", work_dir="/w")
    renderer = make_headers_renderer(ctx, where="[providers] headers")
    factory = make_child_renderer_factory(ctx, where="[providers] headers")
    parent = ProtocolAdapter(api_key="k", model="m",
                             headers={"x-s": "{session_id}/{parent_session_id}"},
                             headers_render=renderer,
                             headers_render_child=factory)

    class _Fake:
        _deps = SimpleNamespace(parent_session_id="main-1")

        def _build_override_llm(self, *args, **kwargs):
            return SubAgentModelService._build_override_llm(
                self, *args, **kwargs)

    fake = _Fake()
    llm = SimpleNamespace(read_timeout=60, max_retries=2)  # 非 FallbackLLM
    child_llm = SubAgentModelService._bind_child_headers(fake, llm, parent, "sub-9")
    child_ad = child_llm.adapter
    assert child_ad is not parent
    assert child_ad.request_headers() == {"x-s": "sub-9/main-1"}
    assert child_ad.headers_render_child is factory, "孙代理重绑继续可用"
    # 父 adapter 不受影响（共享对象语义保持）
    assert parent.request_headers() == {"x-s": "main-1/root-0"}
    # FallbackLLM（共享链）不克隆
    fb = SimpleNamespace(providers=["x"], read_timeout=60, max_retries=2)
    assert SubAgentModelService._bind_child_headers(fake, fb, parent, "sub-9") is fb
    # 无工厂（平台路径）→ 原对象返回
    plain = ProtocolAdapter(api_key="k", model="m")
    assert SubAgentModelService._bind_child_headers(fake, llm, plain, "sub-9") is llm
    # 工厂契约：子上下文派生（父 ctx 不变）
    assert factory("c2", "main-1")({"x": "{session_id}"}) == {"x": "c2"}
    assert render("{session_id}", ctx) == "main-1"
    print("✅ 子代理重绑（自身 id / 父不变 / Fallback 不克隆）")


# ============================================================
# 4. 文档同源（注册表 ↔ 两处文档表——机械核对）
# ============================================================

_DOC_ROW_RE = re.compile(
    r"^\|\s*`\{(?P<name>[a-z_]+)\}`\s*\|\s*(?P<grade>session|process|per_call)\s*\|")
_TOML_ROW_RE = re.compile(
    r"^#\s+\{(?P<name>[a-z_]+)\}\s+(?P<grade>session|process|per_call)\b")


def test_affinity_key_scopes():
    """affinity_key：显式任务键优先；未设置回退真实 session_id；子代理回退自身。"""
    ctx = RenderContext(session_id="s-1", affinity_key="s-1:title")
    assert render("{affinity_key}", ctx) == "s-1:title"
    assert render("{session_id}", ctx) == "s-1"
    main = RenderContext(session_id="s-1")
    assert render("{affinity_key}", main) == "s-1"
    child = ctx.child("c-1", "s-1")
    assert render("{affinity_key}", child) == "c-1"
    assert render("{parent_session_id}", child) == "s-1"
    print("✅ affinity_key 作用域（任务键/回退会话/子代理自身）")


def test_docs_same_source():
    """example.toml + extending.md 占位符表与注册表逐项一致（名字 + 稳定性）。"""
    md = _docs_path().read_text(encoding="utf-8")
    toml = _example_toml_path().read_text(encoding="utf-8")
    doc_rows = {m.group("name"): m.group("grade")
                for line in md.splitlines()
                if (m := _DOC_ROW_RE.match(line))}
    toml_rows = {m.group("name"): m.group("grade")
                 for line in toml.splitlines()
                 if (m := _TOML_ROW_RE.match(line))}
    reg = {p.name: p.stability for p in DEFAULT_REGISTRY.items()}
    assert len(reg) == 18, f"P0+P1 应为 18 项——实际 {len(reg)}"
    assert doc_rows == reg, (
        "extending.md 表与注册表不同源：",
        {k: (doc_rows.get(k), v) for k, v in reg.items() if doc_rows.get(k) != v})
    assert toml_rows == reg, (
        "example.toml 表与注册表不同源：",
        {k: (toml_rows.get(k), v) for k, v in reg.items() if toml_rows.get(k) != v})
    # 文档指路常量可定位（节标题存在）
    assert "「模板占位符」" in md
    print("✅ 文档同源（example.toml + extending.md ↔ 注册表 18 项）")


if __name__ == "__main__":
    import tempfile
    test_render_mixed_escape_and_json()
    test_render_unknown_placeholder_visible()
    test_stability_grades()
    test_render_env_and_headers_keypath()
    test_adapter_request_headers_injection()
    test_build_llm_client_and_fallback_passthrough()
    with tempfile.TemporaryDirectory() as td:
        test_build_agent_wires_renderer(Path(td))
    test_assembly_renderer_resolution()
    test_subagent_child_binding()
    test_affinity_key_scopes()
    test_docs_same_source()
    print("\n模板占位符测试全部通过 ✅")
