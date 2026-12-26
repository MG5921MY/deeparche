#!/usr/bin/env python3
"""reviewer 供应商继承语义测试（2026-09-30 用户语义确认）。

用户原话：「如果没有填写且用户开启应当使用**当前对话供应商**，这个配置是给指定
运营商模型使用（用户如果有需求）」。

判据：
  R1 缺省继承：`[model_calls.reviewer].provider` 未填 + 会话供应商可用 → **可落盘**（不再误报必填）
  R2 显式优先：显式配置了 provider → 不被会话供应商覆盖（"指定别的运营商"用途）
  R3 无源仍拒：既无配置也无会话供应商 → **fail-visible 拒绝**（防 enabled=true 落盘后装配崩）
  R4 装配同规则：`assembly._model_calls_provider_overrides` 覆盖**全部** Spec（含 reviewer）
  R5 落盘真值：继承语义下 `persist_mode("reviewer")` 写入 enabled=true 且回读一致

运行：python tests/test_approval_reviewer_inherit.py
"""

import shutil
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch import approval_modes as modes
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

_PROVIDER_TOML = ('[providers.fake]\n'
                  'base_url = "https://fake.invalid/v1"\n'
                  'api_key = "${APPROVAL_INHERIT_KEY}"\n'
                  'protocol = "compatible"\n')


def _ws(*, with_provider: bool = True) -> Path:
    d = Path(tempfile.mkdtemp(prefix="reviewer_inherit_"))
    (d / ".deeparche").mkdir(parents=True, exist_ok=True)
    if with_provider:
        (d / ".deeparche" / "deeparche.toml").write_text(_PROVIDER_TOML,
                                                         encoding="utf-8")
    return d


def test_r1_default_inherits_conversation_provider():
    """R1：未填 provider + 会话供应商可用 → 预校验通过（可落盘）。"""
    d = _ws()
    try:
        reason = modes.reviewer_precheck(str(d), provider="fake")
        assert reason is None, f"应继承会话供应商，却被拒：{reason}"
        print("✅ R1 缺省继承当前对话供应商（预校验通过）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_r2_explicit_wins():
    """R2：显式配置的 provider 不被覆盖（指定别的运营商）。"""
    d = _ws()
    try:
        p = d / ".deeparche" / "deeparche.toml"
        p.write_text(_PROVIDER_TOML + '\n[model_calls.reviewer]\nprovider = "ghost"\n',
                     encoding="utf-8")
        reason = modes.reviewer_precheck(str(d), provider="fake")
        assert reason and "ghost" in reason, \
            f"显式配置的未知供应商应被报出（不被会话供应商掩盖）：{reason}"
        print("✅ R2 显式配置优先（未知供应商仍 fail-visible）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_r3_no_source_still_refused():
    """R3：既无配置也无会话供应商 → 拒绝（防落盘后装配崩）。"""
    d = _ws()
    try:
        reason = modes.reviewer_precheck(str(d))
        assert reason and "provider" in reason, f"应拒绝并说明：{reason}"
        print("✅ R3 无任何来源仍拒绝（fail-visible）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_r4_assembly_wires_service_fallback():
    """R4：装配把会话供应商接到**服务层** fallback（单一规则，无第二套白名单）。"""
    from deeparche.product.orch.model_calls.service import SystemModelCallService
    src = (code_dir / "deeparche" / "product" / "orch" / "assembly.py").read_text(
        encoding="utf-8")
    assert "fallback_provider=lambda" in src, \
        "装配须把当前会话供应商以 live callable 交给服务层 fallback_provider"
    assert "fallback_model=lambda" in src, \
        "装配须把当前会话模型以 live callable 交给服务层 fallback_model"
    assert "_model_ref" in src, "live 模型锚必须存在"
    work = _ws()
    try:
        svc = SystemModelCallService(str(work), overrides={"reviewer": {"enabled": True}},
                                     fallback_provider="fake")
        assert svc.validate("reviewer") is None, "fallback 应可用"
        svc2 = SystemModelCallService(str(work), overrides={"reviewer": {"enabled": True}})
        try:
            svc2.validate("reviewer")
            raise AssertionError("无来源应 fail-visible")
        except AssertionError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 期望 SpecError
            assert "provider" in str(exc), exc
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ R4 装配接线到服务层 fallback（显式优先 · 无来源报错）")


def test_r5_persist_under_inheritance():
    """R5：继承语义下 reviewer **可落盘**且回读一致（enabled=true）。"""
    d = _ws()
    try:
        res = modes.persist_mode(str(d), "reviewer", provider="fake")
        assert res["verified"], res
        assert modes.config_mode(str(d), provider="fake") == "reviewer", \
            modes.config_mode(str(d), provider="fake")
        # 无会话供应商 → 回读为 manual（reviewer 不可解析，fail-visible）
        assert modes.config_mode(str(d)) == "manual"
        perm = (d / ".deeparche" / "permissions.toml").read_text(encoding="utf-8")
        assert "tool_confirmation = true" in perm, perm
        print("✅ R5 继承语义下 reviewer 落盘成功（回读一致）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_r6_assembly_delivers_tool_risk_to_reviewer():
    """R6：**真实装配**链路把工具风险元数据送到 reviewer（2026-10-03 用户实测）。

    用户实测：reviewer 模式下只读的 `read ..` 被**拒绝**。原因有二——
    ① 决策点时拿不到工具定义（loop 只传 name+resources）⇒ 补"晚绑定盒"；
    ② 默认提示词没有任何策略。
    本用例走**完整装配**（assemble_session → loop._check_safety）断言：
    未命中规则的只读越界访问进入 reviewer，且其提示词含 `风险: low | 只读`，
    判决为 allow（只读低危放行），不再是"一律拒绝"。
    """
    import dataclasses
    import os
    import sys as _sys

    base_dir = code_dir / "deeparche"
    _sys.path.insert(0, str(base_dir / "tests"))
    from test_assembly import make_config          # 最小装配夹具（字段齐全）

    from deeparche.core.permission import Resource
    from deeparche.orch.providers import load_providers
    from deeparche.product.orch.assembly import assemble_session
    from deeparche.product.tools.registry import register_product_tools
    from deeparche.tests._config_fixture import write_config

    toml_config = {
        "agent": {"provider": "fake"},
        "providers": {"fake": {"base_url": "https://fake.invalid/v1",
                               "api_key": "${APPROVAL_INHERIT_KEY}",
                               "protocol": "compatible",
                               "default_model": "fake-model"}},
        "model_calls": {"reviewer": {"enabled": True}},
    }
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
            return '{"decision": "allow", "reason": "只读"}', None, None, None, "stop"

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            seen.append("\n".join(str(m.get("content", "")) for m in messages))
            yield {"type": "text",
                   "delta": '{"decision": "allow", "reason": "只读"}'}
            yield {"type": "done", "usage": None, "finish_reason": "stop"}

    work = _ws()
    os.environ["APPROVAL_INHERIT_KEY"] = "k"
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _Recorder()
    try:
        # make_config 会写自己的 .deeparche/deeparche.toml —— **先它、后我们的**
        # 配置（否则 reviewer 开关被冲掉——探针阶段实测踩到）
        base_cfg = make_config(str(work))
        write_config(work, "deeparche.toml", _PROVIDER_TOML +
                     '\n[model_calls.reviewer]\nenabled = true\n')
        write_config(work, "permissions.toml", "[approval]\ntool_confirmation = true\n")
        providers = load_providers(toml_config)
        cfg = dataclasses.replace(
            base_cfg, toml_config=toml_config, active_spec=providers["fake"],
            api_key="k", start_model="fake-model",
            register_tools=lambda reg: register_product_tools(reg,
                                                             work_dir=str(work)))
        result = assemble_session(cfg)
        loop = getattr(result, "components", result).loop
        decision, reason = loop._check_safety("read", {"path": "../.."})
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("APPROVAL_INHERIT_KEY", None)
    assert seen, f"reviewer 未被调用（决策：{decision} / {reason}）"
    assert "风险: low | 只读" in seen[0], f"风险行未进入模型输入：{seen[0][:300]}"
    assert decision == "allow", (decision, reason)
    print("✅ R6 真实装配：reviewer 收到工具风险行（只读越界访问 → allow，不再一律拒绝）")


def test_r7_agent_model_calls_reaches_reviewer():
    """R7（0.50.0 Phase 2 closeout）：主代理 start 的 agent `[model_calls]`
    整表覆盖接到审批 reviewer（与全局不同可观测）。

    装配 `default_safety_checker` 传入同一 `SystemModelCallService`；
    reviewer 决策时读 agent 整表（provider/prompt），不读全局节。
    """
    import dataclasses
    import os
    import sys as _sys

    base_dir = code_dir / "deeparche"
    _sys.path.insert(0, str(base_dir / "tests"))
    from test_assembly import make_config

    from deeparche.core.permission import Resource
    from deeparche.orch.providers import load_providers
    from deeparche.product.orch.assembly import assemble_session
    from deeparche.product.tools.registry import register_product_tools
    from deeparche.tests._config_fixture import write_config

    toml_config = {
        "snapshot": {"enabled": False},
        "agent": {"provider": "fake"},
        "providers": {"fake": {"base_url": "https://fake.invalid/v1",
                               "api_key": "${APPROVAL_INHERIT_KEY}",
                               "protocol": "compatible",
                               "default_model": "fake-model"}},
        "model_calls": {"reviewer": {"enabled": True}},
    }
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
            return ('{"decision": "allow", "reason": "agent"}',
                    None, None, None, "stop")

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            seen.append("\n".join(str(m.get("content", "")) for m in messages))
            yield {"type": "text",
                   "delta": '{"decision": "allow", "reason": "agent"}'}
            yield {"type": "done", "usage": None, "finish_reason": "stop"}

    work = _ws()
    os.environ["APPROVAL_INHERIT_KEY"] = "k"
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _Recorder()
    try:
        base_cfg = make_config(str(work))
        write_config(work, "deeparche.toml",
                     _PROVIDER_TOML +
                     '\n[model_calls.reviewer]\nenabled = true\n'
                     'provider = "fake"\nprompt_user = "GLOBAL {tool}"\n')
        write_config(work, "permissions.toml", "[approval]\ntool_confirmation = true\n")
        providers = load_providers(toml_config)
        agent_preset = dataclasses.replace(
            base_cfg.start_preset,
            model_calls={"reviewer": {
                "enabled": True, "provider": "fake",
                "prompt_user": "AGENT {tool}"}})
        cfg = dataclasses.replace(
            base_cfg, toml_config=toml_config, active_spec=providers["fake"],
            api_key="k", start_model="fake-model", start_preset=agent_preset,
            register_tools=lambda reg: register_product_tools(
                reg, work_dir=str(work)))
        result = assemble_session(cfg)
        components = getattr(result, "components", result)
        loop = components.loop
        decision, reason = loop._check_safety("read", {"path": "../.."})

        # `/agent` 切换：同一 model_calls 服务换 override，reviewer 跟随。
        from deeparche.product.orch.agents import apply_preset
        preset_b = dataclasses.replace(
            agent_preset, name="switch-b",
            model_calls={"reviewer": {
                "enabled": True, "provider": "fake",
                "prompt_user": "AGENT_B {tool}"}})
        apply_preset(loop, components.context, components.session, components,
                     components.tools, preset_b, "", work_dir=str(work))
        decision2, reason2 = loop._check_safety("read", {"path": "../.."})
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("APPROVAL_INHERIT_KEY", None)
    assert seen, f"reviewer 未被调用（决策：{decision} / {reason}）"
    assert "AGENT" in seen[0], f"agent 整表未接到 reviewer：{seen[0][:300]}"
    assert "GLOBAL" not in seen[0], "reviewer 不应读全局节"
    assert decision == "allow", (decision, reason)
    assert "AGENT_B" in seen[-1], f"切换后 reviewer 未跟随：{seen[-1][:300]}"
    assert decision2 == "allow", (decision2, reason2)
    print("✅ R7 主代理 start + /agent 切换：agent `[model_calls.reviewer]` 生效")


if __name__ == "__main__":
    tests = [
        test_r1_default_inherits_conversation_provider,
        test_r2_explicit_wins,
        test_r3_no_source_still_refused,
        test_r4_assembly_wires_service_fallback,
        test_r5_persist_under_inheritance,
        test_r6_assembly_delivers_tool_risk_to_reviewer,
        test_r7_agent_model_calls_reaches_reviewer,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nreviewer 继承测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nreviewer 继承测试全部通过 ✅（{len(tests)} 项）")
