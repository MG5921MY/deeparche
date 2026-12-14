"""P6.2 CLI adapter：`--supervise` 包装现有 --task / `/sessions resume` 路径。

父进程只做托管；实际任务仍由同一个 CLI main/Context/Loop/Tools 子进程执行。
崩溃/挂起后重启为 `--exec "/sessions resume all <session>"`（不带 task），
不自动重放未完成的用户任务或工具。
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

from deeparche.orch.supervisor import RestartSpec, Supervisor

#: 唯一 canonical 恢复命令（`/resume` 已移除；第一位置必须是视图）。
#: 允许尾随 `--detach|--promote`（supervisor 只托管，重启时不再重复该动作）。
_RESUME_RE = re.compile(
    r"^/sessions\s+resume\s+(main|subagent|all)\s+(\S+)"
    r"(?:\s+--(?:detach|promote))?\s*$")


def _strip_supervise_args(argv: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--supervise":
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _strip_task_exec(argv: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("--task", "--exec"):
            i += 2
            continue
        if tok.startswith("--task=") or tok.startswith("--exec="):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _resume_hint(execs: list[str] | None) -> tuple[str, str]:
    """从 exec 文本提取 `(session_id, view)`；非 canonical 返回空对。"""
    for raw in execs or []:
        m = _RESUME_RE.match(str(raw).strip())
        if m:
            return m.group(2), m.group(1)
    return "", ""


def _restart_exec(session_id: str) -> str:
    """supervisor 重启命令（canonical；`all` 不依赖 kind 漂移）。"""
    return f"/sessions resume all {session_id}"


def run_cli_supervisor(args: Any, argv: list[str], work_dir: str,
                       toml_config: dict | None = None,
                       plan: Any = None) -> int:
    """父进程入口；`plan` 是 main parser 的唯一启动步骤计划。"""
    steps = tuple(getattr(plan, "steps", ()) or ())
    execs = [step.text for step in steps
             if getattr(step, "kind", "") == "exec"]
    has_task = any(getattr(step, "kind", "") == "task" for step in steps)
    hint, _view = _resume_hint(execs)
    if not has_task and not hint:
        print("Error: --supervise（P6.2）只支持 --task 或 "
              "--exec '/sessions resume <main|subagent|all> <id>'",
              file=sys.stderr)
        return 2

    # 父进程先用同一信任投影 fail-fast（Harness workspace.trust 单源），
    # 避免 child 在非交互 trust gate 退出后只显示成 crash/heartbeat_timeout。
    from deeparche.product.cli.control import CliControl
    allow_val = str(getattr(args, "allow_workdir", None) or "").strip()
    allow_flag = bool(
        allow_val
        and os.path.normcase(os.path.realpath(os.path.abspath(allow_val)))
        == os.path.normcase(os.path.realpath(os.path.abspath(work_dir))))
    control = CliControl(work_dir)
    try:
        info = control.trust(work_dir)
    finally:
        control.close()
    if not info.trusted and not allow_flag:
        print(f"Error: 未登记工作区，拒绝 --supervise 启动：{work_dir}",
              file=sys.stderr)
        print(f'  --allow-workdir "{work_dir}"', file=sys.stderr)
        return 3

    # F25C：调参只来自 [supervisor]；非法配置在 spawn 前 fail-visible。
    from deeparche.product.orch.config import resolve_supervisor_settings
    try:
        settings = resolve_supervisor_settings(toml_config or {})
    except ValueError as exc:
        print(f"Error: [supervisor] 配置无效：{exc}", file=sys.stderr)
        return 2

    stripped = _strip_supervise_args(argv)
    resume_base = _strip_task_exec(stripped)
    token = uuid.uuid4().hex[:10]
    state_dir = Path(work_dir) / ".deeparche" / "supervisor"
    hb = state_dir / f"heartbeat-{token}.json"
    status = state_dir / f"status-{token}.jsonl"
    env = os.environ.copy()
    if hint:
        env["DACH_SUPERVISOR_SESSION_ID"] = hint
    child = [sys.executable, "-m", "deeparche.product.cli.main", *stripped]

    def _resume(sid: str) -> RestartSpec:
        e = os.environ.copy()
        e["DACH_SUPERVISOR_SESSION_ID"] = sid
        e["DACH_SUPERVISOR_HEARTBEAT"] = str(hb)
        e["DACH_SUPERVISOR_CANCEL"] = str(hb) + ".cancel"
        return RestartSpec(
            command=[sys.executable, "-m", "deeparche.product.cli.main",
                     *resume_base, "--exec", _restart_exec(sid)],
            env=e,
        )

    sup = Supervisor(
        command=child, cwd=work_dir, heartbeat_path=str(hb),
        timeout_s=settings.timeout_s,
        startup_grace_s=settings.startup_grace_s,
        max_restarts=settings.max_restarts,
        backoff_base_s=settings.backoff_base_s,
        resume_command=_resume, env=env, status_path=str(status),
        capture_output=True)
    try:
        result = sup.run()
    except KeyboardInterrupt:
        sup.close()
        print("supervisor: cancelled", file=sys.stderr)
        return 130
    finally:
        sup.close()
    print(f"supervisor: {result.status}（attempts={result.attempts}, "
          f"restarts={result.restarts}, session={result.session_id or '-'}）",
          file=sys.stderr)
    return 0 if result.status == "ok" else 2


__all__ = ["run_cli_supervisor"]
