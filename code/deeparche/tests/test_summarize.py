#!/usr/bin/env python3
"""批 S3：压缩摘要迁入通道 C（SystemModelSummarizer）测试 —— 2026-09-24。

覆盖（S3 任务书口径）：
1. **单源**：Mock invoke JSON `{"summary": …}` → 压缩结果含纯摘要正文 +
   摘要文本（与现格式一致）；请求为单条 user 消息（模板渲染——无第二套拼装）
2. **失败 → fail-closed**：JSON 不合契约 → summary_failed，不修改上下文
3. **默认开可用性**：未配 `[model_calls.summarize].provider` → 回退主会话供应商
   （装配期 overrides——与 title 同口径）；`enabled = false` → 零请求（fail-closed）
4. **自定义 Summarizer 注入仍生效**（协议不破——平台可测性）
5. **摘要提示词**：智能体级 `initial_prompt` 进"额外要求"层；
   显式 `update_summary_prompt` 覆盖初始值；模板缺 `{guidance}` 时可见告警
   （冲突可见——不静默丢弃）；全局 `[prompts].summary_prompt` 已删除
6. **输入边界**：零泄漏（凭证不进 prompt）+ 总长度上限（超限保留最近部分）
7. **平台注入点**：`build_agent(summarizer=…)` 生效；缺省 = LLMSummarizer（不变）
8. **成本独立行**：summarize calls ≥ 1（与 title 同口径——不并入主会话）

运行：python tests/test_summarize.py
"""

import contextlib
import os
import sys
import tempfile
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.compaction import (  # noqa: E402
    SUMMARY_SYSTEM_PROMPT,
    CompactionPolicy,
    Summarizer,
)
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.product.orch.model_calls import (  # noqa: E402
    SystemModelCallService,
    SystemModelSummarizer,
    render_fold_turns,
)
from deeparche.product.orch.model_calls.spec import (  # noqa: E402
    SUMMARIZE_PROMPT,
    SUMMARIZE_PROMPT_INJECTED,
)
from deeparche.product.orch.model_calls.summarizer import (  # noqa: E402
    INPUT_MAX_CHARS,
    TRUNCATED_NOTE,
)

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

_SUMMARIZE_ON = PROVIDERS_TOML + """
[model_calls.summarize]
enabled = true
provider = "fake"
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

    def __init__(self, text: str = "", exc: Exception | None = None,
                 sink: list | None = None):
        self._text = text
        self._exc = exc
        self._sink = sink if sink is not None else []

    def chat(self, messages, tools=None, capabilities=None, format=None):
        self._sink.append(messages)
        if self._exc is not None:
            raise self._exc
        return self._text, None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        """0.44.4 CMP-2B：侧调用走流式（同一假文本）。"""
        self._sink.append(messages)
        if self._exc is not None:
            raise self._exc
        if self._text:
            yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _fake_adapter(text: str = "", *, exc: Exception | None = None):
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    sink: list = []
    providers_mod.build_adapter = lambda **k: _FakeAdapter(text, exc, sink)
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield sink
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


@contextlib.contextmanager
def _isolated_user_config():
    """单源：`_test_bootstrap.scoped_user_config`（前缀仅诊断）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="s3_home_"):
        yield


def _workdir(toml_text: str = _SUMMARIZE_ON) -> Path:
    work = Path(tempfile.mkdtemp(prefix="s3_")).resolve()
    write_config(work, "deeparche.toml", toml_text, encoding="utf-8")
    return work


def _turn(role: str, text: str) -> Turn:
    return Turn(role=role, parts=[Part(type="text", text=text)])


def _long_turns() -> list[Turn]:
    """长历史（同 test_compaction 夹具——用户小消息 pinned、助手轮可折叠）。"""
    turns = []
    for i in range(30):
        turns.append(_turn("user", f"用户问题 {i}（这是一段较长的问题描述）" * 3))
        turns.append(_turn("assistant", f"助手回答 {i}" + "内容" * 80))
    return turns


def _policy(summarizer) -> CompactionPolicy:
    policy = CompactionPolicy(max_tokens=4096, tail_tokens=800,
                              summarizer=summarizer)
    policy.api_input = 4000            # 单轨：真实 input 越 hard（3276）
    return policy


def _text_of(result: list[Turn]) -> str:
    return "\n".join(t.text or "" for t in result)


# ============================================================
# 1. 单源：JSON 摘要经通道 C → 纯摘要正文（typed 标记）
# ============================================================

def test_json_summary_flows_through_channel_c():
    work = _workdir()
    with _isolated_user_config(), _fake_adapter('{"summary": "要点摘要A"}') as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None, "长历史应触发压缩"
        text = _text_of(result)
        assert "要点摘要A" in text, "模型摘要应进入摘要 turn"
        assert "<compaction-summary" not in text, "摘要不得包 XML 标签"
        assert "Summary of earlier conversation" not in text, "不得加英文引导句"
        assert "Earlier conversation compacted" not in text, "非机械折叠路径"
        # 请求单源：单条 user 消息 = 通道 C 模板渲染（JSON 契约 + 折叠轮次）
        prompt = sink[-1][-1]["content"]
        assert '"summary"' in prompt, prompt[:200]
        assert '{"summary": "…"}' in prompt, prompt[:400]
        assert "[GOAL]" in prompt and "[TODO]" in prompt, prompt[:400]
        assert "不是 goal/todo 工具" in prompt, prompt[:400]
        assert SUMMARY_SYSTEM_PROMPT.strip() in prompt, \
            "产品隔离式 prompt 必须复用 core 标签契约"
        assert "[Assistant]" in prompt and "助手回答 0" in prompt, prompt[:400]
        # 成本独立行（与 title 同口径——不并入主会话）
        lines = svc.cost_lines()
        assert lines["summarize"]["calls"] == 1, lines
        assert lines["summarize"]["policy"] == "independent_line", lines
    print("✅ JSON 摘要经通道 C（纯摘要正文 + typed 标记）+ 独立成本行")


def test_product_summary_prompt_contract():
    """0.43：产品摘要模板复用 core 标签契约，不维护第二份标签列表。"""
    core = SUMMARY_SYSTEM_PROMPT.strip()
    required = (
        "[GOAL]", "[TODO]", "[用户要求]", "[约束]", "[事实]", "[决策]",
        "[变更]", "[文件]", "[命令]", "[错误]", "[已执行]", "[执行失败]",
        "[未执行]", "[推测]", "[建议]", "[未验证]", "[风险]", "[下一步]",
        "[等待决定]", "[需要信息]", "[偏离]", "[经验]",
    )
    for prompt in (SUMMARIZE_PROMPT, SUMMARIZE_PROMPT_INJECTED):
        assert prompt.startswith(core), "产品模板必须以 core 标签契约为前缀"
        for tag in required:
            assert prompt.count(tag) == core.count(tag), \
                f"{tag} 出现次数漂移（产品不得维护第二份标签列表）"
        assert '{{"summary": "…"}}' in prompt, "产品模板缺少 JSON 契约"
    assert "{guidance}" in SUMMARIZE_PROMPT
    assert "{guidance}" in SUMMARIZE_PROMPT_INJECTED
    assert "{turns}" in SUMMARIZE_PROMPT
    assert "{turns}" not in SUMMARIZE_PROMPT_INJECTED
    print("✅ 产品摘要模板复用 core 标签契约（无第二份标签列表）")


def test_product_summary_prompt_guidance_and_json_contract():
    """0.43：产品模板保留 {guidance} 注入层与 JSON 输出契约。"""
    injected = SUMMARIZE_PROMPT_INJECTED.format(guidance="额外要求XYZ")
    assert "额外要求XYZ" in injected
    assert '{"summary": "…"}' in injected
    assert "{guidance}" not in injected
    assert "{turns}" not in SUMMARIZE_PROMPT_INJECTED
    isolated = SUMMARIZE_PROMPT.format(
        guidance="额外要求ABC", turns="TURNS-MARKER")
    assert "额外要求ABC" in isolated
    assert "TURNS-MARKER" in isolated
    assert '{"summary": "…"}' in isolated
    print("✅ 产品摘要模板（guidance 注入 + JSON 契约 + 隔离式 turns）")


# ============================================================
# 2. JSON 失败 → fail-closed（不抛死）
# ============================================================

def test_injected_summary_reuses_session_prefix():
    """D1（P2-a）：摘要请求复用**会话真前缀**——前缀字节不变 ⇒ 缓存命中。

    修 B1：旧路径把折叠区间渲染成**全新文本** ⇒ 供应商前缀缓存**零命中**
    ⇒ 长会话百万级未命中账单。注入式请求 = 会话 system+tools+消息
    （**逐字节不变**）+ 追加一条 user 指令 ⇒ 折叠内容落在已缓存前缀里。
    依据：deepseek-harness `summarizer.ts:25-31` + codex `compact.rs`。
    """
    work = _workdir()
    with _isolated_user_config(), _fake_adapter('{"summary": "要点B"}') as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        # 会话真前缀（与主会话请求逐字节相同的 messages + tools）
        prefix_msgs = [
            {"role": "system", "content": "SYS-稳定前缀"},
            {"role": "user", "content": "用户问题"},
            {"role": "assistant", "content": "助手回答"},
        ]
        tools = [{"type": "function",
                  "function": {"name": "t", "description": "d",
                               "parameters": {"type": "object",
                                              "properties": {}}}}]
        out = summ.summarize([{"role": "user", "content": "折叠区内容"}],
                             session={"messages": prefix_msgs, "tools": tools})
        assert out == "要点B", out
        sent = sink[-1]
        # ① 前缀**逐字节不变**（缓存命中的前提）
        assert sent[:len(prefix_msgs)] == prefix_msgs, \
            f"会话前缀必须逐字节不变: {sent[:len(prefix_msgs)]}"
        # ② 唯一新增 = 最后一条 user 指令
        assert len(sent) == len(prefix_msgs) + 1, sent
        assert sent[-1]["role"] == "user", sent[-1]
        assert '"summary"' in sent[-1]["content"], sent[-1][:200]
        assert '{"summary": "…"}' in sent[-1]["content"], sent[-1][:400]
        assert "[GOAL]" in sent[-1]["content"] and "[TODO]" in sent[-1]["content"], \
            sent[-1][:400]
        assert "不是 goal/todo 工具" in sent[-1]["content"], sent[-1][:400]
        assert SUMMARY_SYSTEM_PROMPT.strip() in sent[-1]["content"], \
            "产品注入式 prompt 必须复用 core 标签契约"
        # ③ 指令**不含**折叠区渲染文本（模型看真实对话，不看渲染块）
        assert "[Assistant]" not in sent[-1]["content"], sent[-1][:300]
        assert "折叠区内容" not in sent[-1]["content"], sent[-1][:300]
    print("✅ 注入式摘要复用会话真前缀（字节不变 ⇒ 缓存命中；修 B1）")


def test_g1_injected_prefix_source_guard():
    """G1 **真前缀**（源码级守卫）：摘要请求必须复用会话前缀。

    红证：把 `session_prefixed` 置 False / 注入分支改回"单条 user" ⇒ 红。
    """
    from pathlib import Path

    import deeparche.product.orch.model_calls.service as svc_mod
    from deeparche.product.orch.model_calls.spec import default_specs

    specs = default_specs()
    assert specs["summarize"].session_prefixed is True, \
        "summarize 必须声明**注入式**（复用会话前缀——修 B1）"
    src = Path(svc_mod.__file__).read_text(encoding="utf-8")
    assert 'session["messages"]' in src, "请求必须取会话前缀消息"
    assert "messages, tools=tools" in src, \
        "请求必须携带工具面（真前缀的一部分）"
    assert "no_response_timeout_s=runtime.no_response_timeout_s" in src, \
        "侧调用必须使用统一的无响应 inactivity 阈值"
    print("✅ G1 真前缀（源码级：注入式声明 + 取会话前缀 + 带工具面）")


def test_injected_vs_isolated_request_size():
    """D9 成本对照（B1 的量化证据）：注入式 vs 隔离式的**未命中规模**。

    隔离式：折叠区间经 `render_fold_turns` 渲染成**全新文本** ⇒ 该文本对
    供应商是从未见过的输入 ⇒ **全部未命中**。
    注入式：会话前缀（主会话已发过 ⇒ **可命中**）+ 追加指令 ⇒ 仅指令未命中。

    0.43：产品**有意复用** core 标签契约；取消动态部分 10×，采用明确预算：
    完整注入式 prompt < 隔离式，且 ≤ 800 tok。实际值由本测试输出记录。
    """
    from deeparche.core.token_estimate import estimate_tokens
    from deeparche.product.orch.model_calls.spec import SUMMARIZE_PROMPT_INJECTED
    from deeparche.product.orch.model_calls.summarizer import render_fold_turns

    fold = [{"role": "assistant", "content": "助手回答" * 200},
            {"role": "tool", "name": "t", "content": "工具结果" * 300},
            {"role": "assistant", "content": "再一段助手回答" * 200}]
    isolated = estimate_tokens(render_fold_turns(fold))
    injected = estimate_tokens(SUMMARIZE_PROMPT_INJECTED.format(guidance=""))
    assert injected < isolated, \
        f"注入式 prompt 必须小于隔离式: {injected} vs {isolated}"
    assert injected <= 800, f"注入式 prompt 超出 800 tok 预算: {injected}"
    ratio = isolated / injected
    print(f"✅ 成本基线：注入式 {injected} tok / 隔离式 {isolated} tok "
          f"= {ratio:.2f}×（≤800 tok）")


def test_json_failure_fail_closed():
    """JSON/契约失败 → summary_failed；不机械折叠、不改上下文。"""
    work = _workdir()
    turns = _long_turns()
    snapshot = [(t.event_id, t.text) for t in turns]
    with _isolated_user_config(), _fake_adapter("这不是 JSON 输出"), \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _policy(summ)
        result = policy.maybe_compact(turns)
        assert result is None, "摘要失败必须 fail-closed"
        assert policy.stuck_reason == "summary_failed", policy.stuck_reason
        assert policy.last_summary is None and policy.last_compaction == {}
        assert [(t.event_id, t.text) for t in turns] == snapshot
        assert any("model_calls.summarize" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
        assert svc.cost_lines()["summarize"]["calls"] == 1, "调用已发生"
    print("✅ JSON 失败 → summary_failed（无机械折叠/上下文不变）")


# ============================================================
# 3. 默认开可用性：provider 回退主会话；enabled=false → 零请求
# ============================================================

def test_provider_fallback_and_disabled():
    # 未配 [model_calls.summarize].provider → 装配期 overrides 回退主会话供应商
    work = _workdir(PROVIDERS_TOML)
    with _isolated_user_config(), _fake_adapter('{"summary": "要点摘要B"}'):
        svc = SystemModelCallService(str(work),
                                     overrides={"summarize": {"provider": "fake"}})
        summ = SystemModelSummarizer(str(work), service=svc)
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None and "要点摘要B" in _text_of(result), "回退主供应商应可用"
    # enabled = false → 不请求；摘要失败 → 不压缩（不再机械折叠）
    work2 = _workdir(_SUMMARIZE_ON.replace("enabled = true", "enabled = false"))
    with _isolated_user_config(), _fake_adapter('{"summary": "不应出现"}') as sink:
        svc2 = SystemModelCallService(str(work2))
        summ2 = SystemModelSummarizer(str(work2), service=svc2)
        policy2 = _policy(summ2)
        result2 = policy2.maybe_compact(_long_turns())
        assert result2 is None and policy2.stuck_reason == "summary_failed"
        assert sink == [], "关闭后零请求"
        assert "summarize" not in svc2.cost_lines(), svc2.cost_lines()
    print("✅ 默认开（回退主供应商）+ enabled=false 零请求（fail-closed）")


# ============================================================
# 4. 自定义 Summarizer 注入仍生效（协议不破）
# ============================================================

def test_custom_summarizer_protocol():
    seen: list = []

    class _Custom(Summarizer):
        def summarize(self, messages, instructions=""):
            seen.append((messages, instructions))
            return "自定义摘要文本"

    result = _policy(_Custom()).maybe_compact(_long_turns())
    assert result is not None
    text = _text_of(result)
    assert "自定义摘要文本" in text, "自定义摘要器应生效"
    assert "Earlier conversation compacted" not in text
    assert seen and seen[0][0], "Summarizer 协议应收到折叠轮次 dict 列表"
    print("✅ 自定义 Summarizer 注入仍生效（协议不破——平台可测性）")


# ============================================================
# 5. 摘要提示词（智能体级初始值 + 显式覆盖 + 冲突可见）
# ============================================================

def test_initial_prompt_and_explicit_priority():
    work = _workdir()
    with _isolated_user_config(), _fake_adapter('{"summary": "S"}') as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc,
                                     initial_prompt="初始要求XYZ")
        _policy(summ).maybe_compact(_long_turns())
        p1 = sink[-1][-1]["content"]
        assert "初始要求XYZ" in p1 and "额外要求" in p1, p1[:400]
        # 显式 update → 覆盖初始值（优先级显式 > 初始）
        summ.update_summary_prompt("显式要求ABC")
        _policy(summ).maybe_compact(_long_turns())
        p2 = sink[-1][-1]["content"]
        assert "显式要求ABC" in p2 and "初始要求XYZ" not in p2, p2[:400]
    print("✅ 摘要提示词（智能体级初始进附加层；显式覆盖初始）")


def test_guidance_placeholder_conflict_visible():
    toml_text = _SUMMARIZE_ON + 'prompt = "总结（不含 guidance 占位符）：{turns}"\n'
    work = _workdir(toml_text)
    with _isolated_user_config(), _fake_adapter('{"summary": "S"}'), \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc,
                                     initial_prompt="初始要求XYZ")
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None
        assert any("未含 {guidance}" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
    # prompt_file 同判（模板文件缺 {guidance} → 同样可见告警）
    work2 = _workdir(PROVIDERS_TOML + "\n[model_calls.summarize]\n"
                     'enabled = true\nprovider = "fake"\n'
                     'prompt_file = "sum_prompt.md"\n')
    (work2 / "sum_prompt.md").write_text("总结（无占位符）：{turns}", encoding="utf-8")
    with _isolated_user_config(), _fake_adapter('{"summary": "S"}'), \
            warnings.catch_warnings(record=True) as caught2:
        warnings.simplefilter("always")
        svc2 = SystemModelCallService(str(work2))
        summ2 = SystemModelSummarizer(str(work2), service=svc2,
                                      initial_prompt="初始要求XYZ")
        assert _policy(summ2).maybe_compact(_long_turns()) is not None
        assert any("未含 {guidance}" in str(w.message) for w in caught2), \
            [str(w.message) for w in caught2]
    print("✅ 配置模板缺 {guidance} → 可见告警（inline/prompt_file——不静默丢弃）")


# ============================================================
# 6. 输入边界：零泄漏 + 总长度上限
# ============================================================

def test_input_boundary_no_secret_and_cap():
    work = _workdir()
    with _isolated_user_config(), _fake_adapter('{"summary": "S"}') as sink:
        os.environ["MC_FAKE_KEY"] = "sk-LEAK-CANARY-999"   # 凭证（不得进 prompt）
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        _policy(summ).maybe_compact(_long_turns())
        prompt = sink[-1][-1]["content"]
        assert "sk-LEAK-CANARY-999" not in prompt, "凭证不得进入摘要 prompt"
    # 总上限：超限保留最近部分（前置省略标记）
    big = [{"role": "user", "content": "A" * 2000} for _ in range(200)]
    big.append({"role": "user", "content": "TAIL-MARKER" + "B" * 2000})
    text = render_fold_turns(big)
    assert len(text) <= INPUT_MAX_CHARS + len(TRUNCATED_NOTE), len(text)
    assert text.startswith(TRUNCATED_NOTE), "超限应有省略标记"
    assert "TAIL-MARKER" in text, "超限应保留最近部分（与保留尾部语义一致）"
    print("✅ 输入边界（零泄漏 + 总上限保留最近部分）")


# ============================================================
# 7. 平台注入点：build_agent(summarizer=…) / 缺省 LLMSummarizer 不变
# ============================================================

def test_build_agent_summarizer_injection():
    from deeparche.core.compaction import LLMSummarizer
    from deeparche.orch.bootstrap import build_agent

    class _Custom(Summarizer):
        def summarize(self, messages, instructions=""):
            return "x"

    work = tempfile.mkdtemp(prefix="s3_asm_")
    with _isolated_user_config():
        custom = _Custom()
        c1 = build_agent(api_key="k", base_url="https://x", model="m",
                         work_dir=work, register_tools=lambda r: None,
                         summarizer=custom)
        assert c1.compaction.summarizer is custom, "注入的摘要器应生效"
        c2 = build_agent(api_key="k", base_url="https://x", model="m",
                         work_dir=work, register_tools=lambda r: None)
        assert isinstance(c2.compaction.summarizer, LLMSummarizer), \
            "缺省仍为平台 LLMSummarizer（平台行为不变）"
    print("✅ 平台注入点（build_agent summarizer=…；缺省 LLMSummarizer 不变）")


def test_tagged_summary_body_preserved_by_channel_c():
    """0.43：标签化摘要正文经通道 C 进入压缩标记后不得被剥掉。"""
    work = _workdir()
    with _isolated_user_config(), _fake_adapter(
            '{"summary": "[GOAL] 目标\\n[下一步] 继续"}'):
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None
        text = _text_of(result)
        assert "[GOAL] 目标" in text, text[-400:]
        assert "[下一步] 继续" in text, text[-400:]
    print("✅ 标签化摘要正文经通道 C 保留（不被压缩标记剥掉）")


def test_build_messages_readonly_snapshot():
    """mark_sent=False 不得推进 sent ID 集合（压缩前缀只读取证）。"""
    from deeparche.core.context import ContextManager
    c = ContextManager("SYS")
    c.add_user("u1")
    c.build_messages()
    before = set(c.sent_ids)
    c.add_user("u2")
    snap = c.build_messages(mark_sent=False)
    assert c.sent_ids == before, "只读快照推进了发送水位"
    assert snap[-1]["role"] == "user" and snap[-1]["content"] == "u2"
    c.build_messages()
    assert c.sent_ids == {t.event_id for t in c.turns if t.event_id}
    print("✅ build_messages 只读快照（sent IDs 不变）")
# ============================================================
# 8. 无响应 inactivity（CMP-2B）：timer reset / abort / 无后台
# ============================================================

def test_no_response_error_aborts_and_closes():
    """no_response error → NoResponseTimeout；事件源 close，无后台继续。"""
    from deeparche.core.compaction import (
        NoResponseTimeout,
        collect_stream,
    )
    from deeparche.core.types import StreamEvent

    processed: list[str] = []
    closed: list[bool] = []

    def _events():
        try:
            yield StreamEvent(type="text", delta="partial")
            processed.append("partial")
            yield StreamEvent(type="error", delta="ReadTimeout",
                              extra={"no_response": True})
            processed.append("after-error")
            yield StreamEvent(type="text", delta="should-not-run")
        finally:
            closed.append(True)

    try:
        collect_stream(_events())
    except NoResponseTimeout:
        pass
    else:
        raise AssertionError("no_response error 必须 abort")
    assert processed == ["partial"], f"abort 后不得继续处理: {processed}"
    assert closed == [True], "abort 必须关闭事件源（无后台继续）"
    print("✅ no_response error → abort + close（无后台回调）")


def test_no_response_transport_reset_and_abort():
    """真实 SDK + 本地 SSE：read timeout 按每次数据块重置；无数据则中止。"""
    import json
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from deeparche.core.compaction import NoResponseTimeout, collect_stream
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
    from deeparche.llm.client import LLMClient

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if getattr(self.server, "stall_headers", False):
                time.sleep(10.0)  # 连接挂起（首包前无任何响应）
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError):
                return
            try:
                for delay, text in self.server.spec:
                    if delay:
                        time.sleep(delay)
                    chunk = {
                        "id": "c", "object": "chat.completion.chunk",
                        "created": 0, "model": "m",
                        "choices": [{"index": 0,
                                     "delta": {"content": text},
                                     "finish_reason": None}],
                    }
                    self.wfile.write(
                        f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.flush()
                done = {
                    "id": "c", "object": "chat.completion.chunk",
                    "created": 0, "model": "m",
                    "choices": [{"index": 0, "delta": {},
                                 "finish_reason": "stop"}],
                }
                self.wfile.write(f"data: {json.dumps(done)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError):
                pass

        def log_message(self, *args):
            pass

    def _run(spec, timeout_s, *, stall_headers=False):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        server.spec = spec
        server.stall_headers = stall_headers
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            adapter = ProtocolAdapter(
                protocol="compatible",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                api_key="k", model="m", append_suffix=False,
                thinking=ThinkingConfig(enabled=False),
                timeout=5.0, max_retries=0)
            client = LLMClient(adapter, read_timeout=5, max_retries=0)
            # 预热 SDK（本地构造 ≈1s；不得计入请求的 inactivity 窗口）
            adapter._sdk()
            started = time.monotonic()
            try:
                result = collect_stream(
                    client.stream([{"role": "user", "content": "hi"}],
                                  no_response_timeout_s=timeout_s))
                return result, time.monotonic() - started
            finally:
                sdk = client.adapter._client
                if sdk is not None:
                    sdk.close()
                client.adapter._client = None
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    # ① 每块间隔 < timeout，但总时长 > timeout —— 不得被总 wall-clock 截断
    (content, _calls, _usage, _reasoning, finish), elapsed = _run(
        [(0.12, "a"), (0.12, "b"), (0.12, "c"), (0.12, "d"), (0.12, "e")],
        0.4)
    assert content == "abcde" and finish == "stop", (content, finish)
    assert elapsed > 0.4, f"总时长应超过阈值（证明不是总时长截断）: {elapsed}"

    # ② 首块后长时间无数据 —— read timeout 中止（真实 SDK/httpx）
    started = time.monotonic()
    try:
        _run([(0.05, "a"), (10.0, "b")], 0.5)
    except NoResponseTimeout:
        pass
    else:
        raise AssertionError("连续无数据必须 abort")
    elapsed = time.monotonic() - started
    # 若 read timeout 失效，会等到 10s 的迟到块；阈值附近 abort ⇒ 远小于该值。
    # 上限放宽到 8s 以吸收并行 L1 的调度抖动（仍能证明没有等迟到数据）。
    assert elapsed < 8.0, f"abort 未在阈值附近（疑似等到迟到数据）: {elapsed}"

    # ③ 连接挂起（首包/响应头前无任何数据）——同样在阈值处中止
    started = time.monotonic()
    try:
        _run([(0.0, "a")], 0.5, stall_headers=True)
    except NoResponseTimeout:
        pass
    else:
        raise AssertionError("连接挂起必须 abort")
    elapsed = time.monotonic() - started
    assert elapsed < 8.0, f"连接挂起 abort 过晚（疑似等到 10s）: {elapsed}"
    print("✅ 真实 SDK/httpx：read timeout 按数据块重置；无数据/连接挂起 abort")


def test_summary_no_response_fail_closed():
    """摘要无响应 → summary_failed；无成本行/结果事件，上下文不变。"""
    from deeparche.core.compaction import NoResponseTimeout

    work = _workdir()
    turns = _long_turns()
    snapshot = [(t.event_id, t.text) for t in turns]
    with _isolated_user_config(), _fake_adapter(
            exc=NoResponseTimeout("mock 180s 无数据")), \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _policy(summ)
        result = policy.maybe_compact(turns)
        assert result is None, "无响应必须 fail-closed"
        assert policy.stuck_reason == "summary_failed", policy.stuck_reason
        assert policy.last_summary is None and policy.last_compaction == {}
        assert [(t.event_id, t.text) for t in turns] == snapshot
        assert "summarize" not in svc.cost_lines(), svc.cost_lines()
        assert any("调用失败" in str(w.message) or "无响应" in str(w.message)
                   for w in caught), [str(w.message) for w in caught]
    print("✅ 摘要无响应 → summary_failed（无成本/结果事件；上下文不变）")


if __name__ == "__main__":
    tests = [
        test_json_summary_flows_through_channel_c,
        test_product_summary_prompt_contract,
        test_product_summary_prompt_guidance_and_json_contract,
        test_injected_summary_reuses_session_prefix,
        test_g1_injected_prefix_source_guard,
        test_injected_vs_isolated_request_size,
        test_json_failure_fail_closed,
        test_provider_fallback_and_disabled,
        test_custom_summarizer_protocol,
        test_initial_prompt_and_explicit_priority,
        test_guidance_placeholder_conflict_visible,
        test_input_boundary_no_secret_and_cap,
        test_build_agent_summarizer_injection,
        test_tagged_summary_body_preserved_by_channel_c,
        test_build_messages_readonly_snapshot,
        test_no_response_error_aborts_and_closes,
        test_no_response_transport_reset_and_abort,
        test_summary_no_response_fail_closed,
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
        print(f"\nsummarize 测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\nsummarize 测试全部通过 ✅（{len(tests)} 项）")
