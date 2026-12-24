#!/usr/bin/env python3
"""R5 审批与工作区切换（2026-12-09）——CLI 侧行为锁。

覆盖（对应 PLAN-000409 §8 / OUT-000632 A1-A4）：

1. **local 审批面板字段**：`_make_turn_confirm` 的本地面板/弹窗接收
   `risk_line` / `model_reason` / `source`，与旧 CLI 面板一致
   （面板渲染单源 `render_request_lines`）。
2. **bus 身份来自事件**：总线发布用事件 `request_id`/`args_hash`
   （与 loop ticket 同源），**不**用展示字符串反查 `control.approvals()`
   ——同工具两条待批按事件身份精确命中；身份缺失 ⇒ 可见拒绝、不发布。
3. **`/cd` 类切换**：`_refresh_cli_projection` 用 live `work_dir` 重建
   审批呈现器与补全器；`CliControl.adopt` 后 `sessions()` 用新目录。

运行：python tests/test_r5_approval_workdir.py
"""

import io
import json
import os
import pathlib
import sys
import threading
import time

code_dir = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # noqa: E402

from deeparche.product.orch.approval_api import (                       # noqa: E402
    APPROVE, KIND_TOOL, FileApprovalBus,
)


class _PresentersStub:
    """审批展示方替身（只读注入——覆盖 resolve/local_unavailable）。"""

    PRESENTER_BUS = "bus"

    def __init__(self, effective: str) -> None:
        self._effective = effective

    def resolve(self, work_dir: str) -> object:
        return type("Plan", (), {"effective": self._effective})()

    def local_unavailable(self, plan: object) -> str | None:
        return None


def _answer_when_published(bus: FileApprovalBus, expected_id: str,
                           decision: str = APPROVE,
                           timeout: float = 20.0) -> dict:
    """后台线程：等到**指定 id** 的请求出现在总线就作答。"""
    seen: dict = {}

    def _run() -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for req in bus.list_pending():
                if req.request_id != expected_id:
                    continue
                seen["id"] = req.request_id
                bus.decide(req.request_id, decision, decider="test")
                return
            time.sleep(0.02)

    threading.Thread(target=_run, daemon=True).start()
    return seen


def test_local_panel_fields_and_source():
    """A1：本地面板/弹窗收到 risk_line、model_reason、source（旧 CLI 一致）。"""
    from deeparche.product.cli import approval_ui as aui

    wd = scratch_path("r5_panel_")
    captured = {"panel": None, "dialog": None}
    orig_presenters = aui._presenters_mod
    orig_panel = aui._print_tool_panel
    orig_dialog = aui._approval_dialog
    aui._presenters_mod = lambda: _PresentersStub("local")
    aui._print_tool_panel = (
        lambda *a: captured.__setitem__("panel", a))
    aui._approval_dialog = (
        lambda *a, **k: captured.__setitem__(
            "dialog", (a, k)) or "approve")
    try:
        from deeparche.product.api import ApprovalInfo
        confirm = aui._make_turn_confirm(None, wd)
        dec = confirm(ApprovalInfo(
            request_id="rid-local", args_hash="hash-local",
            session_id="sid-local", call_id="call-local",
            source="第 1 个 agent", tool_name="shell_execute",
            args_display='{"command": "echo hi"}',
            risk_line="low | 只读", model_reason="查看目录",
            system_reason="需审批", status="requested"))
    finally:
        aui._presenters_mod = orig_presenters
        aui._print_tool_panel = orig_panel
        aui._approval_dialog = orig_dialog

    assert dec == "approve", dec
    panel = captured["panel"]
    assert panel is not None, "本地面板必须打印（旧 CLI 行为）"
    tool_name, args_display, risk, sys_reason, model_reason, source = panel
    assert (tool_name, args_display) == (
        "shell_execute", '{"command": "echo hi"}'), panel
    assert risk == "low | 只读", panel
    assert sys_reason == "需审批", panel
    assert model_reason == "查看目录", panel
    assert source == "第 1 个 agent", panel
    assert captured["dialog"] is not None, "弹窗必须收到同源字段"
    d_args, d_kw = captured["dialog"]
    assert d_args[2] == "low | 只读" and d_args[3] == "需审批", d_args
    assert d_args[4] == "查看目录", d_args
    assert d_kw.get("source") == "第 1 个 agent", d_kw
    print("✅ A1 本地面板：risk_line/model_reason/source 与旧 CLI 同源")


def test_bus_uses_event_identity_not_display_strings():
    """A2：bus 发布用事件身份；同工具两条待批按 request_id 精确命中。"""
    from deeparche.product.api import ApprovalInfo
    from deeparche.product.cli import approval_ui as aui
    from deeparche.product.orch.approval_pending import (
        build_request, publish_request,
    )

    wd = scratch_path("r5_bus_")
    bus = FileApprovalBus(wd)
    # 两条同 tool_name / 同 args_display 的待批（展示串完全一样）
    old = build_request(
        kind=KIND_TOOL, tool_name="shell_execute",
        args_display='{"command": "echo hi"}', risk="",
        system_reason="旧请求", model_reason="", work_dir=wd,
        source="主代理", session_id="sid", call_id="call-old",
        request_id="req-old", args_hash="hash-old")
    publish_request(old)
    target = build_request(
        kind=KIND_TOOL, tool_name="shell_execute",
        args_display='{"command": "echo hi"}', risk="",
        system_reason="本条", model_reason="", work_dir=wd,
        source="第 1 个 agent", session_id="sid", call_id="call-target",
        request_id="req-target", args_hash="hash-target")
    publish_request(target)

    seen = _answer_when_published(bus, "req-target")

    class _Control:
        """`approvals()` 一旦被调用即证明仍在做展示串反查（A2 违规）。"""

        def approvals(self):                                   # noqa: D401
            raise AssertionError(
                "R5：审批总线不得用展示字符串反查 control.approvals()")

    orig_presenters = aui._presenters_mod
    aui._presenters_mod = lambda: _PresentersStub("bus")
    try:
        confirm = aui._make_turn_confirm(_Control(), wd)
        dec = confirm(ApprovalInfo(
            request_id="req-target", args_hash="hash-target",
            session_id="sid", call_id="call-target",
            source="第 1 个 agent", tool_name="shell_execute",
            args_display='{"command": "echo hi"}',
            system_reason="本条", status="requested"))
    finally:
        aui._presenters_mod = orig_presenters

    assert dec == APPROVE, dec
    assert seen.get("id") == "req-target", seen
    # 未命中的旧请求仍在（证明决策按身份精确路由，不是"任取一条"）
    pending = {r.request_id for r in bus.list_pending()}
    assert "req-old" in pending, pending
    assert "req-target" not in pending, pending
    print("✅ A2 bus 身份：事件 request_id/args_hash（同展示串两条精确命中）")


def test_bus_missing_identity_refuses_visibly():
    """A2/A5：bus 档缺事件身份 ⇒ 可见拒绝（不发总线、不反查）。"""
    from deeparche.product.api import ApprovalInfo
    from deeparche.product.cli import approval_ui as aui

    wd = scratch_path("r5_bus_missing_")
    prior = sys.stdout
    buf = io.StringIO()
    orig_presenters = aui._presenters_mod
    aui._presenters_mod = lambda: _PresentersStub("bus")
    try:
        sys.stdout = buf
        try:
            confirm = aui._make_turn_confirm(None, wd)
            dec = confirm(ApprovalInfo(
                tool_name="shell_execute",
                args_display='{"command": "x"}',
                system_reason="r", status="requested"))
        finally:
            sys.stdout = prior
    finally:
        aui._presenters_mod = orig_presenters
    assert dec == "deny", dec
    assert "缺少事件身份" in buf.getvalue(), buf.getvalue()
    assert not FileApprovalBus(wd).list_pending(), \
        "缺身份时不得发布总线请求"
    print("✅ A2/A5 缺事件身份 ⇒ 可见拒绝（不发总线、不按展示串兜底）")


def test_refresh_projection_rebinds_live_workdir():
    """A4：`_refresh_cli_projection` 用 live work_dir 重建审批/补全/命令面。"""
    from types import SimpleNamespace
    from deeparche.product.cli import approval_ui as aui
    from deeparche.product.cli.repl import _refresh_cli_projection

    old_dir = scratch_path("r5_old_")
    new_dir = scratch_path("r5_new_")
    made: list = []
    orig = aui._make_turn_confirm
    aui._make_turn_confirm = (
        lambda control, wd: made.append(wd) or (lambda *a, **k: "deny"))
    rebound: list = []

    class _Completer:
        def refresh_registry(self):
            pass

        def rebind(self, *, work_dir=None):
            rebound.append(work_dir)

    class _Control:
        # 模拟 `/cd` 后 adopt 已更新 live work_dir（CliControl.adopt 真源）
        work_dir = new_dir

        def startup(self):
            return SimpleNamespace(provider="p", model="m",
                                   context_window=8)

        def capabilities(self):
            return SimpleNamespace(commands=())

    env = SimpleNamespace(
        control=_Control(), work_dir=old_dir, startup=None, caps=None,
        completer=_Completer(),
        reload_toml_config=lambda wd: {"marker": wd})
    try:
        _refresh_cli_projection(env)
    finally:
        aui._make_turn_confirm = orig
    assert env.work_dir == new_dir, env.work_dir
    assert made == [new_dir], made
    assert rebound == [new_dir], rebound
    assert env.toml_config == {"marker": new_dir}, env.toml_config
    print("✅ A4 /cd 后投影：work_dir/审批呈现器/补全/toml 全部换新")


def test_cli_control_sessions_use_current_workdir():
    """A4：`CliControl.sessions` 使用 adopt 后的当前 work_dir（旧目录禁留）。"""
    from types import SimpleNamespace
    from deeparche.product.cli.control import CliControl
    from deeparche.product.harness import (
        PageResult, SessionPageMeta)

    wd_old = scratch_path("r5_sess_old_")
    wd_new = scratch_path("r5_sess_new_")
    calls: list = []

    class _SessionAPI:
        def list(self, work_dir, *, view="all", limit=50, cursor=None):
            calls.append(str(work_dir))
            return PageResult(
                items=(),
                page=SessionPageMeta(
                    kind="entity", has_more=False, next_cursor=None,
                    total=0, view=view, total_known=0))

    class _FakeService:
        session = _SessionAPI()

    ctl = object.__new__(CliControl)
    ctl.service = _FakeService()
    ctl.owner_id = "cli"
    ctl.work_dir = wd_old
    handle = SimpleNamespace(
        session_ref=SimpleNamespace(work_dir=wd_new, session_id="s-new",
                                    generation=2))
    ctl.adopt(handle)
    ctl.sessions()
    assert ctl.work_dir == wd_new, ctl.work_dir
    assert calls == [wd_new], calls
    print("✅ A4 control.sessions 使用 adopt 后的 live work_dir")


def test_cli_control_iter_sessions_pages_explicitly():
    """CLI 内部遍历显式走 cursor 分页（不依赖无界全量默认）。"""
    from types import SimpleNamespace
    from deeparche.product.cli.control import CliControl
    from deeparche.product.harness import (
        PageCursor, PageResult, SessionPageMeta)

    calls: list[tuple] = []

    class _PagedSessionAPI:
        def list(self, work_dir, *, view="all", limit=50, cursor=None):
            calls.append((str(work_dir), view, limit, cursor))
            if cursor is None:
                return PageResult(
                    items=("a",),
                    page=SessionPageMeta(
                        kind="entity", has_more=True,
                        next_cursor=PageCursor(
                            kind="keyset", value="tok-1",
                            direction="backward"),
                        total=2, view=view, total_known=2))
            assert cursor == "tok-1"
            return PageResult(
                items=("b",),
                page=SessionPageMeta(
                    kind="entity", has_more=False, next_cursor=None,
                    total=2, view=view, total_known=2))

    class _FakeService:
        session = _PagedSessionAPI()

    ctl = object.__new__(CliControl)
    ctl.service = _FakeService()
    ctl.work_dir = "/tmp/ws"
    rows = list(ctl.iter_sessions(view="all", limit=2))
    assert rows == ["a", "b"], rows
    assert calls == [
        ("/tmp/ws", "all", 2, None),
        ("/tmp/ws", "all", 2, "tok-1"),
    ], calls
    ctl.sessions()
    assert calls[-1][2] == 50, calls[-1]
    print("✅ A4 control.iter_sessions 显式 cursor 分页；默认有界 50")


def test_cli_control_event_targets_forwards():
    """`CliControl.event_targets` 只转发 harness event.targets（单源）。"""
    from types import SimpleNamespace

    from deeparche.product.cli.control import CliControl
    from deeparche.product.harness import EntityPageMeta, PageResult

    calls: list = []

    class _EventAPI:
        def targets(self, handle, *, limit=100, before_seq=None):
            calls.append((handle, limit, before_seq))
            return PageResult(
                items=(),
                page=EntityPageMeta(
                    kind="entity", has_more=False, next_cursor=None))

    class _FakeService:
        event = _EventAPI()

    ctl = object.__new__(CliControl)
    ctl.service = _FakeService()
    handle = SimpleNamespace(session_ref=SimpleNamespace(session_id="s"))
    ctl.handle = handle
    page = ctl.event_targets(limit=25, before_seq=7)
    assert isinstance(page, PageResult)
    assert page.items == () and page.page.has_more is False
    assert calls == [(handle, 25, 7)], calls
    print("✅ CliControl.event_targets 转发 harness 单源")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_local_panel_fields_and_source,
        test_bus_uses_event_identity_not_display_strings,
        test_bus_missing_identity_refuses_visibly,
        test_refresh_projection_rebinds_live_workdir,
        test_cli_control_sessions_use_current_workdir,
        test_cli_control_iter_sessions_pages_explicitly,
        test_cli_control_event_targets_forwards,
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
        print(f"\nR5 审批/工作区测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nR5 审批/工作区测试全部通过 ✅（{len(tests)} 项）")
