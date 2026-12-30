"""
CLI 任务模式（B3 2026-09-12——自 cli/main.py 拆出；T5 迁移到 Harness）。

职责：`--task` 输入/展示适配（经同一 `CliControl.turn_stream` 回合服务）、
退出清理。CLI task 不构建 task-local runtime；会话恢复统一由
`/sessions resume` 命令完成。
"""

from __future__ import annotations

import sys
from typing import Any

from deeparche.product.cli.colors import DIM, RED, RESET, YELLOW
from deeparche.product.cli.consume import (
    _cli_emit,
    consume_turn,
    print_cost_text,
)


def _task_media_parts(env: Any) -> list:
    """`--task` 回合媒体（与 REPL 共用 turn 入口——按当前模型能力解析）。

    唯一来源：`build_turn_media_parts`（`control.capabilities().media` 当前
    runtime 投影 + `service.media.build` 单源）。不读 `env.startup`，不回退
    启动缓存；构建错误可见并以 user error（exit 2）结束，不发送该回合。
    """
    from deeparche.product.cli.media import build_turn_media_parts

    try:
        info = build_turn_media_parts(
            getattr(env, "control", None), env.args,
            paste_parts=getattr(env, "_paste_parts", ()) or ())
    except Exception as exc:                                   # noqa: BLE001
        print(f"{RED}[错误] 附件解析失败："
              f"{type(exc).__name__}: {exc}{RESET}")
        print(f"{DIM}  附件未附加（--task 回合未发送）{RESET}")
        sys.exit(2)
    if info.errors:
        for err in info.errors:
            print(f"{RED}[错误] {err}{RESET}")
        print(f"{DIM}  附件未附加（--task 回合未发送）{RESET}")
        sys.exit(2)
    return list(info.parts)


def _run_task(env: Any, task: str, *,
              display_mode: str = "normal", session_banner: bool = False) -> None:
    """单任务模式——唯一 task 输入/展示适配（同一活动句柄）。"""
    control = env.control
    if session_banner:
        print(f"{DIM}  会话 {control.session_id}{RESET}")

    sys.stdout.write(f"{DIM}  > {task}{RESET}\n")
    sys.stdout.flush()
    boundary: list[tuple[str, str]] = []

    def _task_emit(text: str, level: str = "info") -> None:
        boundary.append((str(text), str(level)))

    media_parts = _task_media_parts(env)
    # R4c（2026-12-09）：`source="task"` = `--task` 单任务回合——
    # 运行时**不**通知续跑来源、**不** interval 睡眠、**不**入队 continuation
    # （旧 CLI task 路径直接 run_turn 后退出）；`notice` 即时通道让边界/节奏
    # 提示立刻可见，不等回合收尾。
    stream = control.turn_stream(
        task, media_parts=media_parts or None,
        on_approval=getattr(env, "confirm_handler", None),
        emit=_task_emit, notice=_cli_emit, source="task")
    meta = consume_turn(
        stream, task, verbose=bool(getattr(env.args, "verbose", False)),
        history=env.history, display_mode=display_mode,
        work_dir=env.work_dir)
    # 回合边界行（hot_reload/background/续跑提示）先于成本显示（旧 task 顺序）。
    for _line, _level in boundary:
        _cli_emit(_line, _level)
    _print_task_cost(env)
    if meta.get("cancelled"):
        print(f"{DIM}  （本轮已中断）{RESET}")
    elif meta.get("error"):
        print(f"{YELLOW}  （本轮因错误终止：{meta['error']}）{RESET}")


def _print_task_cost(env: Any) -> None:
    try:
        print_cost_text(env.control.cost_summary(
            context_window=getattr(env, "context_window", None)))
    except Exception as exc:                                   # noqa: BLE001
        print(f"{DIM}  ⚠ 成本摘要显示失败: {exc}{RESET}")


def _durable_session_id(control: Any) -> str:
    """当前 CLI 会话已落盘时返回 session_id，否则返回空串。

    判定唯一真源 = Harness `session.list`（`control.iter_sessions(view="all")`，
    逐页游标遍历持久化目录）；pending 会话不在列表中 ⇒ 不伪造可 resume 的 id。
    """
    if control is None:
        return ""
    sid = str(getattr(control, "session_id", "") or "")
    if not sid:
        return ""
    try:
        rows = control.iter_sessions(view="all")
        for row in rows:
            if str(getattr(row, "session_id", "") or "") == sid:
                return sid
    except Exception:                                          # noqa: BLE001
        return ""
    return ""


def _print_saved_session_if_durable(
        control: Any, *, sid: str | None = None) -> None:
    """退出时提示已落盘会话（pending 不打印“已保存”）。

    `sid`：close 前已用 `_durable_session_id` 判定的结果——close 会清空
    句柄（`control.session_id` 变空），需要 close 后打印时由调用方预先捕获。
    """
    durable = _durable_session_id(control) if sid is None else str(sid)
    if durable:
        print(f"{DIM}  会话已保存: {durable}{RESET}")


def _cleanup_task_env(env: Any) -> None:
    """纯 task 计划退出清理（关闭会话 runtime + 常驻进程）。"""
    control = getattr(env, "control", None)
    sid = _durable_session_id(control)
    try:
        if control is not None:
            try:
                state = control.turn_driver_state()
            except Exception:                                  # noqa: BLE001
                state = None
            if state == "running":
                try:
                    control.cancel()
                except Exception:                              # noqa: BLE001
                    pass
                state = "retiring"
            if state == "retiring":
                print(f"{YELLOW}  ⌛ 取消收尾中"
                      f"（等待收尾完成后退出）…{RESET}")
                while True:
                    if getattr(env, "executing", {}).get("force_exit"):
                        break
                    try:
                        if control.wait_turn_settled(timeout=0.25):
                            break
                    except KeyboardInterrupt:
                        break
        env.control.close()
    except BaseException:                                      # noqa: BLE001
        pass
    _print_saved_session_if_durable(control, sid=sid)
    try:
        from deeparche.core.process import stop_all_processes
        stop_all_processes(env.work_dir)
    except BaseException:                                      # noqa: BLE001
        pass


def _cleanup_subagents(mgr: Any) -> None:
    """退出统一清理（Harness 会话关闭已级联取消；此处只兜底旧对象）。"""
    if mgr is None:
        return
    try:
        n1 = mgr.cancel_all_subagents()
    except Exception:                                          # noqa: BLE001
        n1 = 0
    try:
        n2 = mgr.cancel_all_background()
    except Exception:                                          # noqa: BLE001
        n2 = 0
    if n1 or n2:
        print(f"{DIM}  已终止 {n1} 个运行中子代理、{n2} 个后台任务{RESET}")
