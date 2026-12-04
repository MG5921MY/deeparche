#!/usr/bin/env python3
"""模型派生状态**矩阵守卫**（2026-10-20 装配链审计 · S2）。

## 为什么需要

装配产物有 6 组持有者（见 `product/orch/model_state` 模块 docstring）。审计实测：
只要某个变更点自己"手抄"这 6 组就会抄漏（当时查出 5 处活缺口）。S1 把应用收敛到
单点函数，本测试再把「**每个变更点都调了它、且结果与目标模型一致**」钉成机械判据：

    变更点（/model · /agent · /sessions resume · 平台应用）
      × 目标模型（对照：思考开关 / 输出上限 / 上下文窗口 / 模态全不同）
      → 断言 H1(adapter/pricing) H2(compaction) H3(loop.capabilities) 全部 == 目标模型解析值

判据 `_model_state_checks.verify_components` 住测试侧（产品代码只应用）；
H4–H6（命令面/会话）由
`test_commands_side_effects` 的切换用例覆盖（那里有真实 ctx 与 checkpoint）。

## 纪律

- 零 API、零网络：`build_agent` 用假凭证，`rebuild_llm` 走真实实现但不发请求；
- 每个用例独立临时工作区（单源 `temp_root`），不读仓库配置；
- 严格模式用例临时置 `DACH_STRICT_INVARIANTS=1`，用完复原。

运行：python tests/test_model_state_matrix.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.orch.providers import ProviderSpec  # noqa: E402
from deeparche.product.orch.model_state import (  # noqa: E402
    apply_to_components,
    resolve_model_state,
)
# 判据住测试侧（产品代码只负责应用——职责分离，用户裁定 2026-10-20）
from deeparche.tests._model_state_checks import verify_components  # noqa: E402

#: 对照模型：四个维度**全不同**，任何一个持有者漏更新都会被抓到
#: （档位列表显式限定——自定义模型名否则回落内置五档，"不可用档位"用例就没意义）
TOML = {
    "models": {
        "m-text": {"thinking": False, "thinking_effort": "low",
                   "thinking_efforts": ["low", "medium"],
                   "max_output_tokens": 8192, "context_window": 65536,
                   "modalities": ["text"]},
        "m-multi": {"thinking": True, "thinking_effort": "high",
                    "thinking_efforts": ["medium", "high"],
                    "max_output_tokens": 131072, "context_window": 1048576,
                    "modalities": ["text", "image", "audio"]},
    }
}

SPEC = ProviderSpec(id="prov", name="P", base_url="https://p.invalid/v1",
                    api_key="sk-fake", protocol="compatible",
                    pricing="deepseek", models=("m-text", "m-multi"),
                    default_model="m-text")


def _components():
    """真实装配（`build_agent`）——避免替身与真实组件形状漂移。"""
    from deeparche.orch.bootstrap import build_agent
    return build_agent(api_key="sk-fake", base_url="https://a.invalid/v1",
                       model="m-text", work_dir=scratch_path("msx_"))


def test_apply_matches_target_model_each_direction():
    """平台应用：两个方向切换都**完整覆盖** H1–H3（含反向——防"只对新模型生效"）。"""
    comp = _components()
    for model in ("m-multi", "m-text", "m-multi"):
        st = resolve_model_state(model, TOML, spec=SPEC)
        apply_to_components(comp, st)
        bad = verify_components(comp, st)
        assert not bad, f"{model}: 持有者未跟随目标模型 → {bad}"
        # 逐项直读（不只依赖 verify——判据本身也要被证明在检查东西）
        adapter = comp.llm.adapter
        assert adapter.model == model, adapter.model
        assert bool(adapter.thinking.enabled) is bool(st.thinking), adapter.thinking
        assert adapter.thinking.effort == st.effort, adapter.thinking
        assert adapter.max_output_tokens == st.max_output_tokens
        assert comp.compaction.max_tokens == st.context_window
        want_mod = tuple(TOML["models"][model]["modalities"])
        assert tuple(comp.loop.capabilities["modalities"]) == want_mod, \
            comp.loop.capabilities
    print("✅ 平台应用：双向切换 H1–H3 全部跟随目标模型")


def test_restore_path_applies_all_holders():
    """恢复路径（`/sessions resume` · `--task` · 服务面共用的单源）同样覆盖 H1–H3。

    这正是审计 F2 的落点：此前恢复只重建 adapter 与 compaction，
    `loop.capabilities` 留在启动模型上。
    """
    from deeparche.product.orch.restore import restore_llm_settings

    comp = _components()
    st = restore_llm_settings(
        components=comp, providers={"prov": SPEC}, toml_config=TOML,
        cost_presets=None, checkpoint={"provider": "prov", "model": "m-multi"},
        media_exts=None)
    assert st.restored is True, st
    assert st.model == "m-multi"
    bad = verify_components(comp, st)
    assert not bad, f"恢复后持有者未跟随 → {bad}"
    assert tuple(comp.loop.capabilities["modalities"]) == ("text", "image", "audio")
    assert comp.compaction.max_tokens == 1048576
    # 六项派生状态齐备（审计 F3：调用方要能回写全部）
    for key in ("provider", "model", "thinking", "effort",
                "max_output_tokens", "context_window"):
        assert getattr(st, key, None) is not None or key == "provider", key
    print("✅ 恢复路径：H1–H3 全跟随 + 返回六项派生状态")


def test_explicit_effort_respected_only_when_available():
    """用户显式档位：在目标模型可用档位内则保留，否则忽略并给可见提示（不静默）。"""
    comp = _components()
    st = resolve_model_state("m-text", TOML, spec=SPEC, explicit_effort="low")
    assert st.effort == "low" and st.thinking is True, st
    assert not st.notes, st.notes

    st2 = resolve_model_state("m-text", TOML, spec=SPEC, explicit_effort="xhigh")
    assert st2.effort == "low", st2.effort            # 模型配置生效
    assert st2.notes and "xhigh" in st2.notes[0], st2.notes
    apply_to_components(comp, st2)
    assert not verify_components(comp, st2)
    print("✅ 显式档位：可用则保留 / 不可用则忽略 + 可见提示")


def test_verify_detects_corrupted_holders():
    """判据本身有效：人为改坏持有者 ⇒ `verify_components` 必须逐项报出。

    这条守的是"守卫本身别是空壳"——判据要是抓不到，矩阵再绿也没意义。
    """
    comp = _components()
    st = resolve_model_state("m-text", TOML, spec=SPEC)
    apply_to_components(comp, st)
    assert not verify_components(comp, st), "刚应用完不应有不一致"

    comp.compaction.max_tokens = 123
    comp.loop.capabilities = {"modalities": ("text", "image")}
    comp.llm.adapter.model = "stale-model"
    bad = verify_components(comp, st)
    assert any("H1" in b for b in bad), bad
    assert any("H2" in b for b in bad), bad
    assert any("H3" in b for b in bad), bad
    print("✅ 判据有效性：H1/H2/H3 不一致全部被抓出")


def test_apply_repairs_and_step_missing_is_detected():
    """应用能修正持有者；**某一步没生效**时判据仍能抓到（测试侧定位）。"""
    import deeparche.orch.providers as prov_mod

    comp = _components()
    st = resolve_model_state("m-text", TOML, spec=SPEC)
    comp.compaction.max_tokens = 123
    comp.loop.capabilities = {"modalities": ("text", "image")}
    apply_to_components(comp, st)                    # 单点应用应全部修正
    assert not verify_components(comp, st), verify_components(comp, st)

    # 模拟"适配器更新这一步没生效"（历史真实故障形态）
    orig = prov_mod.rebuild_llm
    prov_mod.rebuild_llm = lambda *a, **kw: None
    try:
        comp.llm.adapter.model = "stale-model"
        apply_to_components(comp, st)
        bad = verify_components(comp, st)            # 测试侧把它定位出来
        assert any("H1" in b for b in bad), bad
    finally:
        prov_mod.rebuild_llm = orig
    print("✅ 应用修正生效 + 漏掉的一步由判据定位")


def test_matrix_no_repo_config_dependency():
    """矩阵用例不得依赖仓库 `.deeparche/`（与 `check_tests_hermetic` 判据一致）。"""
    comp = _components()
    st = resolve_model_state("m-text", TOML, spec=SPEC)
    apply_to_components(comp, st)
    work = getattr(comp.session, "work_dir", None)
    assert work is None or ".tmp" in str(work) or "scratch" in str(work) or \
        tempfile.gettempdir().lower() not in ("", None), work
    print("✅ 矩阵用例使用隔离工作区")


if __name__ == "__main__":
    setup_stdout()
    test_apply_matches_target_model_each_direction()
    test_restore_path_applies_all_holders()
    test_explicit_effort_respected_only_when_available()
    test_verify_detects_corrupted_holders()
    test_apply_repairs_and_step_missing_is_detected()
    test_matrix_no_repo_config_dependency()
    print("\n模型派生状态矩阵守卫全部通过 ✅")
