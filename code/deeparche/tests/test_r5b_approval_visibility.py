#!/usr/bin/env python3
"""R5b 审批可见性残余（2026-12-09）——两处行为锁。

覆盖（OUT-000637 A1-A3 / REVIEW-000659）：

1. **主代理本地面板来源**：`_make_turn_confirm` local 分支对空 `source`
   回退 `"主代理"`——面板与弹窗同值（旧 CLI 文案 `安全审批（主代理）`
   与 `申请方: 主代理`）。
2. **子代理运行状态提示**：既有 `background_runner.tick` 内经交互面
   `notice` 即时通道输出 `⟳ 子代理运行中: id（type）`；10s 节流；
   无活跃子代理不输出；服务面（notice 未接线）静默（不在 service 层
   print）；回合内（active decider）与回合间（仅会话级 decider）均可见。

运行：python tests/test_r5b_approval_visibility.py
"""

import io
import pathlib
import sys
import time

code_dir = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # noqa: E402


class _PresentersStub:
    """审批展示方替身（只读注入——固定 local 档）。"""

    PRESENTER_BUS = "bus"

    def resolve(self, work_dir: str) -> object:
        return type("Plan", (), {"effective": "local"})()

    def local_unavailable(self, plan: object) -> str | None:
        return None


class _FakeTty:
    """最小 TTY 替身（`_approval_dialog` 只调用 isatty）。"""

    def isatty(self) -> bool:
        return True

    def write(self, *args: object) -> None:
        pass

    def flush(self) -> None:
        pass


def test_main_agent_local_panel_source_is_labeled():
    """A1：主代理本地面板/弹窗来源为"主代理"（旧 CLI 文案）。"""
    from deeparche.product.api import ApprovalInfo
    from deeparche.product.cli import approval_ui as aui

    wd = scratch_path("r5b_main_")
    captured = {"panel": None, "title": None, "text": None}
    orig = (aui._presenters_mod, aui._print_tool_panel,
            aui._build_button_dialog, sys.stdin, sys.stdout)

    class _Dialog:
        def run(self) -> str:
            return "approve"

    def _fake_build(title, text, buttons, letters):
        captured["title"] = title
        captured["text"] = text
        return _Dialog()

    aui._presenters_mod = lambda: _PresentersStub()
    aui._print_tool_panel = (
        lambda *a: captured.__setitem__("panel", a))
    aui._build_button_dialog = _fake_build
    sys.stdin = _FakeTty()
    sys.stdout = _FakeTty()
    try:
        confirm = aui._make_turn_confirm(None, wd)
        dec = confirm(ApprovalInfo(
            tool_name="shell_execute",
            args_display='{"command": "echo hi"}',
            system_reason="需审批", status="requested"))
    finally:
        (aui._presenters_mod, aui._print_tool_panel,
         aui._build_button_dialog, sys.stdin, sys.stdout) = orig

    assert dec == "approve", dec
    panel = captured["panel"]
    assert panel is not None, "本地面板必须打印（旧 CLI 行为）"
    assert panel[-1] == "主代理", panel
    assert captured["title"] == "安全审批（主代理）", captured["title"]
    assert "申请方: 主代理" in (captured["text"] or ""), captured["text"]
    print("✅ A1 主代理本地面板/弹窗来源 = 主代理（面板与弹窗同值）")


class _FakeSubMgr:
    """子代理管理器替身（只读 active / 空 pending）。"""

    def __init__(self, active: list[dict] | None = None) -> None:
        self.active = list(active or [])
        self.resolved: list[tuple[str, str]] = []

    def collect_pending_approvals(self) -> list:
        return []

    def list_active(self) -> list[dict]:
        return list(self.active)

    def resolve_approval(self, aid: str, decision: str) -> bool:
        self.resolved.append((aid, decision))
        return True


class _Manager:
    """最小 manager：`SessionRuntime` 委托面所需字段（无真实装配）。"""

    def __init__(self, sub: _FakeSubMgr) -> None:
        self._subagent_mgr = sub
        self._session_decider = lambda ev: "deny"
        self._active_decider = None
        self._status_notice = None
        self._status_at = 0.0
        self.on_approval = None


def _tick(manager: _Manager):
    from deeparche.product.api.runtime import SessionRuntime
    return SessionRuntime(manager)


def test_subagent_running_notice_throttle_content_scope():
    """A2/A3：⟳ 提示内容/10s 节流/无活跃不打印/回合间可见。"""
    sub = _FakeSubMgr([{"subagent_id": "sub-1", "type": "researcher"}])
    mgr = _Manager(sub)
    lines: list[tuple[str, str]] = []
    mgr._status_notice = lambda text, level="info": lines.append((text, level))
    sr = _tick(mgr)

    # 回合内：active decider 在场 + 有活跃子代理 ⇒ 首 tick 立即提示
    mgr._active_decider = lambda ev: "deny"
    sr._tick_subagent_approvals()
    assert len(lines) == 1, lines
    text, level = lines[0]
    assert "⟳ 子代理运行中" in text, text
    assert "sub-1（researcher）" in text, text
    assert level == "dim", level

    # 10s 窗口内重复 tick：节流（不刷屏）
    sr._tick_subagent_approvals()
    assert len(lines) == 1, lines

    # 超过 10s：再次提示
    mgr._status_at = time.monotonic() - 10.01
    sr._tick_subagent_approvals()
    assert len(lines) == 2, lines

    # 无活跃子代理：不打印（即使节流窗口已过）
    sub.active = []
    mgr._status_at = time.monotonic() - 10.01
    sr._tick_subagent_approvals()
    assert len(lines) == 2, lines

    # 回合间：回合 decider 已清空，仅会话级 decider —— 提示仍可见
    mgr._active_decider = None
    sub.active = [{"subagent_id": "sub-2", "type": "worker"}]
    mgr._status_at = time.monotonic() - 10.01
    sr._tick_subagent_approvals()
    assert len(lines) == 3, lines
    assert "sub-2（worker）" in lines[-1][0], lines[-1]

    # 服务面：notice 未接线 ⇒ 静默（不得 print）
    mgr._status_notice = None
    mgr._status_at = time.monotonic() - 10.01
    buf = io.StringIO()
    prior = sys.stdout
    sys.stdout = buf
    try:
        sr._tick_subagent_approvals()
    finally:
        sys.stdout = prior
    assert buf.getvalue() == "", buf.getvalue()
    print("✅ A2/A3 ⟳ 内容/10s 节流/无活跃不打印/回合间可见/服务面静默")


def test_turn_notice_channel_feeds_status_tick():
    """A3：回合 `notice` 回调经既有 tick 复用（回合内即时可见链路）。"""
    from deeparche.product.api.runtime import SessionRuntime

    class _Result:
        final_content = ""

    class _Session(SessionRuntime):
        """只验 `_queue_user_text` 的 notice 捕获——回合本体用空替身。"""

        def _run_turn(self, *args, **kwargs):
            return _Result()

        def flush_boundary(self) -> list:
            return []

    sub = _FakeSubMgr([{"subagent_id": "sub-9", "type": "worker"}])
    mgr = _Manager(sub)
    lines: list[tuple[str, str]] = []
    notice = lambda text, level="info": lines.append((text, level))  # noqa: E731
    sr = _Session(mgr)

    sr._queue_user_text({"task": "x", "source": "task",
                         "emit": None, "notice": notice})
    assert mgr._status_notice is notice, mgr._status_notice

    sr._tick_subagent_approvals()
    assert len(lines) == 1, lines
    assert "⟳ 子代理运行中" in lines[0][0], lines
    print("✅ A3 回合 notice 通道 = 状态提示单源（无第二 tick/扫描源）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_main_agent_local_panel_source_is_labeled,
        test_subagent_running_notice_throttle_content_scope,
        test_turn_notice_channel_feeds_status_tick,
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
        print(f"\nR5b 审批可见性测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nR5b 审批可见性测试全部通过 ✅（{len(tests)} 项）")
