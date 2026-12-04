#!/usr/bin/env python3
"""`--task` 与命令面共用同一会话 env/context/loop/journal（F12.1/F20）。

历史背景：旧 `_run_task_stateful` 曾在 task 内构建局部 messages/context，
导致同 session_id 下 `/diff` `/revert` 视图分叉；F12/F12.1 已把 CLI task
收敛为 `_run_task(env, ...)` 输入/展示适配，F20 删除 stateful primitive。

当前守卫（结构锁）：
1. 命令后 `sync_cli_runtime` 从 command_ctx 回写 env/ctx_ref/loop_ref；
2. CLI task 只调用 `_run_task(env, ...)`；
3. CLI/tasks 中不存在 `_run_task_stateful` / rebind 第二收口。

运行：python tests/test_task_session_shared_log.py
"""

import ast
import os
import sys
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from deeparche.product.cli.tasks import sync_cli_runtime  # noqa: E402

TASKS_PY = os.path.join(code_dir, "deeparche", "product", "cli", "tasks.py")
MAIN_PY = os.path.join(code_dir, "deeparche", "product", "cli", "main.py")


def _parse(path: str) -> ast.Module:
    with open(path, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def test_sync_cli_runtime_uses_command_ctx_as_truth() -> None:
    """命令后的 CLI 引用必须来自 command_ctx（同一 context/journal）。"""
    loop, context = object(), object()
    tools = object()
    ctx = SimpleNamespace(loop=loop, context=context, tools=tools,
                          messages_log=[], current_session_id="s1",
                          cost_tracker=object(), agent_prompt_text="old",
                          hot_reload_ref=None)
    ctx_ref = {"ctx": None, "command_ctx": None, "session_id": "old"}
    loop_ref = {"loop": None, "registry": None}
    components = SimpleNamespace(context=None)
    env = SimpleNamespace(command_ctx=ctx, ctx_ref=ctx_ref,
                          loop_ref=loop_ref, components=components,
                          master_tools=object(), loop=None, context=None,
                          current_session_id="", messages_log=[],
                          cost_tracker=None, tools=None)
    sync_cli_runtime(env)
    assert env.loop is loop and env.context is context
    assert env.current_session_id == "s1" and env.tools is tools
    assert ctx_ref["ctx"] is context and ctx_ref["command_ctx"] is ctx
    assert loop_ref["loop"] is loop and loop_ref["registry"] is env.master_tools
    assert components.context is context
    print("✅ 命令运行引用统一回写 command_ctx + ctx_ref/loop_ref")


def test_script_mode_uses_shared_task_adapter() -> None:
    """CLI task 只走 `_run_task(env, ...)`；不得调用 stateful/rebind 第二收口。"""
    src = Path(MAIN_PY).read_text(encoding="utf-8")
    assert "_run_task_stateful" not in src, "CLI 不得调用 task-local stateful runtime"
    assert "rebind_task_runtime" not in src, "CLI 不得保留第二 rebind 收口"
    tree = _parse(MAIN_PY)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef)
               and n.name == "_run_plan"), None)
    assert fn is not None, "未找到 _run_plan"
    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call)
             and getattr(n.func, "id", "") == "_run_task"]
    assert calls, "task 步未调用共享 _run_task"
    assert any(isinstance(n.args[0], ast.Name) and n.args[0].id == "env"
               for n in calls if n.args), "task 未从同一 env 取运行引用"
    tasks_src = Path(TASKS_PY).read_text(encoding="utf-8")
    assert "_run_task_stateful" not in tasks_src, "stateful primitive 必须删除"
    assert "messages_log = env.messages_log" in tasks_src
    assert "context = env.context" in tasks_src and "loop = env.loop" in tasks_src
    assert "run_turn(" in tasks_src, "_run_task 应调用唯一 turn executor"
    print("✅ CLI task 使用共享 _run_task(env)；无 stateful/rebind 第二收口")


def test_script_mode_passes_env_messages_log() -> None:
    """task 共享适配必须直接持有 env 的 messages_log（不建局部日志）。"""
    tree = _parse(MAIN_PY)
    call = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "_run_task"), None)
    assert call is not None, "未找到共享 _run_task 调用"
    assert call.args and isinstance(call.args[0], ast.Name)
    assert call.args[0].id == "env", ast.unparse(call.args[0])
    print("✅ CLI task 直接使用 env.messages_log（无 task-local 日志）")


def main() -> None:
    setup_stdout()
    tests = [
        test_sync_cli_runtime_uses_command_ctx_as_truth,
        test_script_mode_uses_shared_task_adapter,
        test_script_mode_passes_env_messages_log,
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
        print(f"task_session_shared_log 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"task_session_shared_log 测试全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
