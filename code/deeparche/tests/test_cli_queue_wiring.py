#!/usr/bin/env python3
"""批5 S2/S3 CLI 队列接线测试（2026-09-22）。

机械证明「CLI 经队列」：
1. `install_cli_input_queue` 安装幂等 + 四类 handler 就位；
2. user_text → `_run_user_turn`（既有回合路径）；
3. command → `_dispatch_business_command`；request_run → **入队后续 user_text**
   （FIFO——命令语义=输入一轮）；
4. confirm_router → 队列 control → `resolve_confirm_interactive`（单源）且
   返回值回传；
5. cancel_router → 队列 control → `loop.cancel` + 子代理级联；
6. 审计事件带 source（input_queue_events）。

运行：python tests/test_cli_queue_wiring.py
"""

import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

import deeparche.product.cli.approval_ui as approval_ui  # noqa: E402
import deeparche.product.cli.repl as repl_mod  # noqa: E402
from deeparche.product.cli.queue_wiring import install_cli_input_queue  # noqa: E402
from deeparche.product.orch.input_queue import (  # noqa: E402
    KIND_CANCEL,
    KIND_COMMAND,
    KIND_CONFIRM,
    KIND_USER_TEXT,
)


def test_install_and_user_command_routing():
    """安装幂等 + user_text/command 路由 + request_run 后续入队（FIFO）。"""
    calls: list[tuple] = []
    seen_kw: list[dict] = []
    real_turn = repl_mod._run_user_turn
    real_cmd = repl_mod._dispatch_business_command
    repl_mod._run_user_turn = lambda env, text, **kw: (
        calls.append(("turn", text)), seen_kw.append(kw), "continue")[2]
    repl_mod._dispatch_business_command = lambda env, text: (
        calls.append(("cmd", text)), "/follow-up")[1]
    try:
        env = SimpleNamespace()
        q = install_cli_input_queue(env)
        assert install_cli_input_queue(env) is q, "安装应幂等"
        assert env.input_queue is q and env.confirm_router and env.cancel_router
        r = q.enqueue(KIND_USER_TEXT, {"text": "hi"}, source="cli")
        assert r.accepted
        q.process_all()
        assert calls == [("turn", "hi")], calls
        # 0.26.1：入队时刻 ts 透传（用户消息 ts 单源——handler 透传 payload ts）
        assert seen_kw and seen_kw[0].get("user_ts") == r.ts and r.ts, seen_kw
        # 命令 → request_run 后续（handler 内再入队——同一 process_all 消费）
        r2 = q.enqueue(KIND_COMMAND, {"text": "/agent plan"}, source="cli")
        assert r2.accepted
        q.process_all()
        assert calls[1:] == [("cmd", "/agent plan"), ("turn", "/follow-up")], calls
        # 审计事件带 source
        assert any(p.get("source") == "cli"
                   for _, e, p in env.input_queue_events if e == "enqueue")
    finally:
        repl_mod._run_user_turn = real_turn
        repl_mod._dispatch_business_command = real_cmd
    print("✅ 安装/幂等 + user_text·command 路由 + request_run 后续 FIFO")


def test_confirm_and_cancel_routing():
    """confirm_router → 单源交互；cancel_router → loop.cancel + 子代理级联。"""
    real_resolve = approval_ui.resolve_confirm_interactive
    seen: list[tuple] = []
    approval_ui.resolve_confirm_interactive = lambda ev, loop, **kw: (
        seen.append((ev, loop, kw)), "approve")[1]
    try:
        env = SimpleNamespace(work_dir=r"E:\fake\workspace")
        q = install_cli_input_queue(env)
        ev, loop = object(), object()
        decision = env.confirm_router(ev, loop)
        assert decision == "approve", decision
        assert seen and seen[0][0] is ev and seen[0][1] is loop
        # T3-P2 追补回归：审批**落点与会话同源**——此前不传 work_dir ⇒ 展示单源
        # 回退 cwd；会话 work_dir 与 cwd 不一致时，asks 落在 cwd 而 `/pending`
        # 读会话目录 ⇒ 同一会话里也"看不到自己的待批"（实测复现的根因）。
        assert seen[0][2].get("work_dir") == r"E:\fake\workspace", \
            f"confirm 路由必须透传会话 work_dir：{seen[0][2]!r}"
        assert any(p.get("kind") == KIND_CONFIRM
                   for _, e, p in env.input_queue_events if e == "control")
    finally:
        approval_ui.resolve_confirm_interactive = real_resolve

    env2 = SimpleNamespace()
    q2 = install_cli_input_queue(env2)
    cancelled: list[str] = []

    class _Loop:
        def cancel(self):
            cancelled.append("loop")

    class _Mgr:
        def cancel_all_subagents(self):
            cancelled.append("subagents")

    q2.enqueue(KIND_CANCEL, {"loop": _Loop(), "subagent_mgr": _Mgr()},
               source="cli")
    assert cancelled == ["loop", "subagents"], cancelled
    print("✅ confirm 单源路由 + cancel 回路（loop.cancel + 级联）")


if __name__ == "__main__":
    tests = [test_install_and_user_command_routing,
             test_confirm_and_cancel_routing]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nCLI 队列接线测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\nCLI 队列接线测试全部通过 ✅（{len(tests)} 项）")
