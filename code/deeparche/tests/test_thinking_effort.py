"""thinking effort 测试——档位单源、三协议 SDK 参数翻译、校验、循环切换。

协议格式依据（全部官方/生产级证据）：
- DeepSeek 官方（api-docs.deepseek.com/guides/thinking_mode）：OpenAI 格式
  thinking:{type:enabled/disabled} + reasoning_effort:"low/high/max"（xhigh 接受）
- MiMo 官方：thinking:{type:enabled/disabled}（深度思考默认开启）
- Codex（codex-rs/protocol/openai_models.rs）：effort 枚举 as_str() 直传 wire，零映射
- Anthropic 官方 SDK：thinking:{type:enabled, budget_tokens}；max_tokens 必填

测试方式：mock 官方 SDK（openai/anthropic），捕获 create() 调用参数断言——
协议细节由 SDK 负责，本层只验证翻译正确。
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


# ---- 通用 Fake SDK（记录 create 参数，返回最小可用响应）----

class FakeOpenAIClient:
    instances: list = []

    def __init__(self, *a, **kw):
        self.chat_calls: list = []
        self.responses_calls: list = []
        FakeOpenAIClient.instances.append(self)
        # 与真实 SDK 同构：client.chat.completions.create / client.responses.create
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat_create))
        self.responses = SimpleNamespace(create=self._responses_create)

    def _chat_resp(self):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="hi", reasoning_content=None, tool_calls=None))], usage=None)

    def _chat_create(self, **kwargs):
        self.chat_calls.append(kwargs)
        return self._chat_resp()

    def _responses_create(self, **kwargs):
        self.responses_calls.append(kwargs)
        return SimpleNamespace(output=[], usage=None)


class FakeAnthropicClient:
    instances: list = []

    def __init__(self, *a, **kw):
        self.messages_calls: list = []
        FakeAnthropicClient.instances.append(self)
        # 与真实 SDK 同构：client.messages.create
        self.messages = SimpleNamespace(create=self._messages_create)

    def _messages_create(self, **kwargs):
        self.messages_calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="hi")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )


def patch_sdk(protocol):
    """mock SDK 客户端构造，返回 FakeClient（patch 全局 SDK 模块——adapter 函数内 import）。"""
    if protocol == "claude":
        import anthropic

        return patch.object(anthropic, "Anthropic", FakeAnthropicClient)
    import openai

    return patch.object(openai, "OpenAI", FakeOpenAIClient)


def make_adapter(protocol, **kw):
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig

    kw.setdefault("thinking", ThinkingConfig(**{k: v for k, v in kw.pop("thinking_kw", {}).items()}))
    return ProtocolAdapter(
        protocol=protocol,
        base_url="https://example.com/v1",
        api_key="sk-test",
        model="mimo-v2.5-pro",
        thinking=kw.pop("thinking", ThinkingConfig()),
        **kw,
    )


def test_effort_constants():
    """档位单源与默认值。"""
    from deeparche.llm.adapter import DEFAULT_EFFORT, THINKING_EFFORTS, next_effort

    assert THINKING_EFFORTS == ("low", "medium", "high", "xhigh", "max")
    assert DEFAULT_EFFORT == "high"
    # 循环切换（对齐 Kilo Ctrl+T cycleVariant）
    assert next_effort("low", THINKING_EFFORTS) == "medium"
    assert next_effort("max", THINKING_EFFORTS) == "low"          # 回绕
    assert next_effort("high", THINKING_EFFORTS) == "xhigh"
    assert next_effort(None, THINKING_EFFORTS) == "low"           # 无档 → 第一档
    assert next_effort("custom", THINKING_EFFORTS) == "low"       # 未知档 → 第一档
    assert next_effort("high", ()) is None                        # 空列表


def test_compatible_sdk_params_effort():
    """OpenAI 兼容：thinking.type 开关（extra_body）+ reasoning_effort 直传（无 budget_tokens）。"""
    from deeparche.llm.adapter import ThinkingConfig

    with patch_sdk("compatible"):
        a = make_adapter("compatible", thinking=ThinkingConfig(enabled=True, effort="high"))
        a.chat([{"role": "user", "content": "hi"}], None)
        kwargs = FakeOpenAIClient.instances[-1].chat_calls[-1]
        assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
        assert kwargs["reasoning_effort"] == "high"
        assert "budget_tokens" not in kwargs["extra_body"]["thinking"]

    # 五档全部直传（零映射，Codex 透传语义）
    for effort in ("low", "medium", "high", "xhigh", "max"):
        with patch_sdk("compatible"):
            a = make_adapter("compatible", thinking=ThinkingConfig(enabled=True, effort=effort))
            a.chat([], None)
            assert FakeOpenAIClient.instances[-1].chat_calls[-1]["reasoning_effort"] == effort, effort


def test_compatible_disabled_and_no_effort():
    """禁用思考显式 disabled（官方默认开启——必须显式关闭）；effort=None 不发送。"""
    from deeparche.llm.adapter import ThinkingConfig

    with patch_sdk("compatible"):
        a = make_adapter("compatible", thinking=ThinkingConfig(enabled=False, effort="high"))
        a.chat([], None)
        kwargs = FakeOpenAIClient.instances[-1].chat_calls[-1]
        assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
        assert "reasoning_effort" not in kwargs

    with patch_sdk("compatible"):
        a = make_adapter("compatible", thinking=ThinkingConfig(enabled=True, effort=None))
        a.chat([], None)
        kwargs = FakeOpenAIClient.instances[-1].chat_calls[-1]
        assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
        assert "reasoning_effort" not in kwargs


def test_responses_sdk_params_effort():
    """Responses：reasoning:{effort}（Codex wire_api=responses 同款）。"""
    from deeparche.llm.adapter import ThinkingConfig

    with patch_sdk("responses"):
        a = make_adapter("responses", thinking=ThinkingConfig(enabled=True, effort="high"))
        a.chat([], None)
        assert FakeOpenAIClient.instances[-1].responses_calls[-1]["reasoning"] == {"effort": "high"}

    with patch_sdk("responses"):
        a = make_adapter("responses", thinking=ThinkingConfig(enabled=False, effort="high"))
        a.chat([], None)
        assert "reasoning" not in FakeOpenAIClient.instances[-1].responses_calls[-1]


def test_claude_sdk_params_and_fallback():
    """Claude：thinking block + budget_tokens；max_tokens 兜底 128000（Anthropic 必填）。"""
    from deeparche.llm.adapter import ThinkingConfig

    with patch_sdk("claude"):
        a = make_adapter("claude", thinking=ThinkingConfig(enabled=True, effort="high", budget_tokens=20000))
        a.chat([], None)
        kwargs = FakeAnthropicClient.instances[-1].messages_calls[-1]
        assert kwargs["thinking"] == {"type": "enabled", "budget_tokens": 20000}
        assert kwargs["max_tokens"] == 128000  # 未配置 max_output_tokens 时兜底（防深度思考截断）

    with patch_sdk("claude"):
        a = make_adapter("claude", thinking=ThinkingConfig(), max_output_tokens=8192)
        a.chat([], None)
        assert FakeAnthropicClient.instances[-1].messages_calls[-1]["max_tokens"] == 8192

    with patch_sdk("claude"):
        a = make_adapter("claude", thinking=ThinkingConfig(enabled=False))
        a.chat([], None)
        assert "thinking" not in FakeAnthropicClient.instances[-1].messages_calls[-1]


def test_max_output_tokens_none_omits():
    """默认 max_output_tokens=None → 不传（Kilo 默认：服务端模型默认值）。"""
    with patch_sdk("compatible"):
        a = make_adapter("compatible")
        a.chat([], None)
        assert "max_tokens" not in FakeOpenAIClient.instances[-1].chat_calls[-1]

    with patch_sdk("compatible"):
        a = make_adapter("compatible", max_output_tokens=8192)
        a.chat([], None)
        assert FakeOpenAIClient.instances[-1].chat_calls[-1]["max_tokens"] == 8192


def test_normalize_base_url():
    """base_url 按协议补全（/v1、/anthropic）；特殊 API 可禁用。"""
    from deeparche.llm.adapter import normalize_base_url

    assert normalize_base_url("https://api.xiaomimimo.com", "compatible") == "https://api.xiaomimimo.com/v1"
    assert normalize_base_url("https://api.xiaomimimo.com/v1", "compatible") == "https://api.xiaomimimo.com/v1"
    assert normalize_base_url("https://api.deepseek.com", "claude") == "https://api.deepseek.com/anthropic"
    assert normalize_base_url("https://api.anthropic.com", "claude") == "https://api.anthropic.com"  # 官方不补
    # 特殊 API 禁用补全
    assert normalize_base_url("https://custom.example.com/api", "compatible", append_suffix=False) == "https://custom.example.com/api"


def test_bootstrap_effort_validation():
    """装配校验：档位 ∈ 可用列表；None → 默认 high；非法 → ValueError。"""
    import tempfile
    from deeparche.orch.bootstrap import build_agent

    work = tempfile.mkdtemp(prefix="test_effort_")
    base = dict(api_key="sk-test", base_url="https://example.com/v1", model="mimo-v2.5-pro",
                work_dir=work)
    # None → 默认 high
    c = build_agent(**base)
    assert c.adapter.thinking.effort == "high"
    assert c.adapter.thinking.enabled is True
    # 显式档位
    c = build_agent(**base, thinking_effort="max")
    assert c.adapter.thinking.effort == "max"
    # 覆盖列表后校验
    c = build_agent(**base, thinking_effort="low", thinking_efforts=("low", "high"))
    assert c.adapter.thinking.effort == "low"
    # 非法档位（列表覆盖后不在其中）
    try:
        build_agent(**base, thinking_effort="max", thinking_efforts=("low", "high"))
        assert False, "应拒绝列表外档位"
    except ValueError as exc:
        assert "unknown thinking effort" in str(exc)
    # 禁用思考
    c = build_agent(**base, thinking=False)
    assert c.adapter.thinking.enabled is False


def test_context_window_model_limits():
    """上下文窗口（0.8.0 审计 B1）：能力表/显式配置；未收录不猜测（0 + 告警）。"""
    import tempfile
    import warnings
    from deeparche.orch.bootstrap import build_agent

    work = tempfile.mkdtemp(prefix="test_effort_")
    base = dict(api_key="sk-test", base_url="https://example.com/v1", work_dir=work)
    # MiMo 官方能力：context 1048576（能力表）
    c = build_agent(model="mimo-v2.5-pro", **base)
    assert c.compaction.max_tokens == 1048576
    # 显式配置优先
    c = build_agent(model="mimo-v2.5-pro", context_window=32000, **base)
    assert c.compaction.max_tokens == 32000
    # 未收录模型 → 兜底 256k（2026-10-19 用户裁定：不再退化为 0——0 会让压缩
    # 判定整体暂停）+ 可见告警（提醒按真实模型配 context_window）
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        c = build_agent(model="custom-model", **base)
    assert c.compaction.max_tokens == 262144, "未收录 ⇒ 兜底 256k"
    assert any("未收录于能力表" in str(w.message) for w in caught), caught
    # 显式配置兜底（用户的正确做法）
    c = build_agent(model="custom-model", context_window=65536, **base)
    assert c.compaction.max_tokens == 65536


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"全部 {len(fns)} 项测试通过")
