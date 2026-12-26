#!/usr/bin/env python3
"""批2 审批 reviewer 测试（2026-09-21）。

覆盖（用户定稿语义）：
1. rules allow/deny 不进 reviewer（仅未命中进入）；
2. `[approval].tool_confirmation=false` / `[model_calls.reviewer].enabled=false` → 链不变；
3. reviewer 开 + Mock 模型：allow/deny/ask 三决策（**强制 JSON**——围栏容忍）
   + 非 JSON/非法取值/乱码 → ask（fallback）；
4. 调用失败/超时 → ask + 可见警告（禁止默认 allow）；
5. 无凭证：enabled=true → ask + 可见警告（不静默）；
6. 配置非法 → 构造期 ValueError（fail-visible）；
7. 非工具：list_schemas 无 reviewer 泄漏；
8. 审计：allow/deny 落 audit.log（approver=reviewer）；ask 不落。

运行：python tests/test_approval_reviewer.py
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

from deeparche.core.permission import Resource  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.orch.approval import make_checker  # noqa: E402

PROVIDERS_TOML = """\
[agent]
provider = "fake"
model = "fake-model"

[providers.fake]
base_url = "https://fake.invalid/v1"
api_key = "${REV_FAKE_KEY}"
protocol = "compatible"
default_model = "fake-model"
"""

PERMS_RULES_ONLY = """\
[approval]
tool_confirmation = true

[permissions]
rules = [
  { action = "read", resource = "fs:**", effect = "allow" },
  { action = "shell_execute", resource = "cmd:forbidden*", effect = "deny" },
]
"""

PERMS_REVIEWER_OFF = """\
[approval]
tool_confirmation = true
"""

PERMS_APPROVAL_ON = """\
[approval]
tool_confirmation = true
"""

MODEL_CALLS_REVIEWER_ON = """\
[model_calls.reviewer]
enabled = true
provider = "fake"
"""

#: 全局 reviewer 提示词（用于区分"全局"与"agent/child 整表覆盖"）
MODEL_CALLS_GLOBAL = """\
[model_calls.reviewer]
enabled = true
provider = "fake"
prompt_user = "GLOBAL {tool}"
"""


def _shared_service(work: Path, table: dict):
    """当前作用域共享服务（0.50.0 Phase 2 closeout——agent/child 整表覆盖）。"""
    from deeparche.product.orch.model_calls import SystemModelCallService
    return SystemModelCallService(
        str(work), include_user=False, config_override=table,
        fallback_provider="fake", fallback_model="fake-model")


@contextlib.contextmanager
def _isolated_user_config():
    """单源：`_test_bootstrap.scoped_user_config`（前缀仅诊断）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="rev_home_"):
        yield


def _workdir(permissions_toml: str, model_calls_toml: str = "") -> Path:
    work = Path(tempfile.mkdtemp(prefix="rev_")).resolve()
    toml_text = PROVIDERS_TOML + (
        ("\n" + model_calls_toml) if model_calls_toml else "")
    write_config(work, "deeparche.toml", toml_text, encoding="utf-8")
    (work / ".deeparche").mkdir(exist_ok=True)
    (work / ".deeparche" / "permissions.toml").write_text(
        permissions_toml, encoding="utf-8")
    return work


class _FakeAdapter:
    """假协议适配器（chat() 返回脚本化文本——LLMClient.complete 契约）。"""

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

    def __init__(self, text: str = "allow", exc: Exception | None = None) -> None:
        self._text = text
        self._exc = exc
        #: 模型输入快照（0.50.0 Phase 2 closeout：验证 reviewer 跟随 agent
        #: `[model_calls]`——按提示词区分作用域）
        self.seen: list[str] = []

    def chat(self, messages, tools=None, capabilities=None, format=None):
        if self._exc is not None:
            raise self._exc
        self.seen.append(
            "\n".join(str(m.get("content", "")) for m in messages))
        return self._text, None, None, None, "stop"

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        if self._exc is not None:
            raise self._exc
        self.seen.append(
            "\n".join(str(m.get("content", "")) for m in messages))
        if self._text:
            yield {"type": "text", "delta": self._text}
        yield {"type": "done", "usage": None, "finish_reason": "stop"}


@contextlib.contextmanager
def _fake_adapter(text: str = "allow", *, exc: Exception | None = None,
                  key: str | None = "k"):
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    adapter = _FakeAdapter(text, exc)
    providers_mod.build_adapter = lambda **k: adapter
    old_key = os.environ.get("REV_FAKE_KEY")
    if key is None:
        os.environ.pop("REV_FAKE_KEY", None)
    else:
        os.environ["REV_FAKE_KEY"] = key
    try:
        yield adapter
    finally:
        providers_mod.build_adapter = real
        if old_key is None:
            os.environ.pop("REV_FAKE_KEY", None)
        else:
            os.environ["REV_FAKE_KEY"] = old_key


def test_rules_never_reach_reviewer():
    """rules allow/deny 短路——reviewer 只在未命中时被调用。"""
    calls: list[str] = []

    class _Stub:
        def decide(self, action, resources, *, base_reason=""):
            calls.append(action)
            return "allow", "stub"

    import deeparche.product.orch.reviewer as rev_mod
    real = rev_mod.ApprovalReviewer.from_config
    rev_mod.ApprovalReviewer.from_config = classmethod(
        lambda cls, *a, **k: _Stub())
    try:
        work = _workdir(PERMS_RULES_ONLY)
        with _isolated_user_config():
            checker = make_checker(str(work), include_user=False)
            d1, _ = checker("read", [Resource("fs", str(work / "a.txt"))])
            assert d1 == "allow", d1                      # 规则允许——不进
            d2, _ = checker("shell_execute", [Resource("cmd", "forbidden-x")])
            assert d2 == "deny", d2                       # 规则拒绝——不进
            assert calls == [], f"rules 命中不应进入 reviewer: {calls}"
            d3, _ = checker("some_tool", [Resource("tool", "x")])
            assert d3 == "allow" and calls == ["some_tool"], (d3, calls)
    finally:
        rev_mod.ApprovalReviewer.from_config = real
    print("✅ rules allow/deny 不进 reviewer（仅未命中进入）")


def test_reviewer_disabled_chain_unchanged():
    """审批关/reviewer 关 → 链与现语义一致（ask；reviewer 不构造）。"""
    from deeparche.product.orch.reviewer import ApprovalReviewer

    work = _workdir(PERMS_REVIEWER_OFF)
    with _isolated_user_config():
        assert ApprovalReviewer.from_config(str(work)) is None, \
            "reviewer 未配置 enabled → 不应构造"
        checker = make_checker(str(work), include_user=False)
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "ask" and "需要审批" in reason, (d, reason)

    work2 = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_REVIEWER_ON)
    with _isolated_user_config():
        assert ApprovalReviewer.from_config(str(work2), require_approval=False) \
            is None, "审批显式关闭 → reviewer 完全不介入"
    print("✅ 开关链不变（审批关/reviewer 关 → ask；不构造）")


def test_reviewer_decisions_mock():
    """Mock 模型三决策 + 歧义/乱码 → ask；审计落盘（归一为契约枚举 approve/deny）。"""
    # S1（2026-09-23）：通道 C **强制 JSON** —— Mock 返回 JSON（围栏/前后缀亦容忍）
    cases = [('{"decision": "allow"}', "allow"),
             ('{"decision": "deny", "reason": "危险"}', "deny"),
             ('{"decision": "ask"}', "ask"),
             ('```json\n{"decision": "allow", "reason": "fenced"}\n```', "allow"),
             ("我觉得 deny 也行", "ask"),            # 非 JSON → fallback ask
             ('{"decision": "maybe"}', "ask"),      # 非法取值 → fallback ask
             ("gibberish", "ask")]
    for text, expected in cases:
        work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_REVIEWER_ON)
        with _fake_adapter(text), _isolated_user_config():
            checker = make_checker(str(work), include_user=False)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                d, reason = checker("some_tool", [Resource("tool", "x")])
            assert d == expected, (text, d, reason)
            audit = work / ".deeparche" / "audit.log"
            if expected in ("allow", "deny"):
                assert audit.is_file(), f"{text}: allow/deny 应落审计"
                content = audit.read_text(encoding="utf-8")
                assert "reviewer" in content, content
                # T3-P1（2026-10-10）：审计落**契约枚举**——reviewer 的 checker
                # 返回值仍是 `allow`/`deny`（该词表是 checker 契约，不可改），
                # 但落审经 `normalize_decision` 归一（`allow` → `approve`），
                # 使 audit.log 的 decision 词表与统一契约单源（用户裁定）。
                audit_word = {"allow": "approve"}.get(expected, expected)
                assert audit_word in content, content
            else:
                assert not audit.exists(), f"{text}: ask 不应落审计"
    print("✅ Mock 三决策 + 歧义/乱码→ask + 审计（approve/deny 落；ask 不落）")


def test_reviewer_failure_and_no_key():
    """调用失败/超时 → ask + 警告；无凭证 → ask + 警告（禁止默认 allow）。"""
    for exc in (RuntimeError("boom"), TimeoutError("slow")):
        work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_REVIEWER_ON)
        with _fake_adapter('{"decision": "allow"}', exc=exc), \
                _isolated_user_config():
            checker = make_checker(str(work), include_user=False)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                d, reason = checker("some_tool", [Resource("tool", "x")])
            assert d == "ask", (exc, d)
            assert any("reviewer" in str(w.message) for w in caught), \
                [str(w.message) for w in caught]
            assert not (work / ".deeparche" / "audit.log").exists()

    work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_REVIEWER_ON)
    with _fake_adapter(key=None), _isolated_user_config():
        checker = make_checker(str(work), include_user=False)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "ask" and "不可用" in reason, (d, reason)
        assert any("不可用" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
    print("✅ 失败/超时/无凭证 → ask + 可见警告（永不默认放行）")


def test_reviewer_config_invalid_fail_visible():
    """配置非法 → 构造期 ValueError（fail-visible）。"""
    cases = [
        ("[model_calls.reviewer]\nenabled = true\n", "缺 provider"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "ghost"\n',
         "未知 provider"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'prompt_user = "{bad_field}"\n', "未知占位符"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'prompt_user = "x"\nprompt_user_file = "p.md"\n', "prompt_user 双源"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'prompt = "x"\n', "旧 prompt 键"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'fallback = "notalist"\n', "fallback 类型"),
        ('[model_calls.reviewer]\nenabled = true\nprovider = "fake"\n'
         'no_response_timeout_s = -1\n', "no_response_timeout_s"),
    ]
    for toml_text, label in cases:
        work = _workdir(PERMS_APPROVAL_ON, toml_text)
        with _isolated_user_config():
            try:
                make_checker(str(work), include_user=False)
                assert False, f"{label}: 应 fail-visible"
            except ValueError as exc:
                assert "reviewer" in str(exc) or "approval" in str(exc), exc
    print("✅ 配置非法 fail-visible（缺 provider/未知 id/占位符/双源/类型/超时）")


def test_legacy_approval_reviewer_rejected():
    """旧 `[approval.reviewer]` 已删除 → fail-visible（含迁移路径）。"""
    perms = ('[approval]\ntool_confirmation = true\n[approval.reviewer]\n'
             'enabled = true\nprovider = "fake"\n')
    work = _workdir(perms, MODEL_CALLS_REVIEWER_ON)
    with _isolated_user_config():
        try:
            make_checker(str(work), include_user=False)
            assert False, "旧 [approval.reviewer] 应 fail-visible"
        except ValueError as exc:
            assert "[approval.reviewer]" in str(exc), exc
            assert "[model_calls.reviewer]" in str(exc), exc
    print("✅ 旧 [approval.reviewer] fail-visible（迁移到 [model_calls.reviewer]）")


def test_reviewer_provider_inherited_from_session():
    """未配 provider ⇒ 继承**当前会话供应商**（T7）。

    修复前实测（`.tmp/probe_t7_reviewer_inherit.py`）：`make_checker` 构造
    reviewer 时**漏传继承源** ⇒ 配了 reviewer 模式又没写 `provider` 时，装配期
    **直接 SpecError**——而 `/approval mode reviewer` 的预检（用会话供应商）却通过并
    落盘 ⇒ "落盘成功却不可用"（下次装配即崩）。本用例同时锁两侧：
    **有继承源 ⇒ 可用**；**无继承源 ⇒ 装配期 fail-visible**（不静默放行）。
    """
    work = Path(tempfile.mkdtemp(prefix="rev_inherit_")).resolve()
    write_config(work, "deeparche.toml",
                 PROVIDERS_TOML + "\n[model_calls.reviewer]\nenabled = true\n")
    # 注意：`[model_calls.reviewer]` **故意不写 provider**（要继承会话供应商）
    write_config(work, "permissions.toml", "[approval]\ntool_confirmation = true\n")

    with _isolated_user_config(), _fake_adapter('{"decision": "allow"}'):
        checker = make_checker(str(work), include_user=False,
                               provider_getter=lambda: "fake")
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow" and "fake" in reason, (d, reason)
        # 无继承源 ⇒ 装配期可见失败（保持"配置非法/无源 ⇒ 构造期抛"的契约）
        try:
            make_checker(str(work), include_user=False)
            raise AssertionError("无继承源竟构造成功（应 fail-visible）")
        except ValueError as exc:
            assert "reviewer" in str(exc), exc
    print("✅ 未配 provider ⇒ 继承会话供应商（有源可用 · 无源装配期 fail-visible）")


def test_reviewer_receives_tool_risk_and_policy():
    """reviewer 的输入含**工具声明的风险行** + 默认提示词含明确策略（2026-10-03）。

    用户实测：reviewer 模式下 `read ..`（只读·低危）被**拒绝**——因为
    reviewer 只拿到 工具名 + 参数摘要 + 系统原因，**无从判断"只读还是破坏性"**，
    于是按本能保守拒绝；而默认提示词本身也没有任何策略（只说"判断是否放行"）。
    本用例锁两侧：① 风险行（只读/写/网/执行 + 等级）进入模型输入；
    ② 默认提示词写明"低危只读 → allow、副作用 → ask、deny 仅限明确破坏性"。
    """
    work = Path(tempfile.mkdtemp(prefix="rev_risk_")).resolve()
    write_config(work, "deeparche.toml",
                 PROVIDERS_TOML + "\n[model_calls.reviewer]\nenabled = true\n")
    write_config(work, "permissions.toml", "[approval]\ntool_confirmation = true\n")

    seen: list[str] = []

    class _Recorder:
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

        def chat(self, messages, tools=None, capabilities=None, format=None):
            seen.append("\n".join(str(m.get("content", "")) for m in messages))
            return '{"decision": "allow", "reason": "只读访问"}', None, None, None, "stop"

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            seen.append("\n".join(str(m.get("content", "")) for m in messages))
            yield {"type": "text",
                   "delta": '{"decision": "allow", "reason": "只读访问"}'}
            yield {"type": "done", "usage": None, "finish_reason": "stop"}

    class _FakeTool:
        name = "read"
        read_only = True
        writes_local = False
        network_access = False
        executes_code = False
        risk_level = "low"

    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _Recorder()
    os.environ["REV_FAKE_KEY"] = "k"
    try:
        with _isolated_user_config():
            checker = make_checker(
                str(work), include_user=False, provider_getter=lambda: "fake",
                tool_getter=lambda name: _FakeTool())
            d, reason = checker("read", [Resource("fs", "../..")])
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("REV_FAKE_KEY", None)
    assert seen, "reviewer 未被调用（未命中规则的 ask 应交 reviewer）"
    prompt = seen[0]
    assert "风险: low | 只读" in prompt, f"风险行未进入模型输入：\n{prompt[:400]}"
    assert "allow" in prompt and "ask" in prompt and "deny" in prompt, prompt[:400]
    assert "只读" in prompt and "不确定" in prompt, "默认提示词应含策略与兜底"
    assert d == "allow", (d, reason)
    print("✅ reviewer 输入含风险行 + 默认策略（只读低危放行 · 副作用交用户 · deny 限明确破坏）")


def test_shared_service_follows_agent_model_calls():
    """0.50.0 Phase 2 closeout：reviewer 用共享服务 ⇒ 跟随 agent `[model_calls]`。

    覆盖 `/agent` 切换语义：同一 `SystemModelCallService` 的
    `config_override` 变化（切换只更新覆盖，不新建服务）——reviewer 的
    provider/model/prompt_user 逐次生效；`enabled=false` 立即不介入（ask）；
    重新启用后继续跟随（不重建 reviewer / 不新建第二服务）。
    """
    work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_GLOBAL)
    svc = _shared_service(work, {"reviewer": {
        "enabled": True, "provider": "fake", "prompt_user": "AGENT_A {tool}"}})
    with _isolated_user_config(), _fake_adapter('{"decision": "allow"}') as fake:
        checker = make_checker(str(work), include_user=False,
                               require_approval=True,
                               model_calls_service=svc)
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow" and "AGENT_A" in fake.seen[-1], (d, reason)
        assert "GLOBAL" not in fake.seen[-1], "agent 整表应覆盖全局"

        svc.set_config_override({"reviewer": {
            "enabled": True, "provider": "fake", "prompt_user": "AGENT_B {tool}"}})
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow" and "AGENT_B" in fake.seen[-1], (d, reason)

        n = len(fake.seen)
        svc.set_config_override({"reviewer": {
            "enabled": False, "provider": "fake", "prompt_user": "OFF {tool}"}})
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "ask", (d, reason)
        assert len(fake.seen) == n, "禁用后 reviewer 不得再被调用（不介入）"

        svc.set_config_override({"reviewer": {
            "enabled": True, "provider": "fake", "prompt_user": "AGENT_C {tool}"}})
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow" and "AGENT_C" in fake.seen[-1], (d, reason)
    print("✅ 共享服务：reviewer 跟随 agent `[model_calls]`（切换/禁用/重启）")


def test_shared_service_lazy_enable_after_switch():
    """初始禁用（不构造 reviewer）→ `/agent` 切换到启用 → reviewer 生效。"""
    work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_GLOBAL)
    svc = _shared_service(work, {"reviewer": {
        "enabled": False, "provider": "fake", "prompt_user": "OFF {tool}"}})
    with _isolated_user_config(), _fake_adapter('{"decision": "allow"}') as fake:
        checker = make_checker(str(work), include_user=False,
                               require_approval=True,
                               model_calls_service=svc)
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "ask" and not fake.seen, (d, reason)

        svc.set_config_override({"reviewer": {
            "enabled": True, "provider": "fake", "prompt_user": "LATE {tool}"}})
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow" and "LATE" in fake.seen[-1], (d, reason)
    print("✅ 共享服务：初始禁用 → 切换启用后 reviewer 懒构造并生效")


def test_legacy_path_does_not_follow_shared_service():
    """未传 service 的旧构造路径保持原行为：reviewer 自建服务读全局节。"""
    work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_GLOBAL)
    svc = _shared_service(work, {"reviewer": {
        "enabled": True, "provider": "fake", "prompt_user": "AGENT_A {tool}"}})
    with _isolated_user_config(), _fake_adapter('{"decision": "allow"}') as fake:
        checker = make_checker(str(work), include_user=False,
                               require_approval=True)
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow" and "GLOBAL" in fake.seen[-1], (d, reason)
        assert "AGENT_A" not in fake.seen[-1], "旧路径不得读取共享服务覆盖"
    print("✅ 旧路径行为不变：reviewer 自建服务（读全局节）")


def test_child_reviewer_uses_child_model_calls():
    """0.50.0 Phase 2 closeout：child reviewer 用**子** `[model_calls]`。

    走真实装配：`SubAgentManager._phase_build_child` → ProductSessionAssembler
    创建 child `SystemModelCallService` 并回填给 checker 的晚绑定盒；子
    reviewer 决策时读取子整表（与全局不同），不读父/全局，也不新建服务。
    """
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.orch.subagent import (
        SubAgentConfig,
        SubAgentDeps,
        SubAgentManager,
        SubAgentPolicy,
    )
    from deeparche.orch.scope import SessionScope
    from deeparche.product.orch.assembly import ProductSessionAssembler
    from deeparche.tests.support.subagent_fixture import child_approval_builder

    class _DummyLLM:
        class adapter:
            model = "fake-model"
            thinking = None
            max_output_tokens = None
        read_timeout = 120.0
        max_retries = 3

    work = _workdir(PERMS_APPROVAL_ON, MODEL_CALLS_GLOBAL)
    reg = ToolRegistry()
    loop = AgentLoop(llm=_DummyLLM(), context=ContextManager("parent"),
                     tools=reg)
    child_model_calls = {"reviewer": {
        "enabled": True, "provider": "fake", "prompt_user": "CHILD {tool}"}}
    cfg = SubAgentConfig(name="x", description="d",
                         model_calls=child_model_calls)
    deps = SubAgentDeps(
        parent_loop=loop, parent_registry=reg,
        parent_session_id="parent-rev-test",
        work_dir=str(work), assembler=ProductSessionAssembler(),
        scope=SessionScope(session_id="parent-rev-test"),
        approval_work_dir=str(work),
        approval_parent_work_dir=str(work),
        approval_policy_getter=lambda: ("full", "test"),
        approval_checker_builder=child_approval_builder(
            provider_getter=lambda: "fake",
            model_getter=lambda: "fake-model",
            tool_getter=lambda name: None),
    )
    mgr = SubAgentManager(
        deps, SubAgentPolicy(configs={"x": cfg}))
    with _isolated_user_config(), _fake_adapter('{"decision": "allow"}') as fake:
        child = mgr._phase_build_child(
            cfg, _DummyLLM(), False, None, None,
            max_turns=None, subagent_id="sub-rev-test")
        checker = child.loop.safety_checker
        assert checker is not None, "子 checker 缺失"
        d, reason = checker("some_tool", [Resource("tool", "x")])
        assert d == "allow", (d, reason)
        assert "CHILD" in fake.seen[-1], fake.seen[-1][:300]
        assert "GLOBAL" not in fake.seen[-1], "child reviewer 不得读全局节"
    print("✅ 真实装配：child reviewer 用子 `[model_calls]`（不读父/全局）")


def test_reviewer_not_a_tool_no_schema_leak():
    """reviewer 不是工具——产品工具面/ schema 零泄漏。"""
    from deeparche.product.api.commands import register_commands
    from deeparche.product.tools.registry import register_product_tools

    work = tempfile.mkdtemp(prefix="rev_tools_")
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=work)
    register_commands(reg)
    assert all("reviewer" not in t.name for t in reg.list_all()), \
        "reviewer 不应作为工具注册"
    blob = json.dumps(reg.list_schemas(), ensure_ascii=False).lower()
    assert "reviewer" not in blob, "reviewer 泄漏进 tools JSON"
    assert "approval.reviewer" not in blob
    print("✅ 非工具（list_schemas 无 reviewer 泄漏）")


if __name__ == "__main__":
    tests = [
        test_rules_never_reach_reviewer,
        test_reviewer_disabled_chain_unchanged,
        test_reviewer_decisions_mock,
        test_reviewer_failure_and_no_key,
        test_reviewer_config_invalid_fail_visible,
        test_legacy_approval_reviewer_rejected,
        test_reviewer_provider_inherited_from_session,
        test_reviewer_receives_tool_risk_and_policy,
        test_shared_service_follows_agent_model_calls,
        test_shared_service_lazy_enable_after_switch,
        test_legacy_path_does_not_follow_shared_service,
        test_child_reviewer_uses_child_model_calls,
        test_reviewer_not_a_tool_no_schema_leak,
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
        print(f"\nreviewer 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nreviewer 测试全部通过 ✅（{len(tests)} 项）")
