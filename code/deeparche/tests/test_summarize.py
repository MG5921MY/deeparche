#!/usr/bin/env python3
"""批 S3：压缩摘要迁入通道 C（SystemModelSummarizer）测试 —— 2026-09-24。

PLAN-000428 C1（2026-12-12）：摘要改为**隔离请求 + text 输出契约**。
本文件覆盖：

1. **单源**：Mock text（Markdown 摘要）→ 压缩结果含摘要正文 + 摘要文本；
   请求为单条 user 消息（无主会话 system/tools/session 前缀）
2. **text 契约**：非 JSON 的 Markdown 被接受；不 parse JSON、无 JSON fallback
3. **hard invalid → fail-closed**：空/纯空白/toolCall/异常终止 → summary_failed，
   不修改上下文；hard 失败只调用一次（不向同一目标重复请求）
3b. **soft 结构 → 接受**：缺段/额外段/顺序/标题偏差保留原文，不自动补段
4. **默认开可用性**：未配 `[model_calls.summarize].provider` → 回退主会话供应商
   （装配期 overrides——与 title 同口径）；`enabled = false` → 零请求（fail-closed）
5. **自定义 Summarizer 注入仍生效**（协议不破——平台可测性）
6. **摘要提示词**：智能体级 `initial_prompt` 进"额外要求"层；
   显式 `update_summary_prompt` 覆盖初始值；模板缺 `{guidance}` 时可见告警
   （冲突可见——不静默丢弃）；全局 `[prompts].summary_prompt` 已删除
7. **输入边界**：零泄漏（凭证不进 prompt）+ 总长度上限（超限保留最近部分）
8. **平台注入点**：`build_agent(summarizer=…)` 生效；缺省 = LLMSummarizer（不变）
9. **成本独立行**：summarize calls ≥ 1（与 title 同口径——不并入主会话）
10. **手动/自动统一**：两条路径都是隔离请求（tools=[]、无 session 前缀），
    不产生"未提供会话前缀"告警
11. **无响应 inactivity**（CMP-2B）：timer reset / abort / 无后台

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
    COMPACTION_KIND,
    SCHEMA_STATUS_EXACT,
    SCHEMA_STATUS_SOFT_FALLBACK,
    SUMMARY_BUDGET_MARKER,
    SUMMARY_PREVIOUS_FLAG,
    SUMMARY_SYSTEM_PROMPT,
    SUMMARY_TEXT_MAX_CHARS,
    SUMMARY_TOOL_RESULT_MAX_CHARS,
    CompactionPolicy,
    Summarizer,
    SummaryResult,
    validate_summary_output,
)
from deeparche.core.token_estimate import estimate_tokens  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402
from deeparche.product.orch.model_calls import (  # noqa: E402
    SystemModelCallService,
    SystemModelSummarizer,
    render_fold_turns,
)
from deeparche.product.orch.model_calls.spec import (  # noqa: E402
    SUMMARIZE_PROMPT,
    SUMMARY_SYSTEM_PROMPT_PRODUCT,
    SUMMARY_USER_PROMPT,
    default_specs,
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


class _Sink(list):
    """请求日志（兼容既有 `sink[-1]`/`sink == []`；`.tools` 记录工具面）。"""

    def __init__(self):
        super().__init__()
        self.tools: list = []
        self.stream_kwargs: list[dict] = []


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
                 sink: _Sink | None = None, *,
                 usage: Usage | None = None, finish: str = "stop",
                 events: list[dict] | None = None):
        self._text = text
        self._exc = exc
        self._sink = sink if sink is not None else _Sink()
        self._usage = usage
        self._finish = finish
        self._events = events

    def chat(self, messages, tools=None, capabilities=None, format=None):
        self._sink.append(messages)
        self._sink.tools.append(tools)
        if self._exc is not None:
            raise self._exc
        return self._text, None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        """0.44.4 CMP-2B：侧调用走流式（同一假文本）。"""
        self._sink.append(messages)
        self._sink.tools.append(tools)
        self._sink.stream_kwargs.append(dict(kwargs))
        if self._exc is not None:
            raise self._exc
        if self._events is not None:
            for ev in self._events:
                yield ev
            return
        if self._text:
            yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": self._usage,
               "finish_reason": self._finish}


@contextlib.contextmanager
def _fake_adapter(text: str = "", *, exc: Exception | None = None):
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    sink = _Sink()
    providers_mod.build_adapter = lambda **k: _FakeAdapter(text, exc, sink)
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield sink
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


@contextlib.contextmanager
def _matrix_adapter(**kwargs):
    """C4：参数化 fake adapter（文本/usage/finish/events），记录流 kwargs。"""
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    sink = _Sink()
    providers_mod.build_adapter = lambda **k: _FakeAdapter(sink=sink, **kwargs)
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield sink
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


@contextlib.contextmanager
def _partial_error_adapter():
    """先产出 partial 文本再报传输错误（验证不续写/不拼接 partial）。"""
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    sink = _Sink()

    class _Partial(_FakeAdapter):
        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            self._sink.append(messages)
            self._sink.tools.append(tools)
            self._sink.stream_kwargs.append(dict(kwargs))
            yield {"type": "text", "delta": "PARTIAL-不应进入摘要"}
            yield {"type": "error", "delta": "Stream error: boom"}

    providers_mod.build_adapter = lambda **k: _Partial(sink=sink)
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield sink
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


@contextlib.contextmanager
def _capturing_adapter(text: str = ""):
    """捕获通道 C 传给 `build_adapter` 的 kwarg（输出预算断言）。"""
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    captured: dict = {}

    def _build(**kwargs):
        captured.update(kwargs)
        return _FakeAdapter(text)

    providers_mod.build_adapter = _build
    os.environ["MC_FAKE_KEY"] = "k"
    try:
        yield captured
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("MC_FAKE_KEY", None)


@contextlib.contextmanager
def _scripted_adapter(events: list[dict]):
    """按脚本产出流事件（C3：toolCall/unknown/length/reasoning-only）。"""
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    sink = _Sink()

    class _Scripted(_FakeAdapter):
        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            self._sink.append(messages)
            self._sink.tools.append(tools)
            self._sink.stream_kwargs.append(dict(kwargs))
            for ev in events:
                yield ev

    providers_mod.build_adapter = lambda **k: _Scripted(sink=sink)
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


def _policy(summarizer, **kwargs) -> CompactionPolicy:
    policy = CompactionPolicy(max_tokens=4096, tail_tokens=800,
                              summarizer=summarizer, **kwargs)
    policy.api_input = 4000            # 单轨：真实 input 越 hard（3276）
    return policy


def _matrix_policy(summarizer, **kwargs) -> CompactionPolicy:
    """C4 矩阵策略：不预置 api_input（各状态显式设置）。"""
    kwargs.setdefault("max_tokens", 4096)
    kwargs.setdefault("tail_turns", 2)
    kwargs.setdefault("pinned_user_policy", "none")
    return CompactionPolicy(summarizer=summarizer, **kwargs)


class _CountingSummarizer(Summarizer):
    """确定性摘要桩：记录调用次数与输入；fail=True 表示语义失败。"""

    def __init__(self, text: str | None = None, *, fail: bool = False):
        self.calls = 0
        self.messages: list[dict] = []
        self._text = _summary8() if text is None else text
        self._fail = fail

    def summarize(self, messages, instructions="", **kwargs):
        self.calls += 1
        self.messages = list(messages)
        if self._fail:
            return None
        check = validate_summary_output(self._text, finish_reason="stop")
        assert check.text is not None
        return SummaryResult(check.text, str(check.schema_status))


def _snapshot(turns: list[Turn]) -> list[tuple]:
    return [(t.event_id, t.role, t.kind, t.text) for t in turns]


def _has_marker(turns: list[Turn]) -> bool:
    return any(t.kind == COMPACTION_KIND for t in turns)


def _request_shape_turns() -> list[Turn]:
    marker = Turn(role="user", kind=COMPACTION_KIND, parts=[
        Part(type="text", text="OLD-SUMMARY-A 旧目标/旧约束")])
    early = _turn(
        "user",
        "EARLY-GOAL 保留目标；[约束] 必须保留；路径 src/a.py；"
        "命令 pytest -q；错误 E123；决策 D1")
    assistant = Turn(role="assistant", parts=[
        Part(type="text", text="ASSISTANT-FINAL 最终文本"),
        Part(type="reasoning", text="REASON-MUST-NOT-ENTER",
             thinking_signature="SIG-MUST-NOT-ENTER"),
        Part(type="tool_call", tool_call_id="c1", tool_name="fake_read",
             tool_arguments={"path": "src/a.py"}),
        Part(type="tool_call", tool_call_id="c2", tool_name="shell",
             tool_arguments={"command": "pytest -q"}),
    ])
    tool = Turn(role="tool", parts=[
        Part(type="tool_result", tool_call_id="c1", tool_name="fake_read",
             tool_result="RESULT-ONE fake_read fact"),
        Part(type="tool_result", tool_call_id="c2", tool_name="shell",
             tool_result="ERROR-CANARY: permission denied"),
    ])
    media = Turn(role="user", parts=[
        Part(type="media", media_base64="BASE64-CANARY" + "A" * 50000,
             media_path="media/x.png", mime_type="image/png")])
    middle = _turn("user", "MIDDLE 内容")
    middle_a = _turn("assistant", "MIDDLE 回答")
    tail_u = _turn("user", "TAIL-MARKER 最近尾巴")
    tail_a = _turn("assistant", "TAIL-ANSWER 最近回答")
    return [marker, early, assistant, tool, media, middle, middle_a,
            tail_u, tail_a]


def _assert_failed_summary(*, name: str, adapter_kwargs: dict,
                           turns: list[Turn], work: Path,
                           expect_cost: int = 1) -> None:
    snap = _snapshot(turns)
    with _isolated_user_config(), _matrix_adapter(**adapter_kwargs) as sink, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _matrix_policy(summ)
        policy.api_input = 4000
        assert policy.maybe_compact(turns) is None, name
        assert policy.stuck_reason == "summary_failed", (name, policy.stuck_reason)
        assert policy.last_summary is None and policy.last_compaction == {}, name
        assert _snapshot(turns) == snap, name
        assert not _has_marker(turns), name
        assert len(sink) == 1, f"{name}: 语义失败不得重复请求"
        calls = svc.cost_lines().get("summarize", {}).get("calls", 0)
        assert calls == expect_cost, (name, calls)


def _assert_accepted_summary(*, name: str, adapter_kwargs: dict,
                             turns: list[Turn], work: Path,
                             expected_text: str,
                             expect_tools_empty: bool = False,
                             expected_schema_status: str | None = None) -> None:
    """soft/exact 接受：摘要正文保留、上下文换代、单次请求。"""
    snap = _snapshot(turns)
    with _isolated_user_config(), _matrix_adapter(**adapter_kwargs) as sink, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _matrix_policy(summ)
        policy.api_input = 4000
        result = policy.maybe_compact(turns)
        assert result is not None, name
        assert policy.last_summary == expected_text.strip(), name
        assert policy.last_compaction.get("summary") == expected_text.strip(), name
        marker = next(t for t in result if t.kind == COMPACTION_KIND)
        assert marker.schema_status == policy.last_compaction.get(
            "schema_status"), name
        if expected_schema_status is not None:
            assert policy.last_compaction.get("schema_status") == \
                expected_schema_status, (name, policy.last_compaction)
        assert _snapshot(turns) == snap, name
        assert len(sink) == 1, f"{name}: 不得重复请求"
        calls = svc.cost_lines().get("summarize", {}).get("calls", 0)
        assert calls == 1, (name, calls)
        if expect_tools_empty:
            assert sink.tools[-1] == [], f"{name}: 摘要请求必须 tools=[]"


def _text_of(result: list[Turn]) -> str:
    return "\n".join(t.text or "" for t in result)


def _summary8(*, goal: str = "完成 PLAN-000428 C3",
              next_step: str = "验证摘要输出") -> str:
    """C3 checkpoint 契约：8 段 heading + 标签条目（成功路径固定夹具）。"""
    return (
        f"## Goal\n- [GOAL] {goal}\n"
        "## Constraints & Preferences\n- [约束] 质量优先；不设 4K 固定上限\n"
        "## Completed Work\n- [已执行] 摘要请求已隔离\n"
        f"## Current State\n- [下一步] {next_step}\n"
        "## Blockers\n- (none)\n"
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n"
        "## Pending User Asks\n- (none)\n"
        "## Critical Context & Files\n"
        "- [文件] code/deeparche/core/compaction.py\n"
    )


_MARKDOWN_SUMMARY = _summary8()


# ============================================================
# 1. 单源：text 摘要经通道 C → 纯摘要正文（typed 标记）
# ============================================================

def test_text_summary_flows_through_channel_c():
    work = _workdir()
    with _isolated_user_config(), _fake_adapter(_MARKDOWN_SUMMARY) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None, "长历史应触发压缩"
        text = _text_of(result)
        assert "[GOAL] 完成 PLAN-000428 C3" in text, "模型摘要应进入摘要 turn"
        assert "<compaction-summary" not in text, "摘要不得包 XML 标签"
        assert "Summary of earlier conversation" not in text, "不得加英文引导句"
        assert "Earlier conversation compacted" not in text, "非机械折叠路径"
        # 请求单源：固定 [system, user] 两条——system = 平台摘要协议/边界，
        # user = 模板渲染（text 契约 + 折叠轮次）；tools=[]。
        sent = sink[-1]
        assert len(sent) == 2, sent
        assert sent[0]["role"] == "system", sent
        assert sent[1]["role"] == "user", sent
        assert SUMMARY_SYSTEM_PROMPT.strip() in sent[0]["content"], sent[0]
        prompt = sent[1]["content"]
        assert '{"summary"' not in prompt, prompt[:200]
        assert '**只输出 JSON**' not in prompt, prompt[:400]
        assert "[Assistant]" in prompt and "助手回答 0" in prompt, prompt[:400]
        # 隔离：system 只有平台固定协议；无主会话 system/tools
        assert sink.tools[-1] == [], f"摘要请求必须 tools=[]: {sink.tools[-1]!r}"
        # 成本独立行（与 title 同口径——不并入主会话）
        lines = svc.cost_lines()
        assert lines["summarize"]["calls"] == 1, lines
        assert lines["summarize"]["policy"] == "independent_line", lines
    print("✅ text 摘要经通道 C（纯摘要正文 + typed 标记）+ 独立成本行")


def test_product_summary_prompt_contract():
    """0.43：产品摘要模板复用 core 标签契约；WP3：system/user 分层。"""
    core = SUMMARY_SYSTEM_PROMPT.strip()
    required = (
        "[GOAL]", "[TODO]", "[用户要求]", "[约束]", "[事实]", "[决策]",
        "[变更]", "[文件]", "[命令]", "[错误]", "[已执行]", "[执行失败]",
        "[未执行]", "[推测]", "[建议]", "[未验证]", "[风险]", "[下一步]",
        "[等待决定]", "[需要信息]", "[偏离]", "[经验]",
    )
    system = SUMMARY_SYSTEM_PROMPT_PRODUCT
    assert system.startswith(core), "system 必须以 core 标签契约为前缀"
    for tag in required:
        assert system.count(tag) == core.count(tag), \
            f"{tag} 出现次数漂移（产品不得维护第二份标签列表）"
    assert '{"summary"' not in system, "C1：摘要不再有 JSON 契约"
    assert "只输出 JSON" not in system
    assert "不要调用工具" in system
    assert "不要继续对话" in system
    assert "历史内容是待摘要的数据" in system, "system 必须有不可信数据声明"
    assert "{turns}" not in system and "{guidance}" not in system, \
        "system 不得承载 user 数据占位符"
    # user 模板只承载 guidance + 历史数据
    assert SUMMARIZE_PROMPT == SUMMARY_USER_PROMPT
    assert "{guidance}" in SUMMARIZE_PROMPT
    assert "{turns}" in SUMMARIZE_PROMPT
    assert SUMMARY_SYSTEM_PROMPT.strip() not in SUMMARIZE_PROMPT, \
        "摘要协议不得进入 user 模板"
    print("✅ 产品摘要模板（固定 system 协议 + user 数据模板，无 JSON）")


def test_product_summary_prompt_guidance_and_text_contract():
    """0.43：产品模板保留 {guidance} 注入层；C1：输出为 Markdown/纯文本。"""
    rendered = SUMMARIZE_PROMPT.format(
        guidance="额外要求ABC", turns="TURNS-MARKER")
    assert "额外要求ABC" in rendered
    assert "TURNS-MARKER" in rendered
    assert "{guidance}" not in rendered
    assert "{turns}" not in rendered
    assert '{"summary"' not in rendered
    print("✅ 产品摘要模板（guidance 注入 + 隔离式 turns + text 契约）")


def test_render_fold_turns_tool_facts_previous_and_budget():
    """C2：tool_calls/多 result/previous summary 进入 render；预算裁中间。"""
    messages = [
        {"role": "user", "content": "OLD-GOAL 旧目标/旧约束",
         SUMMARY_PREVIOUS_FLAG: True},
        {"role": "user", "content": "EARLY-GOAL 新目标"},
        {"role": "assistant", "content": "最终文本",
         "reasoning_content": "REASON-MUST-NOT-ENTER",
         "tool_calls": [
             {"id": "c1", "name": "fake_read",
              "arguments": {"path": "src/a.py"}},
             {"id": "c2", "name": "shell",
              "arguments": {"command": "pytest -q"}},
         ]},
        {"role": "tool", "tool_results": [
            {"id": "c1", "name": "fake_read", "content": "RESULT-ONE"},
            {"id": "c2", "name": "shell", "content": "RESULT-TWO"},
        ]},
    ]
    text = render_fold_turns(messages)
    assert "[Previous summary]" in text and "OLD-GOAL" in text, text
    assert "最终文本" in text
    assert "fake_read" in text and "src/a.py" in text and "c1" in text, text
    assert "shell" in text and "pytest -q" in text and "c2" in text, text
    assert "RESULT-ONE" in text and "RESULT-TWO" in text, text
    assert "REASON-MUST-NOT-ENTER" not in text, text
    # 预算：首尾保留，中间显式省略（不按固定字符截断“只留最近部分”）。
    big = [{"role": "user", "content": "OLD-GOAL 必须保留",
            SUMMARY_PREVIOUS_FLAG: True}]
    big.append({"role": "user", "content": "EARLY-GOAL 必须保留"})
    big.extend({"role": "user", "content": "A" * 3000} for _ in range(50))
    big.append({"role": "user", "content": "TAIL-MARKER 最近状态"})
    budgeted = render_fold_turns(big, max_tokens=900)
    assert "OLD-GOAL" in budgeted and "EARLY-GOAL" in budgeted, budgeted
    assert "TAIL-MARKER" in budgeted, budgeted
    assert SUMMARY_BUDGET_MARKER.split("{count}")[0] in budgeted, budgeted
    print("✅ render：tool_calls/多结果/旧摘要进入；预算裁中间保留首尾")


def test_summarize_input_budget_from_model_context():
    """C2：输入预算由目标模型 context_window/max_output_tokens 推导。"""
    work = _workdir(_SUMMARIZE_ON + """
[models."fake-model"]
context_window = 4096
max_output_tokens = 1024
""")
    with _isolated_user_config():
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        assert summ._input_budget() == 4096 - 1024 - 1024, summ._input_budget()
        explicit = SystemModelSummarizer(str(work), service=svc,
                                         max_input_tokens=777)
        assert explicit._input_budget() == 777
    print("✅ 摘要输入预算 = context_window - max_output_tokens - 安全余量")


# ============================================================
# 2. 隔离请求：session 参数被忽略；tools=[]；text 失败 → fail-closed
# ============================================================

def test_summarize_ignores_session_prefix():
    """C1：即使调用方传 session，摘要仍为隔离请求（不发送前缀/tools）。"""
    work = _workdir()
    with _isolated_user_config(), _fake_adapter(_summary8()) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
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
        assert out is not None and out.text == _summary8().strip(), out
        assert out.schema_status == SCHEMA_STATUS_EXACT, out
        sent = sink[-1]
        assert len(sent) == 2, f"固定 system + user（不得携带会话前缀）: {sent}"
        assert sent[0]["role"] == "system", sent[0]
        assert sent[1]["role"] == "user", sent[1]
        assert SUMMARY_SYSTEM_PROMPT.strip() in sent[0]["content"], sent[0]
        assert "折叠区内容" in sent[1]["content"], sent[1][:300]
        assert "SYS-稳定前缀" not in sent[1]["content"], sent[1][:300]
        assert "助手回答" not in sent[1]["content"], sent[1][:300]
        assert sink.tools[-1] == [], f"不得暴露主会话工具: {sink.tools[-1]!r}"
    print("✅ 摘要忽略 session 前缀（system + user 两条 + tools=[]）")


def test_title_reviewer_request_shape_layered():
    """DEC-000153：title/reviewer 统一 [system, user]——策略在 system、数据在 user。"""
    toml = PROVIDERS_TOML + """
[model_calls.reviewer]
enabled = true
provider = "fake"

[model_calls.title]
provider = "fake"
"""
    work = _workdir(toml)
    with _isolated_user_config(), _matrix_adapter(
            text='{"decision": "allow", "reason": "只读"}') as sink:
        svc = SystemModelCallService(str(work))
        res = svc.invoke_detailed("reviewer", tool="t-review", args="A-ARGS",
                                  reason="R-REASON", risk="只读")
        assert res.ok, res
        sent = sink[-1]
        assert len(sent) == 2, sent
        assert sent[0]["role"] == "system" and sent[1]["role"] == "user", sent
        assert "只输出 JSON" in sent[0]["content"], sent[0]
        assert "工具: t-review" not in sent[0]["content"], sent[0]
        assert "工具: t-review" in sent[1]["content"], sent[1]
        assert sink.tools[-1] == [], sink.tools[-1]
    with _isolated_user_config(), _matrix_adapter(
            text='{"title": "标题"}') as sink2:
        svc2 = SystemModelCallService(str(work))
        res2 = svc2.invoke_detailed("title", first_user_message="FIRST-MSG",
                                    assistant_summary="SUMMARY-DATA")
        assert res2.ok, res2
        sent = sink2[-1]
        assert len(sent) == 2, sent
        assert sent[0]["role"] == "system" and sent[1]["role"] == "user", sent
        assert "标题" in sent[0]["content"], sent[0]
        assert "FIRST-MSG" not in sent[0]["content"], sent[0]
        assert "FIRST-MSG" in sent[1]["content"], sent[1]
        assert sink2.tools[-1] == [], sink2.tools[-1]
    print("✅ title/reviewer 请求形状（system=策略/契约，user=数据）")


def test_c1_isolated_text_contract_guard():
    """C1 源码/契约守卫：summarize 隔离 + text；title/reviewer JSON 不变。"""
    import deeparche.product.orch.model_calls.service as svc_mod
    import deeparche.product.orch.model_calls.spec as spec_mod

    specs = default_specs()
    sm = specs["summarize"]
    assert sm.session_prefixed is False, "C1：摘要不得复用会话前缀"
    assert sm.output_mode == "text", "C1：摘要为 text 输出"
    assert not sm.output_schema, "C1：text 模式不声明 JSON 必填键"
    assert sm.prompt_system == SUMMARY_SYSTEM_PROMPT_PRODUCT, \
        "DEC-000153：摘要内置 system 由 Spec 提供（prompt_system 可覆盖）"
    assert sm.prompt_user == SUMMARY_USER_PROMPT
    assert specs["reviewer"].output_mode == "json"
    assert specs["title"].output_mode == "json"
    assert specs["title"].output_schema.get("required") == ["title"]
    assert specs["reviewer"].prompt_system and specs["reviewer"].prompt_user, \
        "reviewer 默认必须 system + user 分层"
    assert specs["title"].prompt_system and specs["title"].prompt_user, \
        "title 默认必须 system + user 分层"
    spec_src = Path(spec_mod.__file__).read_text(encoding="utf-8")
    assert "SUMMARIZE_PROMPT_INJECTED" not in spec_src, \
        "旧注入式 JSON prompt 必须删除（零兼容）"
    svc_src = Path(svc_mod.__file__).read_text(encoding="utf-8")
    assert 'spec.output_mode == "text"' in svc_src, \
        "服务必须在 text 模式直接返回文本（不 parse JSON）"
    assert "parse_json_output" in svc_src, "json 模式仍走既有解析"
    print("✅ C1 契约守卫（summarize 隔离/text；title/reviewer JSON 不变）")


def test_custom_summarize_system_accepted_no_runtime_warning():
    """DEC-000153：prompt_system 显式覆盖被接受；默认不覆盖；无运行时告警。"""
    work = _workdir(_SUMMARIZE_ON +
                    'prompt_system = "自定义摘要协议：8 段 heading，顺序/非空"\n')
    with _isolated_user_config(), _fake_adapter(_summary8()) as sink, \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None
        sent = sink[-1]
        assert sent[0]["content"] == "自定义摘要协议：8 段 heading，顺序/非空", sent[0]
        assert "[Assistant]" in sent[1]["content"], sent[1][:300]
        # 覆盖 system 不新增启动/运行时 warning（只允许既有 guidance 告警）。
        assert not any("prompt_system" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
    # 默认不覆盖：未配置时必须仍为内置 8 段协议。
    work2 = _workdir()
    with _isolated_user_config(), _fake_adapter(_summary8()) as sink2:
        svc2 = SystemModelCallService(str(work2))
        summ2 = SystemModelSummarizer(str(work2), service=svc2)
        assert _policy(summ2).maybe_compact(_long_turns()) is not None
        assert sink2[-1][0]["content"] == SUMMARY_SYSTEM_PROMPT_PRODUCT
    print("✅ summarize prompt_system 可覆盖（默认不覆盖；无运行时 warning）")


def test_text_failure_fail_closed():
    """空/纯空白 text → summary_failed；不机械折叠、不改上下文、不重试。"""
    work = _workdir()
    turns = _long_turns()
    snapshot = [(t.event_id, t.text) for t in turns]
    with _isolated_user_config(), _fake_adapter("   ") as sink, \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _policy(summ)
        result = policy.maybe_compact(turns)
        assert result is None, "空摘要必须 fail-closed"
        assert policy.stuck_reason == "summary_failed", policy.stuck_reason
        assert policy.last_summary is None and policy.last_compaction == {}
        assert [(t.event_id, t.text) for t in turns] == snapshot
        assert len(sink) == 1, f"语义失败不得重复请求: {len(sink)}"
        assert any("model_calls.summarize" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
        assert svc.cost_lines()["summarize"]["calls"] == 1, "调用已发生"
    print("✅ 空 text → summary_failed（单次调用；上下文不变）")


def test_partial_output_discarded_no_stitch():
    """传输中途错误：partial 文本被丢弃，不做续写/拼接、不产生摘要。"""
    work = _workdir()
    turns = _long_turns()
    with _isolated_user_config(), _partial_error_adapter() as sink, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _policy(summ)
        assert policy.maybe_compact(turns) is None
        assert policy.stuck_reason == "summary_failed"
        assert len(sink) == 1, f"partial 失败不得重发: {len(sink)}"
        assert "summarize" not in svc.cost_lines(), svc.cost_lines()
        assert "PARTIAL" not in str(policy.last_summary or "")
    print("✅ partial 输出丢弃（不续写/不拼接；fail-closed）")


# ============================================================
# 2b. C3：输出预算（模型/上下文）与 8 段/toolCall/截断验证
# ============================================================

def test_output_budget_model_max_and_context():
    """C3：输出预算 = min(model_max_output, context - input - 余量)；不固定 4K。"""
    work = _workdir(_SUMMARIZE_ON + """
[models."fake-model"]
context_window = 65536
max_output_tokens = 16384
""")
    with _isolated_user_config(), _capturing_adapter(_summary8()) as captured:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        out = summ.summarize([{"role": "user", "content": "短输入"}])
        assert out is not None and out.text == _summary8().strip(), out
        assert out.schema_status == SCHEMA_STATUS_EXACT, out
        assert captured.get("max_output_tokens") == 16384, captured
        assert captured.get("max_output_tokens") > 4096, \
            "不得把 4096 当摘要输出硬上限"
    # 上下文放不下：不建请求、不截断摘要、fail-closed。
    work2 = _workdir(_SUMMARIZE_ON + """
[models."fake-model"]
context_window = 1024
max_output_tokens = 16384
""")
    with _isolated_user_config(), _capturing_adapter(_summary8()) as captured2, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        svc2 = SystemModelCallService(str(work2))
        summ2 = SystemModelSummarizer(str(work2), service=svc2)
        assert summ2.summarize([{"role": "user", "content": "短输入"}]) is None
        assert not captured2, f"上下文预算不足不得建立请求: {captured2}"
        assert "summarize" not in svc2.cost_lines(), svc2.cost_lines()
    print("✅ 输出预算按模型 max_output/context（>4K；不足 fail-closed）")


def test_output_contract_hard_soft_single_request():
    """C1：hard invalid 单次 fail-closed；结构偏差 soft 保留原文接受。"""
    good = _summary8()
    missing = good.replace("## Blockers\n- (none)\n", "")
    swapped = good.replace(
        "## Blockers\n- (none)\n"
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n",
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n"
        "## Blockers\n- (none)\n")
    extra = good + "## Extra\n- (none)\n"
    duplicated = good + "## Goal\n- [GOAL] duplicate\n"
    assert len({good, missing, swapped, extra, duplicated}) == 5

    def _text_events(text: str, finish: str = "stop") -> list[dict]:
        return [{"type": "text", "delta": text},
                {"type": "done", "usage": None, "finish_reason": finish}]

    hard_cases = [
        ("empty", _text_events("")),
        ("whitespace", _text_events("   \n\t ")),
        ("toolcall-text", _text_events(
            good + '\n<tool_call>{"name": "x"}</tool_call>\n')),
        ("toolcall-event", [
            {"type": "text", "delta": good},
            {"type": "tool_call_done",
             "tool_call": {"id": "c1", "name": "x", "arguments": {}}},
            {"type": "done", "usage": None, "finish_reason": "tool_calls"},
        ]),
        ("unknown-event", [
            {"type": "text", "delta": good},
            {"type": "mystery", "delta": "?"},
            {"type": "done", "usage": None, "finish_reason": "stop"},
        ]),
        ("reasoning-only", [
            {"type": "reasoning", "delta": "R"},
            {"type": "done", "usage": None, "finish_reason": "stop"},
        ]),
        ("finish-content-filter", _text_events(good, "content_filter")),
        ("finish-tool-calls", _text_events(good, "tool_calls")),
    ]
    for name, events in hard_cases:
        work = _workdir()
        turns = _long_turns()
        snapshot = [(t.event_id, t.text) for t in turns]
        with _isolated_user_config(), _scripted_adapter(events) as sink, \
                warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            svc = SystemModelCallService(str(work))
            summ = SystemModelSummarizer(str(work), service=svc)
            policy = _policy(summ)
            assert policy.maybe_compact(turns) is None, name
            assert policy.stuck_reason == "summary_failed", (name, policy.stuck_reason)
            assert policy.last_summary is None and policy.last_compaction == {}, name
            assert [(t.event_id, t.text) for t in turns] == snapshot, name
            assert len(sink) == 1, f"{name}: 语义失败不得重复请求 {len(sink)}"
            calls = svc.cost_lines().get("summarize", {}).get("calls", 0)
            assert calls == 1, (name, calls)

    soft_cases = [
        ("missing-heading", missing, missing),
        ("heading-order", swapped, swapped),
        ("extra-heading", extra, extra),
        ("duplicate-heading", duplicated, duplicated),
    ]
    for index, (name, text, expected) in enumerate(soft_cases):
        _assert_accepted_summary(
            name=name, adapter_kwargs={"text": text},
            turns=_long_turns(), work=_workdir(),
            expected_text=expected, expect_tools_empty=index == 0,
            expected_schema_status=SCHEMA_STATUS_SOFT_FALLBACK)
    for name, finish in (("length", "length"), ("max_tokens", "max_tokens")):
        _assert_accepted_summary(
            name=f"finish-{name}", adapter_kwargs={"text": good, "finish": finish},
            turns=_long_turns(), work=_workdir(), expected_text=good,
            expected_schema_status=SCHEMA_STATUS_EXACT)
    print("✅ 输出验证（hard invalid 单次 fail-closed；soft 保留原文接受）")


def test_long_summary_saved_without_truncation():
    """C3：>4K token 的真实摘要完整保存，无生成后截断。"""
    long = _summary8(goal="长" * 2500, next_step="态" * 2500)
    assert len(long) > 4096 and estimate_tokens(long) > 4096, \
        (len(long), estimate_tokens(long))
    work = _workdir()
    with _isolated_user_config(), _fake_adapter(long) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _policy(summ)
        result = policy.maybe_compact(_long_turns())
        assert result is not None, "长摘要应成功压缩"
        assert len(sink) == 1, len(sink)
        assert policy.last_summary == long.strip(), "摘要正文不得被截断"
        assert estimate_tokens(policy.last_summary) > 4096, \
            estimate_tokens(policy.last_summary)
        assert svc.cost_lines()["summarize"]["calls"] == 1
    print("✅ >4K token 摘要完整保存（无生成后截断）")


# ============================================================
# 3. 默认开可用性：provider 回退主会话；enabled=false → 零请求
# ============================================================

def test_provider_fallback_and_disabled():
    # 未配 [model_calls.summarize].provider → 装配期 overrides 回退主会话供应商
    work = _workdir(PROVIDERS_TOML)
    with _isolated_user_config(), _fake_adapter(
            _summary8(goal="要点摘要B")):
        svc = SystemModelCallService(str(work),
                                     overrides={"summarize": {"provider": "fake"}})
        summ = SystemModelSummarizer(str(work), service=svc)
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None and "要点摘要B" in _text_of(result), "回退主供应商应可用"
    # enabled = false → 不请求；摘要失败 → 不压缩（不再机械折叠）
    work2 = _workdir(_SUMMARIZE_ON.replace("enabled = true", "enabled = false"))
    with _isolated_user_config(), _fake_adapter("不应出现") as sink:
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
            return SummaryResult("自定义摘要文本",
                                 SCHEMA_STATUS_SOFT_FALLBACK)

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
    with _isolated_user_config(), _fake_adapter(_summary8()) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc,
                                     initial_prompt="初始要求XYZ")
        _policy(summ).maybe_compact(_long_turns())
        p1 = sink[-1][-1]["content"]
        assert "初始要求XYZ" in p1 and "额外要求" in p1, p1[:400]
        assert "初始要求XYZ" not in sink[-1][0]["content"], \
            "guidance 只能进 user 层，不得覆盖固定 system"
        # 显式 update → 覆盖初始值（优先级显式 > 初始）
        summ.update_summary_prompt("显式要求ABC")
        _policy(summ).maybe_compact(_long_turns())
        p2 = sink[-1][-1]["content"]
        assert "显式要求ABC" in p2 and "初始要求XYZ" not in p2, p2[:400]
    print("✅ 摘要提示词（智能体级初始进附加层；显式覆盖初始）")


def test_guidance_placeholder_conflict_visible():
    toml_text = _SUMMARIZE_ON + \
        'prompt_user = "总结（不含 guidance 占位符）：{turns}"\n'
    work = _workdir(toml_text)
    with _isolated_user_config(), _fake_adapter(_summary8()), \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc,
                                     initial_prompt="初始要求XYZ")
        result = _policy(summ).maybe_compact(_long_turns())
        assert result is not None
        assert any("未含 {guidance}" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
    # prompt_user_file 同判（模板文件缺 {guidance} → 同样可见告警）
    work2 = _workdir(PROVIDERS_TOML + "\n[model_calls.summarize]\n"
                     'enabled = true\nprovider = "fake"\n'
                     'prompt_user_file = "sum_prompt.md"\n')
    (work2 / "sum_prompt.md").write_text("总结（无占位符）：{turns}", encoding="utf-8")
    with _isolated_user_config(), _fake_adapter(_summary8()), \
            warnings.catch_warnings(record=True) as caught2:
        warnings.simplefilter("always")
        svc2 = SystemModelCallService(str(work2))
        summ2 = SystemModelSummarizer(str(work2), service=svc2,
                                      initial_prompt="初始要求XYZ")
        assert _policy(summ2).maybe_compact(_long_turns()) is not None
        assert any("未含 {guidance}" in str(w.message) for w in caught2), \
            [str(w.message) for w in caught2]
    print("✅ 配置模板缺 {guidance} → 可见告警（inline/prompt_user_file——不静默丢弃）")


# ============================================================
# 6. 输入边界：零泄漏 + 无固定字符上限 + 早期 Goal 保留
# ============================================================

def test_input_boundary_no_secret_and_early_goal():
    work = _workdir()
    with _isolated_user_config(), _fake_adapter(_summary8()) as sink:
        os.environ["MC_FAKE_KEY"] = "sk-LEAK-CANARY-999"   # 凭证（不得进 prompt）
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        _policy(summ).maybe_compact(_long_turns())
        prompt = sink[-1][-1]["content"]
        assert "sk-LEAK-CANARY-999" not in prompt, "凭证不得进入摘要 prompt"
    # C2：删除固定 100000 字符总上限——无预算时不裁；早期 Goal 与尾部都在。
    big = [{"role": "user", "content": "EARLY-GOAL 约束：必须保留早期目标"}]
    big.extend({"role": "user", "content": "A" * 2000} for _ in range(200))
    big.append({"role": "user", "content": "TAIL-MARKER" + "B" * 2000})
    text = render_fold_turns(big)
    assert "EARLY-GOAL" in text, "固定字符截断不得丢失早期 Goal/约束"
    assert "TAIL-MARKER" in text
    assert len(text) > 100_000, f"不应再有固定 100k 字符上限: {len(text)}"
    # 有 token 预算时：裁中间、保首尾（不是“只保留最近部分”）。
    budgeted = render_fold_turns(big, max_tokens=1200)
    assert "EARLY-GOAL" in budgeted, budgeted[:400]
    assert "TAIL-MARKER" in budgeted, budgeted[-400:]
    assert "上下文预算省略" in budgeted, budgeted
    print("✅ 输入边界（零泄漏 + 无固定字符上限 + 首尾 Goal/约束保留）")


# ============================================================
# 7. 手动/自动统一：两条路径都是隔离请求、无 prefix warning
# ============================================================

def test_auto_and_manual_share_isolated_request():
    work = _workdir()
    prefix = {
        "messages": [
            {"role": "system", "content": "SYS-不应出现"},
            {"role": "user", "content": "主会话前缀"},
        ],
        "tools": [{"type": "function",
                   "function": {"name": "x", "parameters": {
                       "type": "object", "properties": {}}}}],
    }
    with _isolated_user_config(), _fake_adapter(_MARKDOWN_SUMMARY) as sink, \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        # 自动：前缀提供者已绑定
        p_auto = _policy(summ, prefix_provider=lambda: prefix)
        assert p_auto.maybe_compact(_long_turns()) is not None
        sent_auto, tools_auto = sink[-1], sink.tools[-1]
        # 手动：compact_now（不绑定 prefix——与真实 /compact 同路径）
        p_manual = _policy(summ)
        assert p_manual.compact_now(_long_turns())[0] is not None
        sent_manual, tools_manual = sink[-1], sink.tools[-1]
        for sent, tools in ((sent_auto, tools_auto),
                            (sent_manual, tools_manual)):
            assert len(sent) == 2, sent
            assert sent[0]["role"] == "system" and sent[1]["role"] == "user", sent
            assert "SYS-不应出现" not in sent[0]["content"], sent[0][:300]
            assert "主会话前缀" not in sent[1]["content"], sent[1][:300]
            assert tools == [], f"摘要请求必须 tools=[]: {tools!r}"
            assert "[Assistant]" in sent[1]["content"]
        assert not any("未提供会话前缀" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
        assert p_auto.last_compaction["injected"] is False
        assert p_manual.last_compaction["injected"] is False
    print("✅ 手动/自动压缩统一（隔离请求；无 no-session prefix warning）")


# ============================================================
# 8. 平台注入点：build_agent(summarizer=…) / 缺省 LLMSummarizer 不变
# ============================================================

def test_build_agent_summarizer_injection():
    from deeparche.core.compaction import LLMSummarizer
    from deeparche.orch.bootstrap import build_agent

    class _Custom(Summarizer):
        def summarize(self, messages, instructions=""):
            return SummaryResult("x", SCHEMA_STATUS_SOFT_FALLBACK)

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
            _summary8(goal="目标", next_step="继续")):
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
# 9. 无响应 inactivity（CMP-2B）：timer reset / abort / 无后台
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


# ============================================================
# C4：mock 状态矩阵（PLAN-000428 C4 / OUT-000678）
# ============================================================

def test_c4_trigger_and_structure_matrix():
    # ① no_turns：轮次不足 2
    c = _CountingSummarizer()
    p = _matrix_policy(c)
    assert p.compact_now([_turn("user", "only")]) == (None, "no_turns")
    assert c.calls == 0

    # ② nothing_older：1 个完整回合 + T=2
    c = _CountingSummarizer()
    p = _matrix_policy(c, max_tokens=100000, tail_turns=2)
    out, why = p._compact([_turn("user", "u"), _turn("assistant", "a")],
                          force=True)
    assert out is None and why == "nothing_older", (out, why)
    assert c.calls == 0

    # ③ nothing_foldable：region 全是 pinned 用户消息
    #    （末条 assistant 已完成 ⇒ 整段历史都是已完成内容；连续 user 前缀
    #     属于已完成区，活动 S 为空——与 WP1 活动边界一致）
    c = _CountingSummarizer()
    p = _matrix_policy(c, max_tokens=100000, tail_turns=2,
                       pinned_user_policy="all")
    out, why = p._compact(
        [_turn("user", "u0"), _turn("user", "u1"), _turn("user", "u2"),
         _turn("user", "u3"), _turn("assistant", "a3")],
        force=True)
    assert out is None and why == "nothing_foldable", (out, why)
    assert c.calls == 0

    # ④ below_economy：自动路径可折叠量低于经济性下限
    c = _CountingSummarizer()
    p = _matrix_policy(c, max_tokens=100000, tail_turns=2,
                       economy_min_tokens=10 ** 9)
    out, why = p._compact(_long_turns(), force=False)
    assert out is None and why == "below_economy", (out, why)
    assert c.calls == 0

    # ⑤ auto hard：真实 usage 越 hard 自动压缩
    c = _CountingSummarizer()
    p = _matrix_policy(c)
    p.api_input = 3300                      # hard=3276，force=3686
    assert p.maybe_compact(_long_turns()) is not None
    assert c.calls == 1

    # ⑥ auto force：越 force 时跳过经济性
    c = _CountingSummarizer()
    p = _matrix_policy(c, economy_min_tokens=10 ** 9)
    p.api_input = 4000                      # >= force
    assert p.maybe_compact(_long_turns()) is not None
    assert c.calls == 1

    # ⑦ soft：只标记不压缩；回落到软阈值以下清标记
    c = _CountingSummarizer()
    p = _matrix_policy(c)
    p.api_input = 2500                      # soft=2048，hard=3276
    assert p.maybe_compact(_long_turns()) is None
    assert p.soft_exceeded is True
    assert c.calls == 0
    p.api_input = 1000
    assert p.maybe_compact(_long_turns()) is None
    assert p.soft_exceeded is False

    # ⑧ 无真实 usage：不决策（不猜估算）
    c = _CountingSummarizer()
    p = _matrix_policy(c)
    assert p.api_input is None
    assert p.maybe_compact(_long_turns()) is None
    assert c.calls == 0

    # ⑨ manual /compact：无 usage 也执行；force 跳过经济性
    c = _CountingSummarizer()
    p = _matrix_policy(c, economy_min_tokens=10 ** 9)
    out, why = p.compact_now(_long_turns())
    assert out is not None and why == "", (out, why)
    assert c.calls == 1

    # ⑩ 失败：上下文完全不变、无 compaction marker、只一次请求
    c = _CountingSummarizer(fail=True)
    turns = _long_turns()
    snap = _snapshot(turns)
    p = _matrix_policy(c)
    p.api_input = 4000
    assert p.maybe_compact(turns) is None
    assert p.stuck_reason == "summary_failed", p.stuck_reason
    assert p.last_summary is None and p.last_compaction == {}
    assert _snapshot(turns) == snap
    assert not _has_marker(turns)
    assert c.calls == 1
    print("✅ C4 触发/结构矩阵（no_turns/nothing_older/nothing_foldable/"
          "below_economy/hard/force/soft/无 usage/manual/失败原子）")


def test_c4_request_shape_matrix():
    work = _workdir()
    turns = _request_shape_turns()
    prefix = {
        "messages": [
            {"role": "system", "content": "SYS-MAIN 主会话 system"},
            {"role": "user", "content": "PREFIX-USER 主会话前缀"},
        ],
        "tools": [{"type": "function",
                   "function": {"name": "main_tool", "parameters": {
                       "type": "object", "properties": {}}}}],
    }
    with _isolated_user_config(), _matrix_adapter(text=_summary8()) as sink, \
            warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        auto = _matrix_policy(summ, tail_turns=2)
        auto.prefix_provider = lambda: prefix
        auto.api_input = 4000
        assert auto.maybe_compact(turns) is not None
        auto_prompt = sink[-1][1]["content"]
        auto_system = sink[-1][0]["content"]
        auto_tools = sink.tools[-1]
        manual = _matrix_policy(summ, tail_turns=2)
        assert manual.compact_now(turns)[0] is not None
        manual_prompt = sink[-1][1]["content"]
        manual_system = sink[-1][0]["content"]
        manual_tools = sink.tools[-1]
    assert auto_prompt == manual_prompt, "手动/自动请求形状必须完全一致"
    assert auto_system == manual_system, "手动/自动 system 固定协议必须一致"
    assert auto_system == SUMMARY_SYSTEM_PROMPT_PRODUCT
    for sent, tools in ((sink[-2], auto_tools),
                        (sink[-1], manual_tools)):
        assert len(sent) == 2, sent
        assert sent[0]["role"] == "system" and sent[1]["role"] == "user", sent
        assert tools == [], f"摘要请求必须 tools=[]: {tools!r}"
    prompt = auto_prompt
    assert "EARLY-GOAL" in prompt and "[约束] 必须保留" in prompt
    assert "ASSISTANT-FINAL 最终文本" in prompt
    assert "[Tool call: fake_read (c1)]" in prompt and "src/a.py" in prompt
    assert "[Tool call: shell (c2)]" in prompt and "pytest -q" in prompt
    assert "[Tool: fake_read (c1)]" in prompt and "RESULT-ONE" in prompt
    assert "[Tool: shell (c2)]" in prompt and "ERROR-CANARY" in prompt
    assert "[Previous summary]" in prompt
    assert prompt.count("OLD-SUMMARY-A") == 1, "旧 marker 不得作为普通轮次重复进入"
    assert "[Attached image/png: media/x.png]" in prompt, prompt[:2000]
    assert "BASE64-CANARY" not in prompt, "media base64 不得进入摘要输入"
    assert "REASON-MUST-NOT-ENTER" not in prompt
    assert "SIG-MUST-NOT-ENTER" not in prompt
    assert "TAIL-MARKER" not in prompt and "TAIL-ANSWER" not in prompt
    assert "SYS-MAIN" not in prompt and "PREFIX-USER" not in prompt
    assert "main_tool" not in prompt
    assert not any("未提供会话前缀" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    assert auto.last_compaction["injected"] is False
    assert manual.last_compaction["injected"] is False
    assert svc.cost_lines()["summarize"]["calls"] == 2
    print("✅ C4 请求形状矩阵（tools=[]/无主 system/no-session/marker 过滤/"
          "previous summary/recent tail/media base64/手动自动一致）")


def test_c4_output_state_matrix():
    good = _summary8()
    missing_one = good.replace("## Blockers\n- (none)\n", "")
    missing_many = missing_one.replace("## Pending User Asks\n- (none)\n", "")
    swapped = good.replace(
        "## Blockers\n- (none)\n"
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n",
        "## Key Decisions\n- [决策] 采用 8 段 + 标签骨架\n"
        "## Blockers\n- (none)\n")
    extra = good + "## Extra\n- (none)\n"
    duplicated = good + "## Goal\n- [GOAL] duplicate\n"
    assert len({good, missing_one, missing_many, swapped, extra,
                duplicated}) == 6

    hard_cases = [
        ("empty", {"text": ""}),
        ("whitespace", {"text": "   \n\t "}),
        ("toolcall-text", {"text": good + '\n<tool_call>{"name": "x"}'
                                    "</tool_call>\n"}),
        ("toolcall-event", {"events": [
            {"type": "text", "delta": good},
            {"type": "tool_call_done",
             "tool_call": {"id": "c1", "name": "x", "arguments": {}}},
            {"type": "done", "usage": None, "finish_reason": "tool_calls"},
        ]}),
        ("unknown-event", {"events": [
            {"type": "text", "delta": good},
            {"type": "mystery", "delta": "?"},
            {"type": "done", "usage": None, "finish_reason": "stop"},
        ]}),
        ("reasoning-only", {"events": [
            {"type": "reasoning", "delta": "R"},
            {"type": "done", "usage": None, "finish_reason": "stop"},
        ]}),
        ("finish-content-filter", {"text": good, "finish": "content_filter"}),
        ("finish-tool-calls", {"text": good, "finish": "tool_calls"}),
    ]
    for name, kwargs in hard_cases:
        _assert_failed_summary(name=name, adapter_kwargs=kwargs,
                               turns=_long_turns(), work=_workdir(),
                               expect_cost=1)

    soft_cases = [
        ("missing-one", missing_one),
        ("missing-many", missing_many),
        ("heading-order", swapped),
        ("extra-heading", extra),
        ("duplicate-heading", duplicated),
    ]
    for name, text in soft_cases:
        _assert_accepted_summary(
            name=name, adapter_kwargs={"text": text},
            turns=_long_turns(), work=_workdir(), expected_text=text,
            expected_schema_status=SCHEMA_STATUS_SOFT_FALLBACK)

    for name, finish in (("length", "length"), ("max_tokens", "max_tokens")):
        _assert_accepted_summary(
            name=f"finish-{name}",
            adapter_kwargs={"text": good, "finish": finish},
            turns=_long_turns(), work=_workdir(), expected_text=good,
            expected_schema_status=SCHEMA_STATUS_EXACT)

    # partial：先 text 后 transport error；不续写/不拼接，不产生 cost 行
    _assert_failed_summary(
        name="partial-error",
        adapter_kwargs={"events": [
            {"type": "text", "delta": "PARTIAL-不应进入摘要"},
            {"type": "error", "delta": "Stream error: boom"},
        ]},
        turns=_long_turns(), work=_workdir(), expect_cost=0)

    # >4K 摘要完整保存（不生成后截断）
    long = _summary8(goal="长" * 2500, next_step="态" * 2500)
    assert estimate_tokens(long) > 4096
    work = _workdir()
    with _isolated_user_config(), _matrix_adapter(text=long) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _matrix_policy(summ)
        policy.api_input = 4000
        assert policy.maybe_compact(_long_turns()) is not None
        assert policy.last_summary == long.strip()
        assert estimate_tokens(policy.last_summary) > 4096
        assert len(sink) == 1
        assert svc.cost_lines()["summarize"]["calls"] == 1

    # 输出预算不足：不建立请求、不截断冒充成功
    work2 = _workdir(_SUMMARIZE_ON + """
[models."fake-model"]
context_window = 1024
max_output_tokens = 16384
""")
    with _isolated_user_config(), _capturing_adapter(_summary8()) as captured, \
            warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        svc2 = SystemModelCallService(str(work2))
        summ2 = SystemModelSummarizer(str(work2), service=svc2)
        assert summ2.summarize([{"role": "user", "content": "短输入"}]) is None
        assert not captured, f"上下文预算不足不得建请求: {captured}"
        assert "summarize" not in svc2.cost_lines()
    print("✅ C4 输出状态矩阵（hard fail；缺/顺序/额外/重复 soft 保留原文；"
          "length 接受；partial/输出预算/>4K 不截断）")


def test_c4_content_attention_matrix():
    turns = [
        _turn("user", "EARLY-GOAL 保留目标；[约束] 保留约束"),
        Turn(role="assistant", parts=[
            Part(type="tool_call", tool_call_id="c1", tool_name="shell",
                 tool_arguments={"command": "pytest -q"})]),
        Turn(role="tool", parts=[
            Part(type="tool_result", tool_call_id="c1", tool_name="shell",
                 tool_result="X" * 10000 + " ERROR-TAIL")]),
        _turn("user", "用户问题 1"), _turn("assistant", "回答 1"),
        _turn("user", "用户问题 2"), _turn("assistant", "回答 2"),
        _turn("user", "TAIL-MARKER"), _turn("assistant", "TAIL-ANSWER"),
    ]
    work = _workdir()
    with _isolated_user_config(), _matrix_adapter(text=_summary8()) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _matrix_policy(summ, tail_turns=2)
        policy.api_input = 4000
        assert policy.maybe_compact(turns) is not None
    prompt = sink[-1][1]["content"]
    assert "EARLY-GOAL" in prompt and "[约束] 保留约束" in prompt
    assert "pytest -q" in prompt and "src/a.py" not in prompt
    assert prompt.count("X") == SUMMARY_TOOL_RESULT_MAX_CHARS, \
        prompt.count("X")
    assert "X" * (SUMMARY_TOOL_RESULT_MAX_CHARS + 1) not in prompt
    assert "ERROR-TAIL" not in prompt, "截断后的工具结果尾部不应进入"
    assert SUMMARY_SYSTEM_PROMPT.strip() in sink[-1][0]["content"]
    assert "不是 todo 工具状态" in sink[-1][0]["content"]
    assert "不是 goal 工具状态" in sink[-1][0]["content"]
    assert SUMMARY_TEXT_MAX_CHARS >= SUMMARY_TOOL_RESULT_MAX_CHARS
    print("✅ C4 内容/注意力矩阵（工具事实/截断/Goal 约束路径命令错误决策/"
          "[TODO] 语义/模型模板）")


def test_c4_cost_retry_matrix():
    good = _summary8()
    usage = Usage(input_tokens=100, output_tokens=50, cache_read_tokens=20)

    # ① 单次成功 = 一次通道 C 调用 + 一次 usage；成本行字段正确
    work = _workdir()
    with _isolated_user_config(), \
            _matrix_adapter(text=good, usage=usage) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = summ.summarize([{"role": "user", "content": "输入"}])
        assert result is not None and result.text == good.strip(), result
        assert result.schema_status == SCHEMA_STATUS_EXACT, result
        assert len(sink) == 1
        line = svc.cost_lines()["summarize"]
        assert line["calls"] == 1, line
        assert line["policy"] == "independent_line", line
        assert line["input_tokens"] == 100, line
        assert line["output_tokens"] == 50, line
        assert line["cache_read_tokens"] == 20, line

    # ② transport 重试下发：默认 3 / 显式 0；timeout 为 inactivity 单源
    work = _workdir()
    with _isolated_user_config(), _matrix_adapter(text=good) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = summ.summarize([{"role": "user", "content": "输入"}])
        assert result is not None and result.text == good.strip(), result
        assert result.schema_status == SCHEMA_STATUS_EXACT, result
        kwargs = sink.stream_kwargs[-1]
        assert kwargs.get("max_retries") == 3, kwargs
        assert kwargs.get("timeout") == 180.0, kwargs
    with _isolated_user_config(), _matrix_adapter(text=good) as sink0:
        svc0 = SystemModelCallService(
            str(work), overrides={"summarize": {"max_retries": 0}})
        summ0 = SystemModelSummarizer(str(work), service=svc0)
        result = summ0.summarize(
            [{"role": "user", "content": "输入"}])
        assert result is not None and result.text == good.strip(), result
        assert result.schema_status == SCHEMA_STATUS_EXACT, result
        assert sink0.stream_kwargs[-1].get("max_retries") == 0, \
            sink0.stream_kwargs[-1]

    # ③ hard invalid 不重试：一次请求、一次调用（cost 行记录已发生）
    work = _workdir()
    with _isolated_user_config(), _matrix_adapter(
            text=_summary8()
            + '\n<tool_call>{"name": "x"}</tool_call>\n') as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        assert summ.summarize([{"role": "user", "content": "输入"}]) is None
        assert len(sink) == 1
        assert svc.cost_lines()["summarize"]["calls"] == 1

    # ③b 非 exact 结构 soft 接受：保留原文，同样只请求一次
    soft_text = _summary8().replace("## Blockers\n- (none)\n", "")
    work = _workdir()
    with _isolated_user_config(), \
            _matrix_adapter(text=soft_text) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        result = summ.summarize(
            [{"role": "user", "content": "输入"}])
        assert result is not None and result.text == soft_text.strip(), result
        assert result.schema_status == SCHEMA_STATUS_SOFT_FALLBACK, result
        assert len(sink) == 1
        assert svc.cost_lines()["summarize"]["calls"] == 1

    # ④ transport partial error 不续写/不拼接；无完成 = 无 cost 行
    work = _workdir()
    with _isolated_user_config(), _matrix_adapter(events=[
            {"type": "text", "delta": "PARTIAL"},
            {"type": "error", "delta": "Stream error: boom"},
    ]) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        assert summ.summarize([{"role": "user", "content": "输入"}]) is None
        assert len(sink) == 1
        assert "summarize" not in svc.cost_lines()
    print("✅ C4 成本/重试矩阵（一次成功一次 usage/成本行/max_retries 3 与 0/"
          "hard 失败单次/soft 单次/partial 不续写无 cost）")


def test_c4_media_url_data_url_not_leaked():
    """请求形状边界：media_url 的 data URL 也不得把 base64 送进摘要。

    当前 `_summary_media_marker` 直接取 `media_url` 作为占位；当
    `media_url` 是 `data:image/png;base64,...`（Part 契约允许的输入形式）
    时整段 base64 会进入摘要 prompt。该断言用于暴露该缺口；修复前本项失败。
    """
    data_url = "data:image/png;base64," + "DATAURL-CANARY" * 2000
    turns = [
        _turn("user", "EARLY-GOAL"),
        _turn("assistant", "早期回答"),
        Turn(role="user", parts=[
            Part(type="media", media_url=data_url, mime_type="image/png")]),
        _turn("assistant", "回答"),
        _turn("user", "TAIL-MARKER"), _turn("assistant", "TAIL-ANSWER"),
    ]
    work = _workdir()
    with _isolated_user_config(), _matrix_adapter(text=_summary8()) as sink:
        svc = SystemModelCallService(str(work))
        summ = SystemModelSummarizer(str(work), service=svc)
        policy = _matrix_policy(summ, tail_turns=1)
        assert policy.compact_now(turns)[0] is not None
    prompt = sink[-1][1]["content"]
    assert "[Attached image/png:" in prompt
    assert "DATAURL-CANARY" not in prompt, (
        "media_url 的 data URL base64 进入了摘要输入——"
        f"片段: {prompt[prompt.find('data:image'):][:160]!r}")
    assert "data:image/png;base64" not in prompt.lower()
    print("✅ media_url data URL 不泄漏 base64（占位只留 mime/path）")


if __name__ == "__main__":
    tests = [
        test_text_summary_flows_through_channel_c,
        test_product_summary_prompt_contract,
        test_product_summary_prompt_guidance_and_text_contract,
        test_summarize_ignores_session_prefix,
        test_title_reviewer_request_shape_layered,
        test_render_fold_turns_tool_facts_previous_and_budget,
        test_summarize_input_budget_from_model_context,
        test_c1_isolated_text_contract_guard,
        test_custom_summarize_system_accepted_no_runtime_warning,
        test_text_failure_fail_closed,
        test_partial_output_discarded_no_stitch,
        test_output_budget_model_max_and_context,
        test_output_contract_hard_soft_single_request,
        test_long_summary_saved_without_truncation,
        test_provider_fallback_and_disabled,
        test_custom_summarizer_protocol,
        test_initial_prompt_and_explicit_priority,
        test_guidance_placeholder_conflict_visible,
        test_input_boundary_no_secret_and_early_goal,
        test_auto_and_manual_share_isolated_request,
        test_build_agent_summarizer_injection,
        test_tagged_summary_body_preserved_by_channel_c,
        test_build_messages_readonly_snapshot,
        test_no_response_error_aborts_and_closes,
        test_no_response_transport_reset_and_abort,
        test_summary_no_response_fail_closed,
        test_c4_trigger_and_structure_matrix,
        test_c4_request_shape_matrix,
        test_c4_output_state_matrix,
        test_c4_content_attention_matrix,
        test_c4_cost_retry_matrix,
        test_c4_media_url_data_url_not_leaked,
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
