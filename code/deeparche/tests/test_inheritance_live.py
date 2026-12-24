#!/usr/bin/env python3
"""装配链：系统调用继承源 **live** + 子代理 active_spec 跟随（2026-10-20 审计 C/B）。

## 缺陷

- **C**：`assembly.py` 给 reviewer 的 `provider_getter` / `model_getter` 读的是
  **装配期快照**（`cfg.active_spec` / `cfg.start_model`）⇒ `/provider` `/model`
  `/agent` `/sessions resume` 切换后，title / summarize / reviewer 仍继承**旧**供应商与旧模型
  （「成对继承」在运行期等于没生效）。修法：改读可变锚 `components.model_ref`，
  由 `model_state.write_command_state` 单点更新。
- **B**：子代理的 `deps.active_spec` 是装配期值 ⇒ 切换后白黑名单判定、单段模型列表
  校验、继承父模型时的定价都按**旧供应商**算。修法：`set_active_spec` 单点更新。

## 本测试锁定

1. `write_command_state` 真的更新 `components.model_ref` 与子代理 `deps.active_spec`；
2. `SubAgentManager.set_active_spec` 真实生效（frozen dataclass 经 `replace`）；
3. **结构锁**：`assembly.py` 的两个 getter 必须读 `_model_ref`（防退回读快照）；
4. **单点锁**（OUT-000826 H7/H8）：`sync_model_anchors` 同时同步 model_ref 与
   显式 manager；`st.spec is None` 时不得污染锚。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.support.subagent_fixture import with_assembler  # noqa: E402

from deeparche.orch.providers import ProviderSpec  # noqa: E402
from deeparche.product.orch.model_state import (  # noqa: E402
    resolve_model_state,
    sync_model_anchors,
    write_command_state,
)

TOML = {"models": {"m2": {"thinking": True, "thinking_effort": "high",
                          "max_output_tokens": 131072, "context_window": 1048576,
                          "modalities": ["text", "image"]}}}


def _spec(pid: str) -> ProviderSpec:
    return ProviderSpec(id=pid, name=pid, base_url=f"https://{pid}.invalid/v1",
                        api_key="sk-x", protocol="compatible", pricing="deepseek",
                        models=("m2",), default_model="m2")


def test_write_command_state_updates_model_ref():
    """单点写命令面时，`components.model_ref`（系统调用继承源锚）必须同步。"""
    old_spec, new_spec = _spec("old"), _spec("new")
    model_ref = {"spec": old_spec, "model": "m1"}
    ctx = SimpleNamespace(
        components=SimpleNamespace(model_ref=model_ref),
        session=SimpleNamespace(checkpoint={}),
        subagent_mgr=None,
        model="", thinking=None, thinking_effort="", max_output_tokens=None,
        context_window=None, active_spec=None,
    )
    st = resolve_model_state("m2", TOML, spec=new_spec)
    write_command_state(ctx, st, persist=False)
    assert model_ref["spec"] is new_spec, "继承源锚未跟随供应商切换"
    assert model_ref["model"] == "m2", "继承源锚未跟随模型切换"
    assert ctx.active_spec is new_spec
    print("✅ write_command_state 同步 model_ref（系统调用继承源 live）")


def test_write_command_state_updates_subagent_spec():
    """子代理 `deps.active_spec` 必须跟随（否则按旧供应商算白黑名单/定价）。"""
    from deeparche.orch.subagent import (SubAgentDeps, SubAgentManager,
                                         SubAgentPolicy)

    old_spec, new_spec = _spec("old"), _spec("new")
    mgr = SubAgentManager(with_assembler(active_spec=old_spec), SubAgentPolicy())
    ctx = SimpleNamespace(
        components=SimpleNamespace(model_ref={"spec": old_spec, "model": "m1"}),
        session=SimpleNamespace(checkpoint={}),
        subagent_mgr=mgr,
        model="", thinking=None, thinking_effort="", max_output_tokens=None,
        context_window=None, active_spec=None,
    )
    st = resolve_model_state("m2", TOML, spec=new_spec)
    write_command_state(ctx, st, persist=False)
    assert mgr._deps.active_spec is new_spec, "子代理供应商基准未跟随切换"
    print("✅ write_command_state 同步 subagent deps.active_spec")


def test_set_active_spec_real_effect():
    """`SubAgentManager.set_active_spec` 真实生效（frozen dataclass 经 replace）。"""
    from deeparche.orch.subagent import (SubAgentDeps, SubAgentManager,
                                         SubAgentPolicy)

    old_spec, new_spec = _spec("old"), _spec("new")
    mgr = SubAgentManager(with_assembler(active_spec=old_spec), SubAgentPolicy())
    mgr.set_active_spec(new_spec)
    assert mgr._deps.active_spec is new_spec
    print("✅ set_active_spec 生效")


def test_sync_model_anchors_single_point():
    """OUT-000826 H7/H8：同一单点同步 model_ref 与显式 manager；无 spec 不污染。"""
    from deeparche.orch.subagent import SubAgentManager, SubAgentPolicy

    old_spec, new_spec = _spec("old"), _spec("new")
    model_ref = {"spec": old_spec, "model": "m1"}
    components = SimpleNamespace(model_ref=model_ref)
    mgr = SubAgentManager(with_assembler(active_spec=old_spec), SubAgentPolicy())
    st = resolve_model_state("m2", TOML, spec=new_spec)
    sync_model_anchors(components, st, subagent_mgr=mgr)
    assert model_ref["spec"] is new_spec, "model_ref 供应商锚未同步"
    assert model_ref["model"] == "m2", "model_ref 模型锚未同步"
    assert mgr._deps.active_spec is new_spec, "显式 manager 的 active_spec 未同步"

    # spec 缺失（未恢复/未知供应商）：不写锚——不得把 None 当真源污染下游。
    st_none = resolve_model_state("m2", TOML)
    sync_model_anchors(components, st_none, subagent_mgr=mgr)
    assert model_ref["spec"] is new_spec and model_ref["model"] == "m2"
    assert mgr._deps.active_spec is new_spec
    print("✅ sync_model_anchors 单点（H7/H8；spec 缺失不污染）")


def test_apply_to_components_syncs_model_ref():
    """H7：组件层应用必须同步系统调用继承源锚（恢复路径漏写即本 bug 形态）。"""
    components = SimpleNamespace(
        model_ref={"spec": None, "model": "stale"},
        compaction=SimpleNamespace(max_tokens=0),
        loop=SimpleNamespace(capabilities={}),
    )
    st = resolve_model_state("m2", TOML, spec=_spec("new"))
    import deeparche.orch.providers as providers_mod

    orig = providers_mod.rebuild_llm
    providers_mod.rebuild_llm = lambda *a, **k: None
    try:
        from deeparche.product.orch.model_state import apply_to_components
        apply_to_components(components, st)
    finally:
        providers_mod.rebuild_llm = orig
    assert components.model_ref["spec"] is st.spec
    assert components.model_ref["model"] == "m2"
    print("✅ apply_to_components 同步 model_ref（H7）")


def test_assembly_getters_read_live_anchor():
    """结构锁：`assembly.py` 的两个继承 getter 必须读 `_model_ref`（不得读 cfg 快照）。"""
    src = (Path(code_dir) / "deeparche" / "product" / "orch"
           / "assembly.py").read_text(encoding="utf-8")
    assert 'getattr(_model_ref.get("spec"), "id", "")' in src, \
        "provider_getter 必须读 live 锚 _model_ref（读 cfg.active_spec 会在切换后失效）"
    assert 'str(_model_ref.get("model") or "")' in src, \
        "model_getter 必须读 live 锚 _model_ref（读 cfg.start_model 会在切换后失效）"
    assert "components.model_ref = _model_ref" in src, \
        "锚必须挂到 components 上，否则 write_command_state 无法单点更新"
    print("✅ assembly 的继承 getter 读 live 锚（结构锁）")


if __name__ == "__main__":
    setup_stdout()
    test_write_command_state_updates_model_ref()
    test_write_command_state_updates_subagent_spec()
    test_set_active_spec_real_effect()
    test_sync_model_anchors_single_point()
    test_apply_to_components_syncs_model_ref()
    test_assembly_getters_read_live_anchor()
    print("\n继承源 live 守卫全部通过 ✅")
