"""模型派生状态的一致性判据（**测试专用**，2026-10-20 装配链审计）。

职责分离（用户裁定 2026-10-20）：**产品代码只负责应用，检查/校验一律归测试**。
因此 `product/orch/model_state.py` 里不再有 `verify_components`——判据住在这里，
由矩阵守卫与切换用例共用。

判据覆盖 H1–H3（组件层）；H4–H6（命令面/会话）由 `test_commands_side_effects`
的切换用例直接断言（那里有真实 ctx 与 checkpoint）。

为什么判据要单独成文件（而不是内联在某个测试里）：**新增"模型派生持有者"时，
只在这一处加判据**，矩阵守卫与所有切换用例自动覆盖。
"""

from __future__ import annotations

from typing import Any

from deeparche.product.orch.model_state import ModelState


#: 判据覆盖的 `ModelState` 字段（新增字段必须显式归类，否则注册守卫报红）
JUDGED_FIELDS: frozenset[str] = frozenset({
    "model", "thinking", "effort", "max_output_tokens", "context_window",
})

#: 不需要组件层判据的字段（每条写理由——新增字段未归类即红）
NO_JUDGE_FIELDS: dict[str, str] = {
    "provider": "H5 由 write_command_state 写 ctx.active_spec；组件层无镜像字段",
    "cfg": "解析输入本体（判据反过来用它反查 modalities）",
    "spec": "供应商对象，用户面持有者（H5），组件层无镜像",
    "sampling": "传给 rebuild_llm 的入参，无组件层镜像",
    "restored": "过程标记（是否按保存模型重建），非状态",
    "fallback_reason": "恢复失败可见原因（会话快照诊断文本），非组件派生状态",
    "notes": "可见提示文本，非状态",
}


def verify_components(components: Any, st: ModelState) -> list[str]:
    """返回组件层与状态的不一致项（空 = 一致）。

    判据（每条对应一个持有者）：
    - H1 `components.llm.adapter`：model / thinking.enabled / thinking.effort /
      max_output_tokens；
    - H2 `components.compaction.max_tokens`：目标模型 context_window；
    - H3 `components.loop.capabilities.modalities`：目标模型 modalities。
    """
    bad: list[str] = []
    adapter = getattr(getattr(components, "llm", None), "adapter", None)
    if adapter is not None:
        if getattr(adapter, "model", None) != st.model:
            bad.append(
                f"H1 adapter.model={getattr(adapter, 'model', None)!r} ≠ {st.model!r}")
        th = getattr(adapter, "thinking", None)
        if th is not None:
            if bool(getattr(th, "enabled", None)) != bool(st.thinking):
                bad.append(
                    f"H1 adapter.thinking.enabled={getattr(th, 'enabled', None)!r}"
                    f" ≠ {st.thinking!r}")
            if getattr(th, "effort", None) != st.effort:
                bad.append(
                    f"H1 adapter.thinking.effort={getattr(th, 'effort', None)!r}"
                    f" ≠ {st.effort!r}")
        cur_out = getattr(adapter, "max_output_tokens", None)
        if st.max_output_tokens is not None and cur_out != st.max_output_tokens:
            bad.append(
                f"H1 adapter.max_output_tokens={cur_out!r}"
                f" ≠ {st.max_output_tokens!r}")
    compaction = getattr(components, "compaction", None)
    if compaction is not None and st.context_window:
        if getattr(compaction, "max_tokens", None) != st.context_window:
            bad.append(
                f"H2 compaction.max_tokens="
                f"{getattr(compaction, 'max_tokens', None)!r}"
                f" ≠ {st.context_window!r}")
    loop = getattr(components, "loop", None)
    if loop is not None:
        got = tuple((getattr(loop, "capabilities", None) or {}).get("modalities") or ())
        want = tuple(st.cfg.get("modalities") or ())
        if got != want:
            bad.append(f"H3 loop.capabilities.modalities={got!r} ≠ {want!r}")
    return bad


def assert_components_match(components: Any, st: ModelState) -> None:
    """`verify_components` 的断言版（失败信息带全部不一致项）。"""
    bad = verify_components(components, st)
    assert not bad, f"组件层未跟随目标模型 {st.model}：{bad}"
