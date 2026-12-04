#!/usr/bin/env python3
"""协议层测试：`deeparche.protocols.decision`（判别型协议接入——**只做协议**）。

覆盖：
1. 成功：`noul` → `DecisionResult.probability`，`usage` / `model` 原样透传；
2. 契约不符：缺 `noul` / 非数值 / 越界 ⇒ `DecisionError`；
3. 传输·认证·SDK 任何异常 ⇒ **统一包成 `DecisionError`**（调用方只 catch 一个）；
4. 连接参数**透传**（base_url / model / headers / retry 策略）——配置面单源；
5. `load_sdk` 未安装 ⇒ **fail-visible**（`ValueError` 含安装指引）；
6. 本包**只做协议**：源码不得出现产品专属概念（AST 级断言）。

运行：python tests/test_protocols_decision.py
"""

import ast
import contextlib
import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.protocols.decision import (  # noqa: E402
    DecisionClient,
    DecisionError,
    DecisionResult,
)

QID = "allow"
INSTR = "是否应允许执行这个工具调用？"
STATE = {"tool": "shell_execute", "arguments": "rm -rf /data/prod"}


def _fake_sdk(noul=None, exc: Exception | None = None, answer_missing: bool = False):
    """`typesafe_sdk` 替代品 + 记录构造参数。"""
    calls: list[dict] = []

    class _Answer:
        def __init__(self, v):
            self.noul = v

    class _Usage:
        input_tokens = 11
        output_tokens = 3

    class _Resp:
        def __init__(self):
            self.model = "jev-mock"
            self.nouls = {} if answer_missing else {QID: _Answer(noul)}
            self.usage = _Usage()

    class _Client:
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


def _client(sdk, **kw):
    params = {"base_url": "https://api.commandcode.ai/provider",
              "api_key": "k", "model": "typesafe/jev", "timeout": 30.0,
              "sdk": sdk}
    params.update(kw)
    return DecisionClient(**params)


def test_success_returns_probability_and_usage():
    """成功路径：概率 + usage/model 透传（记账由调用方决定）。"""
    sdk, _ = _fake_sdk(noul=0.87)
    res = _client(sdk).ask_noul(state=STATE, instructions=INSTR, question_id=QID)
    assert isinstance(res, DecisionResult), res
    assert abs(res.probability - 0.87) < 1e-9, res
    assert res.usage is not None and res.usage.input_tokens == 11, res
    assert res.model == "jev-mock", res
    print("✅ 成功路径：概率 + usage/model 透传")


def test_connection_params_forwarded():
    """连接参数透传（base_url 前缀形态 / model / headers / 无重试）。"""
    sdk, calls = _fake_sdk(noul=0.5)
    _client(sdk, headers={"x-opencode-session": "tok"}).ask_noul(
        state=STATE, instructions=INSTR, question_id=QID)
    assert calls, "TypeSafeClient 未被调用"
    kw = calls[0]
    assert kw["base_url"] == "https://api.commandcode.ai/provider", kw
    assert kw["model"] == "typesafe/jev", kw
    assert kw["headers"] == {"x-opencode-session": "tok"}, kw
    assert kw["retry"].max_retries == 0, "应为不重试（交调用方 fallback）"
    assert kw["timeout"] == 30.0, kw
    # 问题/状态按契约送出
    assert QID in sdk.TypeSafeClient.last_questions, "问题 id 未送出"
    assert sdk.TypeSafeClient.last_state == STATE, "state 未原样送出"
    print("✅ 连接参数与请求契约透传")


def test_contract_violations_raise_decision_error():
    """契约不符 ⇒ DecisionError（缺 noul / 非数值 / 越界）。"""
    cases = [
        ("缺 noul", _fake_sdk(answer_missing=True)[0]),
        ("非数值", _fake_sdk(noul="x")[0]),
        ("越界", _fake_sdk(noul=7.5)[0]),
    ]
    for label, sdk in cases:
        try:
            _client(sdk).ask_noul(state=STATE, instructions=INSTR, question_id=QID)
        except DecisionError:
            continue
        raise AssertionError(f"{label} 应抛 DecisionError")
    print(f"✅ 契约不符统一为 DecisionError（{len(cases)} 例）")


def test_transport_errors_unified():
    """传输/认证/SDK 异常 ⇒ 统一包成 DecisionError（调用方只 catch 一个）。"""
    for label, exc in (("超时", TimeoutError("t")),
                       ("连接", ConnectionError("c")),
                       ("认证", RuntimeError("401 unauthorized"))):
        sdk, _ = _fake_sdk(exc=exc)
        try:
            _client(sdk).ask_noul(state=STATE, instructions=INSTR, question_id=QID)
        except DecisionError as e:
            assert label in str(e) or "Error" in str(e), e
            continue
        raise AssertionError(f"{label} 应抛 DecisionError")
    print("✅ 传输/认证异常统一为 DecisionError")


def test_load_sdk_missing_is_visible():
    """未安装 SDK ⇒ `load_sdk()` 抛 ValueError 且消息含安装指引（fail-visible）。"""
    from deeparche.protocols.decision import load_sdk

    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def _blocked(name, *a, **k):
        if name == "typesafe_sdk":
            raise ImportError("blocked for test")
        return real_import(name, *a, **k)

    if isinstance(__builtins__, dict):
        __builtins__["__import__"] = _blocked
    else:
        __builtins__.__import__ = _blocked
    for mod in [m for m in list(sys.modules) if m.startswith("typesafe_sdk")]:
        sys.modules.pop(mod, None)
    try:
        load_sdk()
    except ValueError as exc:
        assert "typesafe-sdk" in str(exc), exc
    else:
        raise AssertionError("未安装 SDK 应抛 ValueError")
    finally:
        if isinstance(__builtins__, dict):
            __builtins__["__import__"] = real_import
        else:
            __builtins__.__import__ = real_import
    print("✅ 未安装 SDK → fail-visible（消息含安装指引）")


def test_package_is_protocol_only():
    """**只做协议**：源码不得出现产品专属概念（AST 级——不看注释文本）。"""
    import deeparche.protocols.decision.client as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(a.name for a in node.names)
            names.add(node.module or "")
    for banned in ("allow", "deny", "ask", "uncertain_band", "build_state",
                   "audited_decision", "reviewer", "deeparche.product",
                   "deeparche.orch"):
        assert banned not in names, f"协议层不得出现产品专属概念: {banned}"
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert "uncertain_band" not in src, "协议层不得含弃权带（产品策略）"
    assert "audited_decision" not in src, "协议层不得含审批审计（产品）"
    print("✅ 只做协议（无产品专属概念，AST 级）")


def main() -> int:
    tests = [
        test_success_returns_probability_and_usage,
        test_connection_params_forwarded,
        test_contract_violations_raise_decision_error,
        test_transport_errors_unified,
        test_load_sdk_missing_is_visible,
        test_package_is_protocol_only,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"❌ {t.__name__}: {type(exc).__name__}: {exc}")
    if failed:
        print(f"\n协议层测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        return 1
    print(f"\n协议层测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
