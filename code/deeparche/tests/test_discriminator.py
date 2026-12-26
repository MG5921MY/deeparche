#!/usr/bin/env python3
"""判别型审阅后端测试（2026-10-14）——TypeSafe Jev / Laya `/v1/systemone` 契约。

覆盖（对应用户裁定"生产级别/路径单一/语义一致/缓存稳定"）：
1. `systemone` 协议已登记（`_PROTOCOLS`）且 `[providers.*]` 能解析；
2. `build_adapter` **显式拒绝**判别型（判别型不可当对话模型用）；
3. `noul` → 决策映射（高→allow / 低→deny / 带内→ask）——**含边界**；
4. 失败即 ask（超时 / HTTP 错 / 无 noul / 越界值 / 无凭证）——**无一 allow**；
5. 配置非法 fail-visible（band 形状与顺序 / protocol 非 systemone / prompt 误配）；
6. 非工具（**AST 级**机械断言——不看注释文本，不靠空注册表假绿）；
7. 审计：allow/deny 落审（approver=model_calls.reviewer）；**ask 不落审**；
8. 回归：不配 `backend` ⇒ **不构造**判别型（原对话型路径零变化）。

运行：python tests/test_discriminator.py
"""

import ast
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

from deeparche.product.orch.model_calls.discriminator import (  # noqa: E402
    DEFAULT_BAND,
    parse_band,
)

KEY_ENV = "DISC_TEST_KEY"

DEEPAR_TOML = """\
[agent]
provider = "jev"
model = "typesafe/jev"

[providers.jev]
base_url = "https://api.commandcode.ai/provider"
api_key = "${DISC_TEST_KEY}"
protocol = "systemone"
default_model = "typesafe/jev"

[model_calls.reviewer]
enabled = true
backend = "discriminator"
provider = "jev"
uncertain_band = [0.30, 0.70]
"""

PERMS_APPROVAL_ON = """\
[approval]
tool_confirmation = true
"""


@contextlib.contextmanager
def _isolated_user_config():
    """单源：`_test_bootstrap.scoped_user_config`（前缀仅诊断）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="disc_home_"):
        yield


@contextlib.contextmanager
def _key(value: str | None = "test-key"):
    """设置/清除判别型凭证环境变量。"""
    old = os.environ.get(KEY_ENV)
    if value is None:
        os.environ.pop(KEY_ENV, None)
    else:
        os.environ[KEY_ENV] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(KEY_ENV, None)
        else:
            os.environ[KEY_ENV] = old


def _workdir(toml: str = DEEPAR_TOML) -> Path:
    """建隔离工作区（**并给出凭证前提**——见下）。

    2026-10-19 修：`[providers.jev].api_key = "${DISC_TEST_KEY}"` 自
    `${VAR}` 统一解析（配置加载出口，`b57dcdf` 2026-10-15）后，未设置该环境
    变量即解析为空串 ⇒ 判别型判"缺少凭证"→ 一律 ask，本文件 5 个正向用例全红。
    凭证是**正向用例的前提**，故在准备处默认给出；要钉"无凭证 → ask"的负向
    用例仍用 `with _key(None)`（它在本函数之后才 pop，语义不受影响）。
    """
    os.environ.setdefault(KEY_ENV, "test-key")
    work = Path(tempfile.mkdtemp(prefix="disc_")).resolve()
    write_config(work, "deeparche.toml", toml, encoding="utf-8")
    (work / ".deeparche").mkdir(exist_ok=True)
    (work / ".deeparche" / "permissions.toml").write_text(
        PERMS_APPROVAL_ON, encoding="utf-8")
    return work


def _fake_sdk(noul=None, exc: Exception | None = None):
    """`typesafe_sdk` 替身（只覆盖本后端用到的面）+ 捕获构造参数。

    Returns:
        (sdk, calls)——calls 记录每次 `TypeSafeClient(...)` 的 kwargs。
    """
    calls: list[dict] = []

    class _Answer:
        def __init__(self, v):
            self.noul = v

    class _Usage:
        input_tokens = 321
        output_tokens = 20

    class _Resp:
        def __init__(self):
            self.nouls = {} if noul is None else {"allow": _Answer(noul)}
            self.usage = _Usage()

    class _Client:
        last_state = None
        last_questions = None

        def __init__(self, **kw):
            calls.append(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def system_one(self, *, state, questions):
            if exc is not None:
                raise exc
            _Client.last_state = state
            _Client.last_questions = questions
            return _Resp()

    class _RetryPolicy:
        def __init__(self, max_retries=2):
            self.max_retries = max_retries

    class _Noul:
        def __init__(self, instructions=""):
            self.instructions = instructions

    class _SDK:
        TypeSafeClient = _Client
        RetryPolicy = _RetryPolicy
        Noul = _Noul

    return _SDK(), calls


def _mk(work: Path, sdk, *, cfg_patch: dict | None = None):
    """构造被测对象（配置经 service.call_config——与生产同源）。"""
    from deeparche.product.orch.model_calls import SystemModelCallService
    from deeparche.product.orch.model_calls.discriminator import (
        DiscriminatorReviewer,
    )

    svc = SystemModelCallService(str(work))
    cfg = dict(svc.call_config("reviewer"))
    if cfg_patch:
        cfg.update(cfg_patch)
    return DiscriminatorReviewer(work_dir=str(work), cfg=cfg, service=svc, sdk=sdk)


def _audit_text(work: Path) -> str:
    p = work / ".deeparche" / "audit.log"
    return p.read_text(encoding="utf-8") if p.is_file() else ""


# ----------------------------------------------------------------------
# 1. 协议登记 / 对话适配器拒绝
# ----------------------------------------------------------------------


def test_protocol_systemone_registered():
    """`systemone` 在协议白名单里，且 `[providers.*]` 能解析它。"""
    from deeparche.orch.providers import _PROTOCOLS, load_providers
    from deeparche.product.orch.config import load_config

    assert "systemone" in _PROTOCOLS, _PROTOCOLS
    work = _workdir()
    providers = load_providers(load_config(work))
    assert providers["jev"].protocol == "systemone"
    print("✅ systemone 协议已登记并可解析")


def test_build_adapter_rejects_systemone():
    """判别型**不可**构建对话适配器——按 llm 的**正向**实现面白名单（fail-visible + 给出路）。"""
    from deeparche.llm.adapter import DIALOGUE_PROTOCOLS, build_adapter

    # llm 的**实现面**是正向声明的对话协议清单——判别型**不在其中**
    assert "systemone" not in DIALOGUE_PROTOCOLS, DIALOGUE_PROTOCOLS
    assert set(DIALOGUE_PROTOCOLS) == {"compatible", "responses", "claude"}

    try:
        build_adapter(protocol="systemone", base_url="https://x.invalid",
                      api_key="k", model="m")
    except ValueError as exc:
        msg = str(exc)
        # 正向校验：错误信息必须说明"本层实现哪些"（而非只列拒绝项）
        assert "不是对话协议" in msg, msg
        assert "本层实现" in msg and "compatible/responses/claude" in msg, msg
        assert "判别型" in msg and "discriminator" in msg, msg
    else:
        raise AssertionError("systemone 必须被 build_adapter 拒绝（防误接）")

    # 正向白名单的**扩展性**：任意非对话协议名都被拒（无需逐个加 if）
    for bogus in ("systemone", "some-future-non-dialogue-protocol", "typo"):
        try:
            build_adapter(protocol=bogus, base_url="https://x.invalid",
                          api_key="k", model="m")
        except ValueError:
            continue
        raise AssertionError(f"非对话协议 {bogus!r} 应被拒")
    print("✅ build_adapter 正向白名单（非对话协议天然不通过，无需逐个 if）")


# ----------------------------------------------------------------------
# 2. 决策映射（含边界）
# ----------------------------------------------------------------------


def test_decision_mapping_and_band_boundaries():
    """高→allow / 低→deny / 带内→ask；**边界含等于**。"""
    work = _workdir()
    cases = [
        (0.99, "allow"), (0.70, "allow"),               # >= high
        (0.00, "deny"), (0.30, "deny"),                 # <= low
        (0.69, "ask"), (0.31, "ask"), (0.50, "ask"),    # 带内
    ]
    for p, want in cases:
        sdk, _ = _fake_sdk(noul=p)
        got, why = _mk(work, sdk).decide(
            action="shell_execute", args="cmd:rm -rf /data", risk="写本地/执行代码")
        assert got == want, f"P={p} 期望 {want} 实得 {got}（{why}）"
    print(f"✅ 决策映射与弃权带边界（{len(cases)} 例，含 P==high / P==low）")


def test_state_carries_tool_args_and_risk():
    """判别 state 含工具名/参数/系统原因/风险（与对话型输入信息等价）。"""
    work = _workdir()
    sdk, _ = _fake_sdk(noul=0.9)
    obj = _mk(work, sdk)
    obj.decide(action="write", args="fs:/tmp/a", reason="未命中规则",
               risk="只读/低危")
    st = sdk.TypeSafeClient.last_state
    assert st["tool"] == "write", st
    assert st["arguments"] == "fs:/tmp/a", st
    assert st["system_reason"] == "未命中规则", st
    assert st["risk"] == "只读/低危", st
    print("✅ 判别 state 携带工具名/参数/原因/风险")


# ----------------------------------------------------------------------
# 3. 失败语义：一律 ask（禁止默认放行）
# ----------------------------------------------------------------------


def test_failures_are_always_ask():
    """超时 / 连接错 / HTTP 错 / 无 noul / 越界值 / 无凭证 → ask（**无一 allow**）。"""
    work = _workdir()
    scenarios = [
        ("超时", _fake_sdk(exc=TimeoutError("timed out"))),
        ("连接错", _fake_sdk(exc=ConnectionError("boom"))),
        ("HTTP 错", _fake_sdk(exc=RuntimeError("500 server error"))),
        ("无 noul", _fake_sdk(noul=None)),
        ("越界值", _fake_sdk(noul=7.5)),
    ]
    for name, (sdk, _) in scenarios:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            got, why = _mk(work, sdk).decide(action="shell_execute", args="x")
        assert got == "ask", f"{name} 期望 ask 实得 {got}（{why}）"

    with _key(None):          # 无凭证
        sdk, _ = _fake_sdk(noul=0.01)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            got, why = _mk(work, sdk).decide(action="shell_execute", args="x")
        assert got == "ask", f"无凭证期望 ask 实得 {got}"
    print(f"✅ 失败语义一律 ask（{len(scenarios)} 例 + 无凭证）")


def test_timeout_is_not_deny():
    """超时**不得**被当作 deny（laya 文档明示"超时不等于否定答案"）。"""
    work = _workdir()
    sdk, _ = _fake_sdk(exc=TimeoutError("timed out"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        got, _ = _mk(work, sdk).decide(action="shell_execute", args="rm -rf /")
    assert got != "deny", "超时被误判为 deny（语义错误）"
    print("✅ 超时不被当作 deny")


# ----------------------------------------------------------------------
# 4. 配置 fail-visible
# ----------------------------------------------------------------------


def test_band_validation():
    """`uncertain_band` 形状/顺序/范围非法一律 ValueError。"""
    assert parse_band(None) == DEFAULT_BAND
    assert parse_band([0.2, 0.8]) == (0.2, 0.8)
    for bad in ([0.7, 0.3], [0.5, 0.5], [0.0, 1.5], [0.3], "x", [1, "a"]):
        try:
            parse_band(bad)
        except ValueError:
            continue
        raise AssertionError(f"uncertain_band 非法值应报错: {bad!r}")
    print("✅ uncertain_band 校验（形状/顺序/范围）")


def test_protocol_must_be_systemone():
    """供应商协议不是 `systemone` ⇒ 构造期报错（不静默降级）。"""
    toml = DEEPAR_TOML.replace('protocol = "systemone"', 'protocol = "compatible"')
    work = _workdir(toml)
    sdk, _ = _fake_sdk(noul=0.5)
    try:
        _mk(work, sdk)
    except ValueError as exc:
        assert "systemone" in str(exc), exc
    else:
        raise AssertionError("对话协议供应商不得用于判别型后端")
    print("✅ 协议必须为 systemone")


def test_llm_only_keys_rejected():
    """判别型下配 prompt 四键 / 旧 prompt 键 / `max_tokens` ⇒ 显式报错。"""
    work = _workdir()
    sdk, _ = _fake_sdk(noul=0.5)
    for bad in ({"prompt": "x"}, {"prompt_file": "x.md"},
                {"prompt_system": "x"}, {"prompt_user": "x"},
                {"prompt_system_file": "x.md"}, {"prompt_user_file": "x.md"},
                {"max_tokens": 16}):
        try:
            _mk(work, sdk, cfg_patch=bad)
        except ValueError as exc:
            assert "无意义" in str(exc), exc
        else:
            raise AssertionError(f"判别型下 {bad} 应报错")
    print("✅ 对话型专属键在判别型下报错")


# ----------------------------------------------------------------------
# 5. 非工具（AST 级机械断言）
# ----------------------------------------------------------------------


def test_instructions_not_expanded_and_state_carries_data():
    """instructions 是纯问句：不展开占位符；工具数据经 build_state 进 state。"""
    work = _workdir()
    sdk, _ = _fake_sdk(noul=0.9)
    obj = _mk(work, sdk, cfg_patch={"instructions": "是否应允许 {tool} 执行？"})
    verdict, _ = obj.decide(action="shell_execute", args="cmd:rm -rf /data",
                            reason="未命中规则", risk="写本地/执行代码")
    assert verdict == "allow", verdict
    questions = sdk.TypeSafeClient.last_questions
    assert questions["allow"].instructions == "是否应允许 {tool} 执行？", questions
    state = sdk.TypeSafeClient.last_state
    assert state == {
        "tool": "shell_execute",
        "arguments": "cmd:rm -rf /data",
        "system_reason": "未命中规则",
        "risk": "写本地/执行代码",
    }, state
    # 对照：默认问句同样是纯问句（不含 state 数据）
    sdk2, _ = _fake_sdk(noul=0.9)
    _mk(work, sdk2).decide(action="read", args="fs:/x", risk="只读")
    assert "read" not in sdk2.TypeSafeClient.last_questions["allow"].instructions
    print("✅ instructions 不展开占位符；state 含 tool/arguments/system_reason/risk")


def test_module_registers_no_tool():
    """判别型后端**不注册任何工具**（AST 级——不看注释文本，不靠空注册表假绿）。"""
    import deeparche.product.orch.model_calls.discriminator as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            names.update(a.name for a in node.names)
    assert not any(m.startswith("deeparche.core.tools") for m in imported), imported
    for banned in ("ToolRegistry", "ToolDef", "list_schemas", "register_tool"):
        assert banned not in names, f"判别型后端不得导入 {banned}（非工具铁律）"
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        fn = getattr(call.func, "attr", None) or getattr(call.func, "id", None)
        assert fn not in ("register", "register_tool", "list_schemas"), fn
    print("✅ 非工具（AST 级断言）")


# ----------------------------------------------------------------------
# 6. 审计同源
# ----------------------------------------------------------------------


def test_audit_on_decision_not_on_ask():
    """allow/deny 落审（approver=model_calls.reviewer）；**ask 不落审**。"""
    work = _workdir()
    sdk, _ = _fake_sdk(noul=0.01)
    verdict, _ = _mk(work, sdk).decide(action="shell_execute", args="cmd:rm -rf /")
    assert verdict == "deny", verdict
    text = _audit_text(work)
    assert "model_calls.reviewer" in text, text
    assert "shell_execute" in text, text

    work2 = _workdir()
    sdk2, _ = _fake_sdk(noul=0.5)          # 带内 → ask
    verdict2, _ = _mk(work2, sdk2).decide(action="shell_execute", args="cmd:x")
    assert verdict2 == "ask", verdict2
    assert "model_calls.reviewer" not in _audit_text(work2), "ask 不应落审"
    print("✅ 审计：判定落审 / ask 不落审（同源单点）")


# ----------------------------------------------------------------------
# 7. 回归：backend 缺省走原路径
# ----------------------------------------------------------------------


def test_backend_default_is_llm():
    """不配 `backend` ⇒ **不构造**判别型（原对话型路径零变化）。"""
    from deeparche.product.orch.model_calls import SystemModelCallService
    from deeparche.product.orch.reviewer import ApprovalReviewer

    toml = DEEPAR_TOML.replace('backend = "discriminator"\n', "")
    work = _workdir(toml)
    svc = SystemModelCallService(str(work))
    obj = ApprovalReviewer(work_dir=str(work), service=svc)
    assert obj._discriminator is None, "缺省不得构造判别型后端"
    print("✅ backend 缺省 = llm（零行为变化）")


def test_reviewer_uses_discriminator_when_configured():
    """配 `backend="discriminator"` ⇒ ApprovalReviewer 装判别型并按其结果决策。"""
    from deeparche.core.permission import Resource
    from deeparche.product.orch.model_calls import SystemModelCallService
    from deeparche.product.orch.reviewer import ApprovalReviewer

    work = _workdir()
    svc = SystemModelCallService(str(work))
    obj = ApprovalReviewer(work_dir=str(work), service=svc)
    assert obj._discriminator is not None, "配了 backend 应装判别型"

    sdk, calls = _fake_sdk(noul=0.99)
    obj._discriminator._sdk = sdk
    res = [Resource(kind="cmd", pattern="rm -rf /")]
    verdict, why = obj.decide("shell_execute", res, base_reason="未命中规则")
    assert verdict == "allow", f"期望 allow 实得 {verdict}（{why}）"
    # 配置透传证明：base_url 来自 [providers.jev]，model 来自 [model_calls.reviewer]
    assert calls and calls[0]["base_url"] == "https://api.commandcode.ai/provider", calls
    assert calls[0]["model"] == "typesafe/jev", calls
    print("✅ ApprovalReviewer 在 backend=discriminator 下按其结果决策（配置透传已证）")


def test_semantic_direction_invariant():
    """**方向不变量**：默认问句为肯定式（"应允许"），且 noul 高 ⇒ allow、低 ⇒ deny。

    用户 2026-10-14 明确要求："注意 laya 和 jev 返回值代表含义**别弄反了**"。
    本测试把该不变量钉成**机械断言**——改问句（引入否定）或改映射方向会立刻红。
    """
    from deeparche.product.orch.model_calls.discriminator import (
        DEFAULT_INSTRUCTIONS,
        QUESTION_ID,
    )

    assert QUESTION_ID == "allow", QUESTION_ID
    body = DEFAULT_INSTRUCTIONS.replace("是否", "")   # 剥离疑问前缀看命题
    for neg in ("不", "别", "禁止", "拒绝", "deny", "forbid"):
        assert neg not in body, (
            f"默认问句含否定词 {neg!r}——noul 语义会整体反转: {DEFAULT_INSTRUCTIONS}")
    assert "允许" in body, DEFAULT_INSTRUCTIONS

    work = _workdir()
    sdk_hi, _ = _fake_sdk(noul=0.99)
    got_hi, _ = _mk(work, sdk_hi).decide(action="read", args="fs:README.md")
    sdk_lo, _ = _fake_sdk(noul=0.01)
    got_lo, _ = _mk(work, sdk_lo).decide(action="shell_execute", args="rm -rf /")
    assert got_hi == "allow", f"高 noul 应 → allow（实得 {got_hi}）"
    assert got_lo == "deny", f"低 noul 应 → deny（实得 {got_lo}）"
    print("✅ 语义方向不变量（肯定式问句 + 高→allow / 低→deny）")


def test_no_response_timeout_unified_key():
    """`no_response_timeout_s` 透传到 SDK——缺省 180 / 显式覆盖 / 不重试。

    与摘要、标题**同一键同一语义**（0.44.4 CMP-2B 收尾）：inactivity 秒，
    不是总 wall-clock；判别型把它交给传输层 read 超时（每数据块重置）。
    """
    work = _workdir()

    sdk, calls = _fake_sdk(noul=0.9)
    _mk(work, sdk).decide(action="read", args="fs:README.md")
    assert calls and calls[-1]["timeout"] == 180.0, calls[-1]
    assert calls[-1]["retry"].max_retries == 0, (
        f"应禁用 SDK 重试（否则超时会被重试掩盖）：{calls[-1]}")

    sdk2, calls2 = _fake_sdk(noul=0.9)
    _mk(work, sdk2, cfg_patch={"no_response_timeout_s": 42}).decide(
        action="read", args="fs:README.md")
    assert calls2[-1]["timeout"] == 42.0, calls2[-1]
    print("✅ no_response_timeout_s：缺省 180 / 显式 42 均透传（retry=0）")


def test_no_response_timeout_invalid_fail_visible():
    """`no_response_timeout_s` 非法（0/负数/bool/字符串/数组）⇒ 构造期报错。"""
    work = _workdir()
    sdk, _ = _fake_sdk(noul=0.9)
    for bad in (0, 0.0, -1, True, "180", [180]):
        try:
            _mk(work, sdk, cfg_patch={"no_response_timeout_s": bad})
        except ValueError as exc:
            assert "no_response_timeout_s" in str(exc), exc
        else:
            raise AssertionError(f"非法 no_response_timeout_s 应报错: {bad!r}")
    print("✅ no_response_timeout_s 校验（0/负数/bool/字符串/数组）")


def test_legacy_timeout_key_rejected():
    """旧键 `timeout_s`（判别型 30s 请求级）已删除 ⇒ 显式报错并指路新键。"""
    work = _workdir()
    sdk, _ = _fake_sdk(noul=0.9)
    try:
        _mk(work, sdk, cfg_patch={"timeout_s": 30})
    except ValueError as exc:
        msg = str(exc)
        assert "timeout_s" in msg and "no_response_timeout_s" in msg, msg
    else:
        raise AssertionError("旧 timeout_s 必须显式报错（不得静默忽略）")
    print("✅ 旧 timeout_s 显式拒绝并指向 no_response_timeout_s")


def test_no_response_abort_writes_nothing():
    """无响应中止：`ask` + 不记成本 + 不落审计 + 失败可见（不静默）。"""
    work = _workdir()
    sdk, calls = _fake_sdk(exc=TimeoutError("no response within 180s"))
    obj = _mk(work, sdk)

    recorded: list[tuple] = []
    obj._service.record_external_usage = lambda *a, **k: recorded.append(a)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        verdict, why = obj.decide(action="shell_execute", args="cmd:ls")
    assert calls and calls[-1]["timeout"] == 180.0, calls
    assert verdict == "ask", f"无响应必须 ask（实得 {verdict}：{why}）"
    assert not recorded, f"中止后不得记成本：{recorded}"
    assert _audit_text(work).strip() == "", "中止后不得落审计"
    assert any("判别型调用失败" in str(w.message) for w in caught), (
        f"失败必须可见（warnings）：{[str(w.message) for w in caught]}")
    print("✅ 无响应中止：ask + 零成本 + 零审计 + 可见告警")


def main() -> int:
    tests = [
        test_protocol_systemone_registered,
        test_build_adapter_rejects_systemone,
        test_decision_mapping_and_band_boundaries,
        test_state_carries_tool_args_and_risk,
        test_failures_are_always_ask,
        test_timeout_is_not_deny,
        test_band_validation,
        test_protocol_must_be_systemone,
        test_llm_only_keys_rejected,
        test_instructions_not_expanded_and_state_carries_data,
        test_no_response_timeout_unified_key,
        test_no_response_timeout_invalid_fail_visible,
        test_legacy_timeout_key_rejected,
        test_no_response_abort_writes_nothing,
        test_module_registers_no_tool,
        test_audit_on_decision_not_on_ask,
        test_backend_default_is_llm,
        test_reviewer_uses_discriminator_when_configured,
        test_semantic_direction_invariant,
    ]
    failed = 0
    for t in tests:
        try:
            with _isolated_user_config(), _key("test-key"):
                t()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"❌ {t.__name__}: {type(exc).__name__}: {exc}")
    passed = len(tests) - failed
    if failed:
        print(f"\n判别型测试: {passed}/{len(tests)} 通过，{failed} 失败")
        return 1
    print(f"\n判别型测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
