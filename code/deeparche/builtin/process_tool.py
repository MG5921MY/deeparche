"""常驻进程能力（Phase 2——2026-10-21）。

职责分离：
- `shell_execute` = 有限命令（前台结束即清理后代）；
- `process_start/status/output/stop` = 常驻服务/监听端口/长任务。

两者共用 `core.process` 的 Job Object / 进程组所有权；进程表按工作区
单源（同一 workspace 的多会话共享），CLI/服务面退出时 `stop_all_processes`
统一收口。**不提供 shell 的 `background=True`**——避免一个工具两种生命周期。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from deeparche.builtin.limits import ToolLimits
from deeparche.core.environment import shell_command_args
from deeparche.core.errors import (
    PERMISSION_DENIED,
    SANDBOX_BLOCKED,
    TOOL_CRASH,
    TOOL_INVALID_ARGS,
)
from deeparche.builtin.command_surface import evaluate_command_surface
from deeparche.core.process import (
    DEFAULT_DISK_LIMIT_BYTES,
    get_process_registry,
    stop_all_processes,
)
from deeparche.core.tools import ToolRegistry

_MAX_LINES = 2000


def _err(text: str, code: str | None = None) -> str | dict[str, Any]:
    if code:
        return {"text": text, "error_code": code}
    return text


def _display_path(work_dir: str, path: str) -> str:
    try:
        return os.path.relpath(path, work_dir).replace(os.sep, "/")
    except ValueError:
        return path


def _resolve_cwd(work_dir: str, cwd: str | None) -> str:
    base = Path(work_dir).resolve()
    if not cwd:
        return str(base)
    target = Path(cwd)
    if not target.is_absolute():
        target = base / target
    target = target.resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError("cwd 必须位于当前工作区内") from exc
    return str(target)


def _format_snapshot(snap: dict[str, Any], work_dir: str) -> str:
    parts = [
        f"id={snap['id']}",
        f"status={snap['status']}",
        f"pid={snap['pid']}",
    ]
    if snap.get("exit_code") is not None:
        parts.append(f"exit={snap['exit_code']}")
    if snap.get("active_processes"):
        parts.append(f"active={snap['active_processes']}")
    parts.append(f"duration={snap['duration_s']}s")
    parts.append(f"log={_display_path(work_dir, snap['log_path'])}")
    return " ".join(parts)


def _sandbox_denial(sandbox: Any) -> str | None:
    """进程工具的沙箱边界（B2 2026-10-21）。

    Docker 提供强隔离，但常驻进程当前只走宿主 ProcessSupervisor；直接放行
    会让 `[sandbox] mode="docker"` 被 process_start 绕过。这里显式拒绝，
    并提示用户改用 shell 前台或切换沙箱模式。

    capability_guard 不隔离进程，但必须尊重 execute 能力上限；上限不足时
    同样拒绝。subprocess/passthrough 仍允许（弱隔离/无隔离），因为常驻开发
    服务器必须活过前台命令，且默认 auto 在无 Docker 环境会落 subprocess。
    """
    if sandbox is None:
        return None
    name = type(sandbox).__name__
    if name == "DockerSandbox":
        return ("process_start 不支持 docker 沙箱（常驻进程当前只走宿主 "
                "ProcessSupervisor）；请用 shell_execute 前台执行，或切换 "
                "[sandbox].mode")
    if name == "CapabilitySandboxRunner" or getattr(sandbox, "name", "") == "capability_guard":
        from deeparche.core.sandbox import capability_allows
        max_level = getattr(sandbox, "max_capability_level", "write")
        if not capability_allows(max_level, "execute"):
            return (f"capability_guard 上限 {max_level!r} 不允许 execute；"
                    "process_start 已拒绝")
    return None


def register_process_tools(
    registry: ToolRegistry,
    work_dir: str,
    *,
    dump_dir: str | None = None,
    limits: ToolLimits | None = None,
    sandbox: Any = None,
    owner: str | Callable[[], str] | None = None,
    permission_rules: Any = (),
) -> None:
    """注册常驻进程工具面（产品/平台通用——三端同一实现）。

    owner: 进程归属（runtime id / 子代理 session id）。registry 仍按工作区
    共享，但进程列表与停止按 owner 隔离；None = 不过滤（测试/平台直连）。
    工具 schema/description 保持 0.40 字节不变（缓存纪元不因 B2 改变）。
    """
    resolved_work = os.path.abspath(work_dir)
    log_dir = os.path.abspath(dump_dir) if dump_dir else None
    deny_rules = tuple(permission_rules or ())

    def _owner() -> str | None:
        if callable(owner):
            return str(owner())
        return owner

    def _registry():
        return get_process_registry(resolved_work, log_dir)

    @registry.register(
        name="process_start",
        description=(
            "启动常驻进程（开发服务器、监听端口、watch、长任务）。"
            "返回 id/pid/log 路径；用 process_status / process_output / "
            "process_stop 管理。**不要**用 shell_execute 的 "
            "Start-Process / nohup / & 启动常驻进程——前台命令结束会清理后代。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要启动的命令"},
                "cwd": {"type": "string",
                        "description": "相对工作区的子目录（可选；不得越界）"},
                "ready_timeout": {
                    "type": "number",
                    "description": "启动即刻失败探测秒数（0 = 不等待；仍在运行即视为启动成功）",
                },
                "reason": {"type": "string",
                           "description": "调用目的简述（可选，≤80 字）"},
            },
            "required": ["command"],
        },
        executes_code=True,
        risk_level="medium",
        resource_args={"command": "cmd"},
    )
    def process_start(command: str, cwd: str | None = None,
                      ready_timeout: float = 0.0,
                      reason: str | None = None) -> Any:
        from deeparche.core.environment import detect_shell_name
        # 先解析/校验 target：相对 redirect 的授权基准必须是**实际执行 cwd**，
        # 不是外层 work_dir。越界在授权/启动之前拒绝。
        try:
            target = _resolve_cwd(resolved_work, cwd)
        except Exception as exc:  # noqa: BLE001 —— 越界/路径不可用可见拒绝
            return _err(f"Error: cwd 无效：{exc}", TOOL_INVALID_ARGS)
        try:
            verdict = evaluate_command_surface(
                "process_start", command, detect_shell_name(), deny_rules,
                base_dir=target)
        except Exception as exc:  # noqa: BLE001 —— parser 不可用 fail-visible
            return _err(f"Error: 命令解析器不可用：{exc}", PERMISSION_DENIED)
        if verdict.effect == "deny":
            return _err(
                f"Error: 拒绝执行危险命令（{verdict.reason}）", PERMISSION_DENIED)
        # 工具边界只执行 visible deny；不可观察策略由审批层统一裁决。
        denied = _sandbox_denial(sandbox)
        if denied:
            return _err(f"Error: {denied}", SANDBOX_BLOCKED)
        try:
            args = shell_command_args(command)
            bg = _registry().start(
                args,
                cwd=target,
                ready_timeout=max(0.0, min(float(ready_timeout or 0), 60.0)),
                max_log_bytes=DEFAULT_DISK_LIMIT_BYTES,
                owner=_owner(),
            )
        except Exception as exc:  # noqa: BLE001 - 启动失败必须可见
            return _err(f"Error: process start failed: {exc}", TOOL_CRASH)
        snap = bg.snapshot()
        if snap["status"] != "running":
            tail, _ = bg.output_tail(lines=80)
            detail = f"\n{tail}" if tail else ""
            return _err(
                f"Error: process exited during startup "
                f"(id={snap['id']} status={snap['status']} "
                f"exit={snap.get('exit_code')})"
                f"{detail}\n"
                f"如仍有后代存活，可用 process_stop id={snap['id']} 清理。",
                TOOL_CRASH,
            )
        return (
            f"process started: {_format_snapshot(snap, resolved_work)}\n"
            "用 process_status / process_output / process_stop 管理。"
        )

    @registry.register(
        name="process_status",
        description=(
            "查询常驻进程状态；省略 id 列出当前工作区全部进程。"
            "active>0 表示直接进程已退出但仍有后代存活，可用 process_stop 清理。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "进程 id（可选）"},
            },
            "required": [],
        },
        executes_code=False,
        risk_level="low",
    )
    def process_status(id: str | None = None) -> Any:
        reg = _registry()
        if id:
            bg = reg.get(id, owner=_owner())
            if bg is None:
                return _err(f"Error: unknown process id: {id}", TOOL_CRASH)
            return _format_snapshot(bg.snapshot(), resolved_work)
        items = reg.list(owner=_owner())
        if not items:
            return "no managed processes"
        return "\n".join(_format_snapshot(s, resolved_work) for s in items)

    @registry.register(
        name="process_output",
        description=(
            "读取常驻进程日志尾部（默认 200 行，最多 2000 行；"
            "只返回尾部以避免输出撑爆上下文）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "进程 id"},
                "lines": {"type": "integer",
                          "description": f"尾部行数（默认 200；上限 {_MAX_LINES}）"},
            },
            "required": ["id"],
        },
        executes_code=False,
        risk_level="low",
    )
    def process_output(id: str, lines: int = 200) -> Any:
        bg = _registry().get(id, owner=_owner())
        if bg is None:
            return _err(f"Error: unknown process id: {id}", TOOL_CRASH)
        count = max(1, min(int(lines or 200), _MAX_LINES))
        text, truncated = bg.output_tail(lines=count)
        snap = bg.snapshot()
        header = (
            f"[{id} {snap['status']}"
            f"{' exit=' + str(snap['exit_code']) if snap.get('exit_code') is not None else ''}]"
        )
        if truncated:
            header += " [仅显示日志尾部]"
        return header + ("\n" + text if text else "\n(no output)")

    @registry.register(
        name="process_stop",
        description=(
            "停止常驻进程及其后代（Job Object / 进程组；有界回收）。"
            "已退出的进程也可调用，用于清理残留后代。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "进程 id"},
            },
            "required": ["id"],
        },
        executes_code=True,
        risk_level="medium",
    )
    def process_stop(id: str) -> Any:
        reg = _registry()
        snap = reg.stop(id, owner=_owner())
        if snap is None:
            return _err(f"Error: unknown process id: {id}", TOOL_CRASH)
        text = f"process stopped: {_format_snapshot(snap, resolved_work)}"
        if snap.get("active_processes"):
            text += (
                f"\n[警告] 仍有 {snap['active_processes']} 个后代存活；"
                "请检查日志/进程树。"
            )
        return text


__all__ = ["register_process_tools", "stop_all_processes"]
