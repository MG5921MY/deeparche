#!/usr/bin/env python3
"""审批审计补口回归测试（T3-P1——2026-10-10）。

本文件锁定**审计缺口**（由六处消费方现状调查定位、本批修复）：

1. **子代理审批超时不可辨**：`_wait_approval` 超时返回 `"timeout"`，而
   `orch/subagent.py::_drive_handle_confirm` 把它**映射为 `"deny"`**（loop 的三值
   契约只认 approve/deny/remember）。若不区分，audit.log 里"父侧无人应答（超时）"
   与"用户明确拒绝"**同形** ⇒ 下游按 decision 过滤时漏掉这一类。
   修复：降级前**上报**平台事件 → 产品注入的 `SubAgentDeps.approval_audit`
   落 `timeout` 审计（`approver="system"`，不改回传值）。
   **分层**：orch 只上报、**不落盘**（`orch/approval.py` 明示"平台零约定——产品传
   审计路径"），产品侧实现注入（与 `hooks_loader`/`workspace_loader` 同族）。

判据（对应用户质量要求）：
- **路径单一**：落既有 `audited_decision` 单点，不新造审计格式；
- **语义一致**：超时与拒绝可辨；
- **分层不破**：平台层（orch）零落盘、零产品依赖（注入式回调）；
- **失败不阻断**：审计异常不得改变审批结论（容错策略与既有面一致）。

运行：python tests/test_approval_audit_gaps.py
"""

import os
import pathlib
import sys
import types

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.orch.approval import audit_path                 # noqa: E402


class _SubLoop:
    """记录 `resolve_confirm` 收到的决策（loop 侧契约面）。"""

    def __init__(self) -> None:
        self.decisions: list = []

    def resolve_confirm(self, decision) -> None:
        self.decisions.append(decision)


def _ws() -> str:
    return scratch_path("t3apraudit_")


def _log(wd: str) -> str:
    p = audit_path(wd)
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def test_subagent_timeout_reported_not_written_by_platform_layer():
    """平台层只**上报**超时（不落盘、不知路径）——落盘责任在产品注入的钩子。

    这条断言同时锁住**分层契约**：`orch` 是平台层，不得落盘（`orch/approval.py`
    明示"平台零约定——产品传本地级目录下审计文件路径"）。若哪天有人在 orch 层
    自己写文件，本用例会红。
    """
    from deeparche.orch.subagent import SubAgentDriver, SubAgentManager, SubAgentPolicy
    from deeparche.orch.subagent_approval import SubAgentApprovalService

    wd = _ws()
    seen: list = []
    mgr = types.SimpleNamespace(
        _deps=types.SimpleNamespace(
            work_dir=wd, approval_audit=lambda ev, d: seen.append((ev, d))),
        # D2（2026-10-16）：`_drive_handle_confirm` 的模型可见文案改经
        # `SubAgentPolicy.inject_messages` 取用（未配置 = 内置默认）——替身需
        # 给出真实容器（本用例断言的是分层与审计，不涉文案覆盖）。
        _policy=SubAgentPolicy(),
        _active={"subagent-1": {"type": "research"}},
        _wait_approval=lambda *a, **k: "timeout",          # 父侧始终不答
    )
    # 真实现（未绑定）+ 手动绑定 self —— 覆盖"降级前上报"这条真实调用链
    mgr._audit_approval_timeout = (
        lambda ev, _m=mgr: SubAgentApprovalService._audit_approval_timeout(_m, ev))
    sub_loop = _SubLoop()
    st = types.SimpleNamespace(sync_denied_notes=[])
    ev = types.SimpleNamespace(tool_name="shell_execute",
                               tool_arguments={"command": "echo hi"})

    SubAgentDriver._drive_handle_confirm(
        mgr, sub_loop, "subagent-1", ev, None, True, st)

    assert sub_loop.decisions == ["timeout"], \
        f"审批终态保真——超时不降级为 deny：{sub_loop.decisions}"
    assert seen == [(ev, "timeout")], f"平台层应上报 (event, timeout)：{seen}"
    assert not audit_path(wd).exists(), \
        "平台层不得落盘（零路径约定）——落盘是产品注入钩子的责任"
    assert st.sync_denied_notes, "既有'给模型的可恢复提示'不得丢"
    print("✅ 子代理超时（loop 仍 deny + 平台层只上报、不落盘）")


def test_subagent_timeout_audited_by_product_hook():
    """产品实现（`subagent_approval_audit`）经 `audited_decision` 单源落 `timeout`。"""
    from deeparche.orch.subagent import SubAgentDriver, SubAgentManager, SubAgentPolicy
    from deeparche.orch.subagent_approval import SubAgentApprovalService
    from deeparche.product.orch.approval import subagent_approval_audit

    wd = _ws()
    mgr = types.SimpleNamespace(
        _deps=types.SimpleNamespace(
            work_dir=wd, approval_audit=subagent_approval_audit(wd)),
        # D2（2026-10-16）：同上一用例——文案取用面需真实 policy 容器
        _policy=SubAgentPolicy(),
        _active={"subagent-1": {"type": "research"}},
        _wait_approval=lambda *a, **k: "timeout",
    )
    mgr._audit_approval_timeout = (
        lambda ev, _m=mgr: SubAgentApprovalService._audit_approval_timeout(_m, ev))
    sub_loop = _SubLoop()
    st = types.SimpleNamespace(sync_denied_notes=[])
    ev = types.SimpleNamespace(tool_name="shell_execute",
                               tool_arguments={"command": "echo hi"})

    SubAgentDriver._drive_handle_confirm(
        mgr, sub_loop, "subagent-1", ev, None, True, st)

    text = _log(wd)
    assert "timeout" in text and "shell_execute" in text, \
        f"超时须在审计里可辨（否则与用户拒绝同形）：{text!r}"

    # 未注入钩子（纯平台用法/裁剪面）⇒ 静默跳过，不抛
    SubAgentApprovalService._audit_approval_timeout(
        types.SimpleNamespace(_deps=types.SimpleNamespace()), ev)
    print("✅ 子代理超时审计（产品钩子经 audited_decision 落 timeout + 无钩子不抛）")


def test_assembly_injects_product_audit_hook():
    """装配点确实注入产品钩子——防"注入被误删 ⇒ 超时审计**静默失效**"。

    为什么用源码断言：真正的装配（`assemble_*`）要 loop/components/cfg 全套替身，
    成本远高于收益；本断言锁的是**契约**——装配点必须把钩子接上（与仓库既有
    契约守卫 `check_workdir_source` / `check_face_residue` 同风格）。
    """
    src = (pathlib.Path(code_dir) / "deeparche" / "product" / "orch"
           / "assembly.py").read_text(encoding="utf-8")
    assert "approval_audit=subagent_approval_audit(" in src, \
        "assembly 未把 subagent_approval_audit 注入 SubAgentDeps" \
        "（平台层超时事件将无人落审——静默失效）"
    print("✅ 装配注入（assembly 把产品审计钩子接入 SubAgentDeps）")


def test_pending_tick_resolves_exactly_once():
    """C3：shared tick 正常/异常/空态都只投递一次，异常按 deny。"""
    from deeparche.product.orch.approval_pending import run_pending_tick

    class _Mgr:
        def __init__(self):
            self.resolved = []

        def resolve_approval(self, aid, decision):
            self.resolved.append((aid, decision))

    class _Sub:
        def __init__(self, pending):
            self.pending = pending

        def collect_pending_approvals(self):
            return self.pending

    mgr = _Mgr()
    ev = object()
    run_pending_tick(_Sub([(mgr, "a1", ev, "src")]),
                     decide=lambda _ev, _src: "approve",
                     resolve=lambda m, aid, d: m.resolve_approval(aid, d))
    assert mgr.resolved == [("a1", "approve")], mgr.resolved

    def _boom(_ev, _src):
        raise RuntimeError("boom")

    run_pending_tick(_Sub([(mgr, "a2", ev, "src")]), decide=_boom,
                     resolve=lambda m, aid, d: m.resolve_approval(aid, d))
    assert mgr.resolved[-1] == ("a2", "deny"), mgr.resolved

    run_pending_tick(_Sub([]), decide=lambda _ev, _src: "approve",
                     resolve=lambda m, aid, d: m.resolve_approval(aid, d))
    assert [x[0] for x in mgr.resolved] == ["a1", "a2"], mgr.resolved
    print("✅ C3 pending tick：正常/异常各 resolve 1 次，空态不投递")


def test_audit_write_failure_warns_not_raises():
    """L-10：audit.log 写入失败必须 warn，不得抛出/改变决策。"""
    import warnings

    from deeparche.product.orch.approval import audited_decision

    wd = _ws()
    p = audit_path(wd)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.mkdir()  # audit.log 为目录 -> 写入失败

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = audited_decision(wd, "shell_execute", "approve",
                                  summary="x")
    assert result == "approve", "审计失败不得改变决策"
    assert any("日志写入失败" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    print("✅ audit 写入失败：warn 可见、决策不阻断")


def test_audit_summary_truncation_keeps_long_path_tail():
    """A3：摘要截断保留**首尾**——长路径尾部不得被 `[:120]` 整段截掉。

    此前 `audited_decision` 固定 `[:120]` ⇒ `--allow-workdir` 的审计摘要
    路径尾段（真正排查锚点）被截断。本用例钉住 head+tail 语义。
    """
    from deeparche.product.orch.approval import audited_decision

    wd = _ws()
    long_path = ("C:\\" + "\\".join(
        f"verylongdirectoryname{i:02d}" for i in range(5)) + "\\tmp_all")
    summary = f"--allow-workdir 显式授权未登记目录：{long_path}"
    assert len(summary) > 120, len(summary)
    audited_decision(wd, "workspace-trust", "allow-flag", summary=summary)
    line = next(ln for ln in _log(wd).splitlines() if "workspace-trust" in ln)
    mid = line.split("allow-flag | ", 1)[1].split(" | 审批人", 1)[0]
    assert len(mid) == 120, mid
    assert mid.startswith("--allow-workdir 显式授权"), mid
    assert "…" in mid, mid
    assert mid.endswith(long_path[-60:]), mid
    assert "tmp_all" in mid, mid
    print("✅ 审计摘要首尾截断（长路径尾部保留、head 仍可读）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_subagent_timeout_reported_not_written_by_platform_layer,
        test_subagent_timeout_audited_by_product_hook,
        test_assembly_injects_product_audit_hook,
        test_pending_tick_resolves_exactly_once,
        test_audit_write_failure_warns_not_raises,
        test_audit_summary_truncation_keeps_long_path_tail,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"approval_audit_gaps 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_audit_gaps 测试全部通过 ✅（{len(tests)} 项）")
