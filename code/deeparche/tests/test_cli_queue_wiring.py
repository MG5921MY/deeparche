#!/usr/bin/env python3
"""CLI 输入路由（T5：Harness turn/command 单源，无 CLI 私有队列）。

历史：旧 `install_cli_input_queue` 在 CLI 侧建 InputQueue 并把业务文本/
命令/确认/取消装进第二队列。T5 后 CLI 直接调用：
- `env.control.turn_stream(...)`（用户文本回合）
- `env.control.command(...)`（业务命令）
- `env.control.cancel()`（取消）

本测试锁定：
1. CLI 不再 import/安装 InputQueue（无第二 queue/parser/runtime）；
2. `_dispatch_business_command` 恰调用一次 Harness command，并透传回调；
3. `_run_user_turn` 恰调用一次 Harness turn.stream；
4. 命令 request_run 直接驱动下一轮（不重入 CLI 队列）。

运行：python tests/test_cli_queue_wiring.py
"""

import ast
import io
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

code_dir = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.product.harness import (  # noqa: E402
    CommandOutcome,
    CommandResultInfo,
    MediaBuildInfo,
    MediaCapabilities,
)
from deeparche.product.cli import repl  # noqa: E402

CLI_DIR = Path(code_dir) / "deeparche" / "product" / "cli"


def test_cli_has_no_private_input_queue() -> None:
    """CLI 源码不得再安装/持有 InputQueue（单队列 = Harness 会话队列）。"""
    offenders: list[str] = []
    for path in CLI_DIR.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for token in ("install_cli_input_queue", "InputQueue",
                      "queue_wiring"):
            if token in text:
                offenders.append(f"{path.name}:{token}")
    assert not offenders, f"CLI 仍持有私有队列引用: {offenders}"
    print("✅ CLI 无第二输入队列（turn/command 直连 Harness）")


def test_command_routes_through_harness_once() -> None:
    """业务命令恰一次 Harness command；confirm/select/render 回调透传。"""
    calls: list[dict] = []

    class _Ctl:
        def command(self, text, **kwargs):
            calls.append({"text": text, **kwargs})
            return CommandOutcome(
                ok=True, request_run="next-turn",
                last_command_result=CommandResultInfo(ok=True))

        def cost_summary(self, **_kwargs):
            return ""

    env = SimpleNamespace(
        control=_Ctl(), work_dir=tempfile.mkdtemp(prefix="cli_route_"),
        args=SimpleNamespace(verbose=False), history=None,
        context_window=None)
    with mock.patch.object(repl, "_cli_select_adapter", lambda *_a: None), \
            mock.patch.object(repl, "_cli_render_history_adapter",
                              lambda *_a: None), \
            mock.patch.object(repl, "_make_confirm", lambda *_a: None), \
            redirect_stdout(io.StringIO()):
        request_run = repl._dispatch_business_command(env, "/cost")
    assert request_run == "next-turn"
    assert len(calls) == 1 and calls[0]["text"] == "/cost", calls
    assert {"emit", "confirm", "select", "render_history"} <= set(calls[0]), \
        calls[0]
    print("✅ 业务命令经 Harness command 一次（request_run 直驱下一轮）")


def test_turn_routes_through_harness_once() -> None:
    """用户文本恰一次 Harness turn.stream；无 CLI enqueue/process_all。"""
    streams: list[dict] = []

    class _Ctl:
        def __init__(self) -> None:
            self.service = SimpleNamespace(
                media=SimpleNamespace(
                    build=lambda **_kwargs: MediaBuildInfo()))

        def turn_stream(self, text, **kwargs):
            streams.append({"text": text, **kwargs})
            return iter(())

        def capabilities(self):
            return SimpleNamespace(media=MediaCapabilities())

        def cost_summary(self, **_kwargs):
            return ""

    env = SimpleNamespace(
        control=_Ctl(), args=SimpleNamespace(verbose=False),
        work_dir=tempfile.mkdtemp(prefix="cli_turn_route_"),
        history=None, executing={"flag": False, "force_exit": False,
                                 "cancel_sent": False},
        context_window=None,
        confirm_handler=None, _paste_parts=[])
    with redirect_stdout(io.StringIO()):
        result = repl._run_user_turn(env, "hello")
    assert result == "continue"
    assert len(streams) == 1 and streams[0]["text"] == "hello", streams
    assert "on_approval" in streams[0], streams[0]
    print("✅ 用户回合经 Harness turn.stream 一次（无 CLI 私有队列）")


def test_maybe_continue_defers_to_pending_user_input() -> None:
    """B7（R4b）：待处理用户输入/审批 ⇒ 不抢跑续跑，并通知来源。

    队列里同时有 `source=cli` 用户待办与 `source=continuation` 续跑条目 ⇒
    `_maybe_continue` 必须返回 None、不消费 continuation、来源收到用户活动
    通知（goal 据此暂停）；待处理审批同理。
    """
    removed: list[str] = []
    notified: list[str] = []

    class _Ctl:
        def __init__(self, pending: tuple, approvals: tuple = ()) -> None:
            self.pending = pending
            self.approval_rows = approvals

        def iter_queue_items(self):
            return iter(
                SimpleNamespace(**row) if isinstance(row, dict) else row
                for row in self.pending)

        def queue_remove(self, item_id: str) -> bool:
            removed.append(item_id)
            return True

        def iter_approvals(self):
            return iter(self.approval_rows)

        def user_activity(self, *, reason: str = "") -> tuple:
            notified.append(reason)
            return ("目标 G-1 已暂停（检测到待处理用户输入）",)

    continuation_row = {
        "item_id": "in-cont", "text": "CAPTURE-NEXT",
        "source": "continuation", "interval_s": 0.0,
    }
    user_row = {"item_id": "in-user", "text": "用户先说话",
                "source": "cli", "interval_s": 0.0}
    buffer = io.StringIO()
    with mock.patch.object(repl.time, "sleep",
                           side_effect=AssertionError("B7 不得进入续跑等待")), \
            redirect_stdout(buffer):
        got = repl._maybe_continue(SimpleNamespace(control=_Ctl(
            (user_row, continuation_row))))
    assert got is None, got
    assert removed == [], f"用户待办在 ⇒ 不得消费 continuation：{removed}"
    assert notified and "用户输入" in notified[0], notified
    assert "已暂停" in buffer.getvalue()

    # 审批待处理（队列只有 continuation）⇒ 同样不续跑
    removed.clear()
    notified.clear()
    with mock.patch.object(repl.time, "sleep",
                           side_effect=AssertionError("B7 不得进入续跑等待")), \
            redirect_stdout(io.StringIO()):
        got = repl._maybe_continue(SimpleNamespace(control=_Ctl(
            (continuation_row,), ({"request_id": "r1"},))))
    assert got is None and removed == [], (got, removed)
    assert notified and "审批" in notified[0], notified
    print("✅ B7 用户优先（待办/审批存在 ⇒ 不抢跑续跑 + 来源通知）")


def test_repl_drains_boundary_before_prompt() -> None:
    """P1-1（R4b）：空闲期边界行在**下一提示前**展示（旧输入前 drain）。

    回合结束后后台结果/能力变更不得等到下一次回合收尾才出现：主循环每轮
    在取输入之前调用 Harness `turn.boundary`（复用 `flush_turn_boundary`），
    幂等——第二次为空不重复打印。
    """
    buffer = io.StringIO()
    seen_at_prompt: list[bool] = []

    class _Ctl:
        def __init__(self) -> None:
            self.boundary_calls = 0

        def iter_queue_items(self):
            return iter(())

        def queue_remove(self, item_id: str) -> bool:
            return True

        def iter_approvals(self):
            return iter(())

        def boundary(self) -> tuple:
            self.boundary_calls += 1
            if self.boundary_calls == 1:
                return (("background", "[后台任务 bg-1 完成] 结果 X"),)
            return ()

        def close(self) -> None:
            pass

    class _Prompt:
        def __init__(self) -> None:
            self.values = ["/quit"]

        def prompt(self, *args, **kwargs) -> str:
            seen_at_prompt.append("后台任务 bg-1 完成" in buffer.getvalue())
            return self.values.pop(0) if self.values else "/quit"

    control = _Ctl()
    env = SimpleNamespace(
        control=control, args=SimpleNamespace(verbose=False),
        work_dir=tempfile.mkdtemp(prefix="cli_drain_"), history=None,
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        prompt_session=_Prompt(), completer=None, input_history=None,
        confirm_handler=None,
        _paste_attachments=[], _known_paste_paths=set())
    with patch.object(repl, "_detect_clipboard_image", lambda: None), \
            redirect_stdout(buffer):
        repl._repl_loop(env)
    out = buffer.getvalue()
    assert "后台任务 bg-1 完成" in out, out
    assert seen_at_prompt == [True], seen_at_prompt
    assert control.boundary_calls == 1, control.boundary_calls
    print("✅ 空闲期 boundary 在提示前 drain（Harness turn.boundary 幂等）")


def test_repl_notifies_user_activity_once_before_dispatch() -> None:
    """P0-1（R4c）：任何非空输入都先通知 B7 来源一次，再分发命令（旧 CLI 同位置）。

    旧 CLI 在读取输入后、本地/业务命令分发前调用 `_notify_user_activity`；
    新实现此前只在 `source="cli"` 回合由运行时通知 ⇒ 业务/本地/未知命令
    不触发 B7。修法：REPL 在 `_record_cli_input` 后统一通知一次，运行时
    删除 cli 回合通知（保持单次）。
    """
    order: list[str] = []
    notified: list[str] = []
    commands: list[str] = []

    class _Ctl:
        def __init__(self) -> None:
            self.work_dir = tempfile.mkdtemp(prefix="cli_b7_")

        def iter_queue_items(self):
            return iter(())

        def iter_approvals(self):
            return iter(())

        def boundary(self) -> tuple:
            return ()

        def user_activity(self, *, reason: str = "") -> tuple:
            notified.append(reason)
            order.append("notify")
            return ("目标 G-1 已暂停",)

        def command(self, text, **_kwargs):
            commands.append(text)
            order.append("command")
            return CommandOutcome(
                ok=True, last_command_result=CommandResultInfo(ok=True))

        def cost_summary(self, **_kwargs):
            return ""

        def close(self) -> None:
            pass

    class _Prompt:
        def __init__(self) -> None:
            self.values = ["/model", "/clear", "/zzz-unknown", "hello",
                           "/quit"]

        def prompt(self, *args, **kwargs) -> str:
            return self.values.pop(0) if self.values else "/quit"

    env = SimpleNamespace(
        control=_Ctl(), args=SimpleNamespace(verbose=False),
        work_dir=tempfile.mkdtemp(prefix="cli_b7_env_"), history=None,
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        prompt_session=_Prompt(), completer=None, input_history=None,
        confirm_handler=None, context_window=None,
        _paste_attachments=[], _known_paste_paths=set())
    ran: list[str] = []

    def _fake_run(env_, text, **_kwargs):
        ran.append(text)
        return "continue"

    with patch.object(repl, "_run_user_turn", _fake_run), \
            patch.object(repl, "_detect_clipboard_image", lambda: None), \
            patch.object(repl.os, "system", lambda *_a: 0), \
            patch.object(repl, "_make_confirm", lambda *_a: None), \
            redirect_stdout(io.StringIO()):
        repl._repl_loop(env)
    # 4 个非空输入（业务/本地/业务未知/普通）各通知一次；/quit 也先通知。
    assert len(notified) == 5, notified
    assert all(r == "检测到用户新输入/命令" for r in notified), notified
    # 业务命令分发前已通知（顺序锁：notify 在 command 之前）。
    assert order[:2] == ["notify", "command"], order
    assert commands == ["/model", "/zzz-unknown"], commands
    assert ran == ["hello"], ran
    print("✅ B7：业务/本地/未知/普通输入各自在分发前通知一次")


def test_task_runner_uses_task_source_and_notice() -> None:
    """P0-2（R4c）：`_run_task` 传 `source="task"` + 即时 notice。

    `--task` 不是 REPL 续跑来源：运行时不得 interval/入队 continuation；
    且边界提示经 notice 即时通道（不等回合收尾）。
    """
    from deeparche.product.cli import tasks as tasks_mod

    streams: list[dict] = []

    class _Ctl:
        def __init__(self) -> None:
            self.session_id = "ses-task"
            self.service = SimpleNamespace(
                media=SimpleNamespace(
                    build=lambda **_kwargs: MediaBuildInfo()))

        def turn_stream(self, text, **kwargs):
            streams.append({"text": text, **kwargs})
            return iter(())

        def capabilities(self):
            return SimpleNamespace(media=MediaCapabilities())

        def cost_summary(self, **_kwargs):
            return ""

        def close(self) -> None:
            pass

    env = SimpleNamespace(
        control=_Ctl(), args=SimpleNamespace(verbose=False),
        work_dir=tempfile.mkdtemp(prefix="cli_task_src_"), history=None,
        startup=None, toml_config={}, _paste_parts=[])
    with redirect_stdout(io.StringIO()):
        tasks_mod._run_task(env, "一次任务")
    assert len(streams) == 1, streams
    assert streams[0]["source"] == "task", streams[0]
    assert streams[0].get("notice") is tasks_mod._cli_emit, streams[0]
    print("✅ task 回合 source=task + notice 即时通道（不进续跑队列）")


def main() -> None:
    setup_stdout()
    tests = [
        test_cli_has_no_private_input_queue,
        test_command_routes_through_harness_once,
        test_turn_routes_through_harness_once,
        test_maybe_continue_defers_to_pending_user_input,
        test_repl_drains_boundary_before_prompt,
        test_repl_notifies_user_activity_once_before_dispatch,
        test_task_runner_uses_task_source_and_notice,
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
    if failed:
        print(f"\nCLI 输入路由测试失败 ❌（"
              f"{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"\nCLI 输入路由测试全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
