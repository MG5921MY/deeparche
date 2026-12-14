#!/usr/bin/env python3
"""`--task` 与命令面共用同一 Harness 会话（T5）。

历史背景：旧 `_run_task_stateful` 曾在 task 内构建局部 messages/context，
导致同 session_id 下视图分叉。T5 后 CLI task 与 REPL 共用同一
`CliControl` 活动句柄（`turn.stream` 单源），不存在第二 runtime/日志。

当前守卫（结构锁）：
1. CLI task 只调用 `_run_task(env, ...)`；
2. `_run_task` 经 `env.control.turn_stream` 驱动同一会话句柄；
3. tasks.py 不持有 session_mgr/loop/context/messages_log（无第二日志源）。

运行：python tests/test_task_session_shared_log.py
"""

import ast
import os
import sys
from pathlib import Path

code_dir = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

TASKS_PY = os.path.join(code_dir, "deeparche", "product", "cli", "tasks.py")
MAIN_PY = os.path.join(code_dir, "deeparche", "product", "cli", "main.py")


def _parse(path: str) -> ast.Module:
    with open(path, encoding="utf-8") as fh:
        return ast.parse(fh.read())


def test_task_uses_harness_control_turn_stream() -> None:
    """task 必须经 `env.control.turn_stream`（同一活动句柄）驱动回合。"""
    tree = _parse(TASKS_PY)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef)
               and n.name == "_run_task"), None)
    assert fn is not None, "未找到 _run_task"
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
    stream_calls = [
        n for n in calls
        if isinstance(n.func, ast.Attribute)
        and n.func.attr == "turn_stream"
    ]
    assert stream_calls, "_run_task 必须调用 control.turn_stream"
    consume_calls = [
        n for n in calls
        if getattr(n.func, "id", "") == "consume_turn"]
    assert consume_calls, "_run_task 必须经 consume_turn 展示消费"
    print("✅ CLI task 经 env.control.turn_stream（Harness 单源回合）")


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
    for banned in ("_run_task_stateful", "session_mgr", "run_turn(",
                   "env.messages_log", "env.loop", "env.context"):
        assert banned not in tasks_src, f"tasks.py 不得持有内部运行对象: {banned}"
    print("✅ CLI task 使用共享 _run_task(env)；无 stateful/内部运行对象")


def test_script_mode_passes_env_handle() -> None:
    """task 共享适配必须直接持有 env 的活动句柄控制面（不建局部会话）。"""
    tree = _parse(MAIN_PY)
    call = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "_run_task"), None)
    assert call is not None, "未找到共享 _run_task 调用"
    assert call.args and isinstance(call.args[0], ast.Name)
    assert call.args[0].id == "env", ast.unparse(call.args[0])
    env_cls = next((n for n in ast.walk(_parse(
        os.path.join(code_dir, "deeparche", "product", "cli", "repl.py")))
        if isinstance(n, ast.ClassDef) and n.name == "_CliEnv"), None)
    assert env_cls is not None, "未找到 _CliEnv"
    fields = {
        n.target.id for n in env_cls.body
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)}
    assert "control" in fields and "history" in fields, fields
    assert not ({"loop", "context", "session_mgr"} & fields), \
        "CLI env 不得持有内部 loop/context/session_mgr"
    print("✅ CLI task 直接使用 env.control（无 task-local 会话/日志）")


def main() -> None:
    setup_stdout()
    tests = [
        test_task_uses_harness_control_turn_stream,
        test_script_mode_uses_shared_task_adapter,
        test_script_mode_passes_env_handle,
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
        print(f"task_session_shared_log 测试失败 ❌（"
              f"{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"task_session_shared_log 测试全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
