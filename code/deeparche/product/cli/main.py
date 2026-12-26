"""
DeepArche CLI 入口点模块

设计原理：
- REPL 循环：交互式命令行界面
- 环境变量加载：从 .env 文件加载配置
- 配置管理：获取和管理配置
- 会话管理：支持会话保存和恢复（Harness 公共面）

核心组件：
- main：主要 CLI 入口点，包含 REPL 循环
- load_env：加载 .env 环境变量（供应商凭证）
- 多供应商：toml [providers.*] 配置端点/凭证/协议/模型，/provider /model 运行期切换

CLI 控制面只依赖 `deeparche.product.harness`（HarnessService）：启动/工作区/新会话/
恢复/关闭、turn.stream、command.execute、startup/capabilities、事件/队列/
审批/配置/成本/输入历史全部经公共 PyAPI。
"""

from __future__ import annotations

from typing import Any
from dataclasses import dataclass
from types import SimpleNamespace

import argparse
import os
import sys
import time
import warnings
from pathlib import Path

#: P6.2c：supervised child 的进程级 startup heartbeat。
_SUPERVISOR_HB = None
_SUPERVISOR_HB_STATE: dict[str, Any] = {"loop": None, "context": None}


@dataclass(frozen=True)
class TaskStep:
    text: str
    kind: str = "task"


@dataclass(frozen=True)
class CommandStep:
    text: str
    kind: str = "exec"


InvocationStep = TaskStep | CommandStep


@dataclass(frozen=True)
class InvocationPlan:
    """CLI 启动步骤唯一计划（argv 顺序；task/exec 同一真源）。"""

    steps: tuple[InvocationStep, ...] = ()

    def add(self, step: InvocationStep) -> "InvocationPlan":
        return InvocationPlan((*self.steps, step))

    @property
    def has_steps(self) -> bool:
        return bool(self.steps)

    @property
    def has_task(self) -> bool:
        return any(isinstance(step, TaskStep) for step in self.steps)

    @property
    def has_exec(self) -> bool:
        return any(isinstance(step, CommandStep) for step in self.steps)

    @property
    def exec_texts(self) -> tuple[str, ...]:
        return tuple(step.text for step in self.steps
                     if isinstance(step, CommandStep))


class _AppendInvocationStep(argparse.Action):
    """--task/--exec 共用 append action：保留跨 flag 的 argv 顺序。"""

    def __init__(self, *args: Any, step_factory: Any, **kwargs: Any) -> None:
        self._step_factory = step_factory
        super().__init__(*args, **kwargs)

    def __call__(self, parser: argparse.ArgumentParser,
                 namespace: argparse.Namespace, values: Any,
                 option_string: str | None = None) -> None:
        plan = getattr(namespace, "invocation_plan", None)
        if not isinstance(plan, InvocationPlan):
            plan = InvocationPlan()
        setattr(namespace, "invocation_plan",
                plan.add(self._step_factory(str(values))))


def _start_supervisor_heartbeat() -> None:
    """启动 startup heartbeat（仅 DACH_SUPERVISOR_HEARTBEAT 存在时）。"""
    global _SUPERVISOR_HB
    if _SUPERVISOR_HB is not None:
        return
    if not os.environ.get("DACH_SUPERVISOR_HEARTBEAT"):
        return
    import atexit
    from deeparche.orch.supervisor import Heartbeat

    def _cancel() -> None:
        _loop = _SUPERVISOR_HB_STATE.get("loop")
        _ctx = _SUPERVISOR_HB_STATE.get("context")
        if _loop is not None:
            try:
                _loop.cancel()
            except Exception:                                  # noqa: BLE001
                pass
        _port = getattr(_ctx, "approval_port", None)
        if _port is not None:
            try:
                _port.close()
            except Exception:                                  # noqa: BLE001
                pass

    hb = Heartbeat.from_env(
        os.environ.get("DACH_SUPERVISOR_SESSION_ID", ""),
        phase="starting", on_cancel=_cancel)
    if hb is None:
        return
    hb.start()
    _SUPERVISOR_HB = hb
    atexit.register(hb.stop)


_start_supervisor_heartbeat()

if not __package__:
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from deeparche.product.process import config_env
from deeparche.product.process.config_env import (
    BootstrapTargetError,
    SessionConfig,
    describe_bootstrap_target,
    load_env,
    resolve_bootstrap_target,
    resolve_session_config,
    resolve_work_dir,
)
from deeparche.product.harness import HarnessError, bootstrap
from deeparche.product.cli.control import CliControl

# ANSI 颜色（单源——cli/colors.py）
from deeparche.product.cli.colors import DIM, BOLD, CYAN, GREEN, RED, RESET

DEFAULT_HISTORY_MAX = 50

from deeparche.product.cli import display_state  # noqa: E402

from deeparche.product.cli.media import (  # noqa: E402
    _build_media_parts,
    _maybe_hint_media_path,
    _resolve_paste_markers,
    _warn_clipboard_image_once,
    _detect_clipboard_image,
)

from deeparche.product.cli.approval_ui import (  # noqa: E402
    _format_approval_args,
    _approval_dialog,
    _confirm_yn,
    _approval_from_event,
    _make_turn_confirm,
)

from deeparche.product.cli.commands import LOCAL_COMMANDS  # noqa: E402
from deeparche.product.cli.input_stack import (  # noqa: E402
    CommandDirectory,
    _all_command_names,
    DeepArcheCompleter,
    _ensure_csi_u_sequences,
    _build_prompt_keybindings,
)
from deeparche.product.orch.console import (  # noqa: E402
    reset_console_mode as _reset_console_mode,
    set_console_processed as _set_console_processed,
)

from deeparche.product.cli.consume import (  # noqa: E402
    _cli_emit,
    _print_post_command_cost,
    consume_turn,
    print_command_cost,
    print_cost_line,
    print_cost_text,
    _strip_env_details,
)

from deeparche.product.cli.banner import _render_history  # noqa: E402
from deeparche.product.cli.startup import (  # noqa: E402
    build_startup_report,
    make_wordmark,
    print_startup,
    snapshot_unavailable_notice,
)

from deeparche.product.cli.tasks import (  # noqa: E402
    _run_task,
    _print_saved_session_if_durable,
    _cleanup_task_env,
    _cleanup_subagents,
)
from deeparche.product.cli.repl import (  # noqa: E402
    _CliEnv,
    _repl_loop,
    _render_cli_help,
    _render_local_help_query,
    _setup_prompt_stack,
    _setup_prompt_stack_attachments,
    _install_interrupt_handlers,
    _rebind_cli_input_history,
    _cli_select_adapter,
    _cli_render_history_adapter,
    _make_confirm,
)

_ACTIVE_SUBAGENT_MGR = None
_STARTUP_PHASE = False
_STARTUP_CLEANUPS: list[tuple[str, Any]] = []


def _register_startup_cleanup(label: str, resource: Any) -> None:
    closer = resource if callable(resource) else getattr(resource, "close", None)
    if callable(closer):
        _STARTUP_CLEANUPS.append((label, closer))


def _cleanup_startup_resources() -> None:
    for _label, _closer in reversed(_STARTUP_CLEANUPS):
        try:
            _closer()
        except Exception:                                      # noqa: BLE001
            pass
    _STARTUP_CLEANUPS.clear()


def _harden_stdio() -> None:
    """控制台/管道输出编码加固（2026-09-12 安装包实测修复）。"""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            if not hasattr(stream, "reconfigure"):
                continue
            if (sys.platform == "win32"
                    and getattr(stream, "isatty", lambda: False)()):
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
        except Exception:
            pass


def _package_version() -> str:
    try:
        import deeparche
        return str(getattr(deeparche, "__version__", "unknown"))
    except Exception:
        return "unknown"


_REMOVED_CONFIG_FLAGS = frozenset({
    "--max-output-tokens", "--thinking-effort", "--context-window",
    "--sandbox", "--approval-presenter", "--verbose", "--history-max",
    "--compact-soft", "--compact-hard", "--compact-force", "--compact-tail",
    "--compact-tail-turns", "--replay",
    "--supervise-timeout", "--supervise-startup-grace",
    "--supervise-max-restarts", "--supervise-backoff",
    "--session-id",
    "--agent", "--provider", "--model", "--thinking", "--max-turns",
    "--auto-title",
})


def _reject_removed_config_flags(argv: list[str]) -> None:
    args = list(argv[1:])
    if any(token in ("-h", "--help", "--version") for token in args):
        return
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in ("--exec", "--task"):
            skip_next = True
            continue
        if token.startswith(("--exec=", "--task=")):
            continue
        flag = token.split("=", 1)[0]
        if flag in _REMOVED_CONFIG_FLAGS:
            print(f"Error: unrecognized arguments: {flag}", file=sys.stderr)
            raise SystemExit(2)


def _preflight_startup_session(work_dir: str,
                               session_id: str) -> tuple[int, str, str]:
    """`--session` 启动前只读预检（Harness `session.get` 单源）。"""
    from deeparche.product.harness import HarnessError, HarnessService, SessionRef

    try:
        service = HarnessService(work_dir)
        detail = service.session.get(SessionRef(service.work_dir,
                                                str(session_id), 0))
    except HarnessError as exc:
        sid = str(session_id)
        if exc.code == "migration_required":
            print(f"Error: 会话 {sid} 为 0.50.10 旧格式，需要迁移："
                  f"{exc.message}", file=sys.stderr)
            return 2, "", ""
        candidates = (
            Path(work_dir) / ".deeparche" / "sessions" / sid,
            Path(work_dir) / "sessions" / sid,
        )
        exists = any(p.is_dir() for p in candidates)
        if exists:
            print(f"Error: 会话 {sid} 不可恢复（数据损坏）：{exc.message}",
                  file=sys.stderr)
        else:
            print(f"Error: 会话不存在（或缺少 events.jsonl）：{sid}",
                  file=sys.stderr)
        return 2, "", ""
    if detail.info is None:
        print(f"Error: 会话不存在（或缺少 events.jsonl）：{session_id}",
              file=sys.stderr)
        return 2, "", ""
    info = detail.info
    kind = str(getattr(info, "agent_kind", "") or "")
    view = "subagent" if kind == "subagent" else "main"
    parent = str(getattr(info, "parent_session_id", "") or "")
    return 0, view, parent


def _start_session(control: CliControl, *, args: Any = None,
                   startup: bool = True) -> Any:
    """启动新会话（Harness `session.create`——pending，首次回合才物化）。"""
    return control.start()


def _restore_startup_session(env: Any, session_id: str, view: str,
                             deferred: dict | None = None) -> int:
    """通过唯一 `/sessions resume` 命令恢复启动会话；返回 CLI exit code。

    T4（2026-12-10）：启动恢复的 emit/历史回放可**延迟**（deferred）到
    startup 投影打印之后——恢复状态先完成，展示顺序 = startup → 历史/成本。
    """

    def _emit(text: str, level: str = "info") -> None:
        if deferred is not None:
            deferred.setdefault("emits", []).append((text, level))
        else:
            _cli_emit(text, level)

    def _render(messages: Any, cost_rows: Any = None) -> None:
        if deferred is not None:
            deferred["history"] = (messages, cost_rows)
        else:
            _cli_render_history_adapter(env)(messages, cost_rows)

    def _flush_on_error() -> None:
        if deferred is not None:
            for text, level in deferred.pop("emits", ()):
                _cli_emit(text, level)

    try:
        outcome = env.control.command(
            f"/sessions resume {view or 'all'} {session_id}", emit=_emit,
            confirm=_make_confirm(env.work_dir, env.control),
            select=_cli_select_adapter,
            render_history=_render)
    except HarnessError as exc:
        _flush_on_error()
        print(f"Error: 启动恢复失败（{exc.code}）：{exc.message}",
              file=sys.stderr)
        return 2 if exc.code not in ("internal_error", "internal") else 1
    result = outcome.last_command_result
    if result is None:
        _flush_on_error()
        print(f"Error: 启动恢复失败（未产生命令结果）：{session_id}",
              file=sys.stderr)
        return 1
    if result.ok:
        return 0
    _flush_on_error()
    return 1 if result.status == "internal_error" else 2


def _validate_cli_args(args) -> str | None:
    plan = getattr(args, "invocation_plan", None) or InvocationPlan()
    for step in plan.steps:
        if isinstance(step, TaskStep) and not str(step.text).strip():
            return "--task 不能为空（空任务不进入 REPL/空回合）"
    session = getattr(args, "session", None)
    if session is not None and (
            not str(session).strip() or str(session) != str(session).strip()):
        return "--session 需要精确会话 ID（不得为空或含首尾空白）"
    return None


def _normalize_cli_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path or ""))))


@dataclass(frozen=True)
class _TrustGate:
    allowed: bool
    mode: str = ""
    fix_hint: str = ""
    paths: tuple[Any, ...] = ()


def _startup_trust_gate(args, work_dir: str, control: CliControl, *,
                        show: bool = True) -> _TrustGate:
    """启动信任门禁（Harness `workspace.startup_trust` canonical 单源）。

    CLI 只保留 `--allow-workdir` 路径一致性、交互判定与 DTO 展示映射；
    “交互确认 = 加入工作区”的决策与用户级落盘由 canonical 决策入口负责，
    不存在 `confirmed` 第二套放行语义。
    """
    # 路径可用性预检（Harness 单源错误：文件/缺失目录 ⇒ workspace_not_found）。
    # 信任判定本身仍由下方 canonical `startup_trust` 单源完成。
    control.trust(work_dir)
    allow_val = getattr(args, "allow_workdir", None)
    allow_flag = False
    if str(allow_val or "").strip():
        if _normalize_cli_path(str(allow_val)) == _normalize_cli_path(work_dir):
            allow_flag = True
        else:
            print(f"{RED}Error: --allow-workdir 路径与实际工作目录不一致："
                  f"{allow_val} ≠ {work_dir}{RESET}")
            print(f"  授权是显式动作——请指向实际目录："
                  f"--allow-workdir \"{work_dir}\"")
            return _TrustGate(False, "refused",
                              fix_hint=f'--allow-workdir "{work_dir}"')

    plan = getattr(args, "invocation_plan", InvocationPlan())
    interactive = (not plan.has_steps
                   and bool(getattr(sys.stdin, "isatty", lambda: False)()))

    def _confirm(prompt: str) -> bool:
        try:
            return input(prompt).strip().lower() in ("", "y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False

    decision = control.startup_trust(
        work_dir, interactive=interactive, allow_flag=allow_flag,
        confirm=_confirm if interactive else None)
    if show and decision.allowed:
        label = "已加入工作区" if decision.mode == "joined" else decision.mode
        print(f"{DIM}  工作区: {work_dir} （{label}）{RESET}")
    if not decision.allowed:
        print(f"{RED}Error: 未登记工作区，拒绝启动：{work_dir}{RESET}")
        if decision.fix_hint:
            print(f"  {decision.fix_hint}")
    return _TrustGate(
        bool(decision.allowed), str(decision.mode),
        str(decision.fix_hint), tuple(decision.paths))


def _build_providers_map(toml_config: dict) -> dict:
    """只读 provider 映射（补全用；与 toml 同源，不启动模型）。"""
    rows = (toml_config or {}).get("providers") or {}
    out: dict[str, Any] = {}
    for pid, table in rows.items():
        if not isinstance(table, dict):
            continue
        out[str(pid)] = SimpleNamespace(
            models=list(table.get("models") or []),
            default_model=str(table.get("default_model") or ""),
            base_url=str(table.get("base_url") or ""),
            display=str(table.get("name") or pid))
    return out


def _bootstrap_startup(work_dir: str) -> Any:
    """启动前只读事实（先加载来源层 `.env`，再经 `harness.bootstrap` 单源）。

    环境就绪是 `load_config` 的前置契约；`harness.bootstrap` 复用同一
    `load_config` 单源（不合并、不跨层、不建 runtime/journal）。
    """
    load_env(work_dir)
    return bootstrap(work_dir)


def _load_config_ready(work_dir: str) -> dict:
    """读配置——保证来源层 `.env` 已就绪（"env → config" 单源序列）。

    命令面/工作区切换的配置重载走这里（不校验 provider/model——装配由
    harness 在会话启动时统一 fail-visible）。
    """
    load_env(work_dir)
    return config_env.load_config(work_dir)


def _resolve_provider_session_defaults(toml_config: dict) -> SessionConfig:
    return config_env.resolve_session_config(toml_config)


def _active_spec_from_startup(startup: Any) -> Any:
    return SimpleNamespace(
        id=str(getattr(startup, "provider", "") or ""),
        name=str(getattr(startup, "provider_name", "") or ""),
        base_url=str(getattr(startup, "endpoint", "") or ""),
        protocol=str(getattr(startup, "protocol", "") or ""),
        model_map=dict(getattr(startup, "model_map", None) or {}))


def _compaction_dict(caps: Any) -> dict:
    comp = getattr(caps, "compaction", None)
    return {
        "soft": getattr(comp, "soft", 0.0),
        "hard": getattr(comp, "hard", 0.0),
        "force": getattr(comp, "force", 0.0),
        "tail": getattr(comp, "tail_tokens", 0),
        "turns": getattr(comp, "tail_turns", 0),
    }


def _active_agent_desc(caps: Any, name: str) -> str:
    for preset in (getattr(caps, "presets", ()) or ()):
        if str(getattr(preset, "name", "")) == str(name or ""):
            return str(getattr(preset, "description", "") or "")
    return ""


def _approval_desc(work_dir: str) -> str:
    try:
        from deeparche.product.orch import approval_presenters as _presenters
        return _presenters.resolve(work_dir).describe()
    except Exception:                                          # noqa: BLE001
        return ""


def _run_plan(env: Any, plan: InvocationPlan, *,
              display_mode: str = "normal") -> int | None:
    """统一启动计划执行器（TaskStep / CommandStep 按 argv 顺序）。"""
    if not plan.has_steps:
        return None

    failures: list[Any] = []
    try:
        for step in plan.steps:
            if isinstance(step, TaskStep):
                _run_task(env, step.text, display_mode=display_mode,
                          session_banner=plan.has_exec)
                continue
            text = step.text
            head = (str(text).split() or [""])[0].lower()
            if head == "/help" and not str(text)[len(head):].strip():
                _render_cli_help(env)
                continue
            # `/help <本地命令>`：CLI 展示层只读查询（本地命令不在产品
            # 注册表——交给 Harness 会误报 unknown；本地命令本身仍拒绝）。
            if _render_local_help_query(text):
                continue
            if head in LOCAL_COMMANDS or (head.startswith("/")
                                          and head[1:].isdigit()):
                print(f"{RED}Error: 展示层本地命令不支持 --exec: {head}——"
                      f"它是 {LOCAL_COMMANDS.get(head, '/N（/t N 快捷）')}；"
                      f"交互式 CLI 内可用，等价能力见 /help{RESET}")
                failures.append(SimpleNamespace(ok=False, status="user_error",
                                                exit_code=2))
                continue
            try:
                outcome = env.control.command(
                    text, emit=_cli_emit,
                    confirm=_make_confirm(env.work_dir, env.control),
                    select=_cli_select_adapter,
                    render_history=_cli_render_history_adapter(env))
            except HarnessError as exc:
                print(f"{RED}Error: 命令执行失败（--exec）: "
                      f"{exc.code}: {exc.message}{RESET}")
                failures.append(SimpleNamespace(
                    ok=False, status="internal_error", exit_code=1))
                continue
            result = outcome.last_command_result
            if not outcome.ok:
                if result is None:
                    print(f"{RED}Error: 未知命令（--exec）: {text!r}——"
                          f"业务命令与交互同源（/help 查看全部）{RESET}")
                    failures.append(SimpleNamespace(
                        ok=False, status="unknown_command", exit_code=2))
                elif result.status == "internal_error":
                    return 1
                else:
                    failures.append(result)
            if outcome.request_run:
                _run_task(env, outcome.request_run, display_mode=display_mode,
                          session_banner=True)
    finally:
        if not plan.has_exec:
            _cleanup_task_env(env)
        else:
            _print_saved_session_if_durable(env.control)
            env.control.close()
        _cleanup_subagents(None)
    return 2 if failures else 0


def _early_work_dir_option(argv: list[str]) -> tuple[bool, str | None]:
    """argv 中 `--work-dir` 是否存在（区分未传与显式空值）。

    Returns: `(present, raw_value)`；`present=False` 表示未传；
    显式 `--work-dir` 无值或空串由调用方报错（不 fallthrough）。
    """
    args = list(argv[1:])
    i = 0
    while i < len(args):
        item = args[i]
        if item in ("--exec", "--task"):
            i += 2
            continue
        if item.startswith(("--exec=", "--task=")):
            i += 1
            continue
        if item == "--work-dir":
            return True, args[i + 1] if i + 1 < len(args) else None
        if item.startswith("--work-dir="):
            return True, item.split("=", 1)[1]
        i += 1
    return False, None


_CONFIG_WORK_DIR_HELP = (
    "工作目录（缺省 = 当前配置源 [workspace].default；无 default 则当前目录）。"
    "与运行时 /cd 同源（resolve_work_dir 单源，见 product/orch/config.py）")
_CONFIG_TARGET_HELP = (
    "config init/auth 的写入层：local=.deeparche / user=~/.deeparche；"
    "auth 要求所选层已存在（先 config init）；init --target local 可在 "
    "user 唯一来源时显式创建 local")


def _build_arg_parser(session_defaults: "SessionConfig",
                      channel_names: tuple[str, ...] | None = None
                      ) -> "argparse.ArgumentParser":
    """构建 CLI 参数解析器（配置默认值不代表合并结果——语义保持）。"""
    import argparse

    channel_choices = tuple(channel_names or ("cli",))
    parser = argparse.ArgumentParser(
        description="DeepArche CLI（命令面：交互输入 `/xxx` ≡ 启动参数 "
                    "`--exec \"/xxx\"`——同一命令注册表）",
        epilog=("示例：\n"
                "  deeparche                                       # 交互模式\n"
                "  deeparche --task \"总结 README\"                   # 单轮任务\n"
                "  deeparche --exec \"/sessions resume main abc123\" --task \"继续\"\n"
                "  deeparche --exec \"/model mimo-v2.5-pro\" --exec \"/cost\"\n"
                "\n命令同源：--exec \"/xxx\" 与交互输入 /xxx 走同一 CommandRegistry"
                "（同 handler——无第二套语义）。\n"
                "旧平行参数已删除（直接替换，无弃用别名）：--session-id → "
                "--exec \"/sessions resume all <id>\"；"
                "--agent → --exec \"/agent <name>\"；"
                "--provider/--model（普通会话旗标）→ --exec \"/provider|/model …\"；"
                "--thinking → --exec \"/thinking …\"；--max-turns → "
                "--exec \"/max-turns …\"；--auto-title → 配置 [model_calls.title]。\n"
                "配置初始化/认证是独立生命周期：deeparche config init|auth。"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False)

    parser.add_argument("--version", action="version",
                        help="显示版本并退出",
                        version=f"deeparche {_package_version()}")

    task_g = parser.add_argument_group("任务与命令（--exec 与 /xxx 同源）")
    parser.set_defaults(invocation_plan=InvocationPlan())
    task_g.add_argument(
        "--task", action=_AppendInvocationStep, step_factory=TaskStep,
        dest="invocation_plan", metavar="任务",
        help="执行任务步骤后退出（可重复——与 --exec 按 argv 顺序全部执行）")
    task_g.add_argument(
        "--exec", action=_AppendInvocationStep, step_factory=CommandStep,
        dest="invocation_plan", metavar="命令",
        help="启动即执行命令（可重复——按 argv 顺序执行；与交互输入 /xxx "
             "同一命令注册表、同 handler；可与 --task 混排按序执行；"
             "示例 --exec \"/sessions resume all <id>\"、--exec \"/cost\"；"
             "/help 查看全部命令）")
    task_g.add_argument("--session", default=None, metavar="id",
                        help="启动前恢复精确会话 ID，再进入 REPL/--task/--exec")
    task_g.add_argument(
        "--supervise", action="store_true", default=False,
        help="P6.2 本地 supervisor：托管 --task 或 "
             "--exec \"/sessions resume <main|subagent|all> <id>\" "
             "子进程，崩溃/挂起后按预算重启（不自动重放任务；调参见 [supervisor]）")

    param_g = parser.add_argument_group(
        "模型参数（缺省 = 配置链：显式 > 智能体预设 > toml；命令 /provider "
        "/model /thinking /max-turns 可运行期切换）")
    param_g.add_argument("--work-dir", default=None, metavar="路径",
                         help=_CONFIG_WORK_DIR_HELP)
    param_g.add_argument("--allow-workdir", default=None, metavar="路径",
                         help="显式授权未登记的启动工作目录（本次启动生效——记入审计"
                              "日志）。语义：'我确认允许 harness 操作该目录'；路径须"
                              "与实际工作目录一致（防复制粘贴误授权其他目录）")
    param_g.add_argument("--image", action="append", default=None,
                         metavar="路径|URL",
                         help="图片附件（可多次；本地文件自动 base64，URL 直传）")
    param_g.add_argument("--audio", action="append", default=None,
                         metavar="路径|URL",
                         help="音频附件（可多次；本地文件自动 base64，URL 直传）")
    param_g.add_argument("--video", action="append", default=None,
                         metavar="路径|URL",
                         help="视频附件（可多次；本地文件自动 base64，URL 直传）")

    channel_g = parser.add_argument_group("渠道启动（来自当前工作区 ChannelRegistry）")
    channel_g.add_argument(
        "--channel", default="cli", choices=channel_choices,
        help="启动渠道（缺省 cli；可选值由当前工作区 enabled 渠道动态给出）")

    _add_config_commands(parser)
    return parser


def _add_config_commands(parser: "argparse.ArgumentParser") -> None:
    """注册 `config init|auth`（bootstrap 独立生命周期）。"""
    sub = parser.add_subparsers(
        dest="config_command", metavar="{config}", required=False)
    config = sub.add_parser(
        "config",
        help="配置初始化与认证（bootstrap 生命周期）",
        description="配置初始化与认证：独立于运行参数与会话装配。",
        allow_abbrev=False,
    )
    config_sub = config.add_subparsers(
        dest="config_command", metavar="{init,auth}", required=True)

    def _common() -> "argparse.ArgumentParser":
        parent = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        parent.add_argument("--work-dir", default=None, metavar="路径",
                            help=_CONFIG_WORK_DIR_HELP)
        parent.add_argument("--target", choices=("local", "user"),
                            default=None, help=_CONFIG_TARGET_HELP)
        return parent

    init = config_sub.add_parser(
        "init", parents=[_common()],
        help="生成缺失配置模板后退出（不覆盖已有；不写 .env）",
        description="生成缺失配置模板后退出；不装配会话、不写 .env。",
        allow_abbrev=False,
    )
    init.add_argument(
        "--allow-shadow", action="store_true", default=False,
        help="仅与 config init --target local 搭配：非交互确认创建 local "
             "并遮蔽 user（交互模式优先询问 y/N）")

    auth = config_sub.add_parser(
        "auth", parents=[_common()],
        help="运行 API 密钥快速配置向导后退出（目标层须已存在）",
        description="运行 API 密钥快速配置向导后退出；目标层须已存在"
                    "（先 deeparche config init）。",
        allow_abbrev=False,
    )
    auth.add_argument(
        "--provider", default=None, metavar="id",
        help="指定 provider id（配合 --reauth/--reconfigure）")
    mode = auth.add_mutually_exclusive_group()
    mode.add_argument(
        "--reauth", action="store_true", default=False,
        help="只轮换 .env 凭证，不改 TOML 定义")
    mode.add_argument(
        "--reconfigure", action="store_true", default=False,
        help="显式修改 provider 定义并写 .env")


def _install_warning_formatting() -> None:
    def _format(message, category, filename, lineno, line=None) -> str:
        return f"{DIM}[提示] {message}{RESET}\n"
    warnings.formatwarning = _format


def _run_config_command(argv: list[str]) -> int:
    parser = _build_arg_parser(resolve_session_config({}),
                               channel_names=("cli",))
    args = parser.parse_args(list(argv[1:]))
    command = getattr(args, "config_command", None)
    if command not in ("init", "auth"):
        print("Error: config 需要 init 或 auth 子命令", file=sys.stderr)
        return 2
    provider = getattr(args, "provider", None)
    mode = "reauth" if getattr(args, "reauth", False) else (
        "reconfigure" if getattr(args, "reconfigure", False) else None)
    if command == "auth" and mode and not provider:
        print("Error: --reauth/--reconfigure 需要 --provider <id>",
              file=sys.stderr)
        return 2
    work_dir = resolve_work_dir(getattr(args, "work_dir", None))
    return _run_bootstrap_command(
        work_dir,
        do_init=command == "init",
        do_auth=command == "auth",
        target=getattr(args, "target", None),
        provider=provider,
        mode=mode,
        allow_shadow=bool(getattr(args, "allow_shadow", False)),
        interactive=_stdin_interactive(),
        show_tip=False,
    )


def _stdin_interactive() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def _print_bootstrap_target(target) -> None:
    for line in describe_bootstrap_target(target):
        print(line)
    if target.notice:
        print(target.notice)


def _run_bootstrap_command(work_dir: str, *, do_init: bool, do_auth: bool,
                           target: str | None, interactive: bool,
                           provider: str | None = None,
                           mode: str | None = None,
                           show_tip: bool = False,
                           allow_shadow: bool = False) -> int:
    try:
        resolved = resolve_bootstrap_target(
            work_dir, target, interactive=interactive,
            intent="init" if do_init else "auth",
            allow_shadow=allow_shadow)
    except BootstrapTargetError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    _print_bootstrap_target(resolved)
    if do_init:
        config_env.init_config(
            resolved, emit=lambda text, level="info": print(text))
    if do_auth:
        from deeparche.product.cli.auth import (
            print_bootstrap_tip,
            run_auth_wizard,
        )
        rc = run_auth_wizard(resolved.layer, work_dir=work_dir,
                             provider_id=provider, mode=mode)
        if rc != 0:
            return rc
        if show_tip:
            print_bootstrap_tip()
    return 0


def _early_help_or_version(argv: list[str]) -> None:
    if not any(a in ("-h", "--help", "--version") for a in argv[1:]):
        return
    parser = _build_arg_parser(resolve_session_config({}),
                               channel_names=("cli",))
    parser.parse_args(argv[1:])


def _help_or_version_requested(argv: list[str]) -> bool:
    return any(a in ("-h", "--help", "--version") for a in argv[1:])


def _channel_registry(work_dir: str, toml_config: dict) -> Any:
    """当前工作区渠道注册表（ChannelRegistry 单源；--channel/help 共用）。"""
    from deeparche.product.channels import build_channel_registry

    channels_cfg = toml_config.get("channels") or {}
    channel_dirs = ((channels_cfg.get("directories")
                     if isinstance(channels_cfg, dict) else None) or [])
    return build_channel_registry(work_dir, extra_dirs=channel_dirs)


def _channel_names(work_dir: str, toml_config: dict) -> tuple[str, ...]:
    """启用渠道名（--channel choices / help 动态面）。"""
    registry = _channel_registry(work_dir, toml_config)
    return tuple(d.name for d in registry.enabled_channels())


def _early_help_or_version_with_config(work_dir: str) -> None:
    """已有配置时的 help/--version：不触发 provider/model 装配校验。"""
    toml_config = _load_config_ready(work_dir)
    parser = _build_arg_parser(
        resolve_session_config(toml_config),
        channel_names=_channel_names(work_dir, toml_config))
    parser.parse_args(sys.argv[1:])


def _validate_no_config_args() -> argparse.Namespace:
    defaults = resolve_session_config({})
    parser = _build_arg_parser(defaults, channel_names=("cli",))
    args = parser.parse_args()
    problem = _validate_cli_args(args)
    if problem:
        print(f"Error: {problem}", file=sys.stderr)
        sys.exit(2)
    return args


def _apply_session_display_defaults(args: Any, toml_config: dict,
                                    startup: Any) -> None:
    session_defaults = resolve_session_config(toml_config)
    args.provider = session_defaults.agent_provider or None
    args.verbose = session_defaults.display_verbose
    args.history_max = session_defaults.display_history_max
    args.max_turns = session_defaults.max_turns
    args.compact_soft = session_defaults.compact_soft
    args.compact_hard = session_defaults.compact_hard
    args.compact_force = session_defaults.compact_force
    args.compact_tail = session_defaults.compact_tail
    args.compact_tail_turns = session_defaults.compact_tail_turns
    args.thinking = bool(getattr(startup, "thinking", False))
    args.thinking_effort = str(getattr(startup, "thinking_effort", "") or "")
    args.max_output_tokens = getattr(startup, "max_output_tokens", None)
    args.context_window = int(getattr(startup, "context_window", 0) or 0)
    args.model = None
    args.provider = str(getattr(startup, "provider", "") or "")
    args.session_id = None
    args.agent = None


def _main_impl() -> None:
    """CLI 主入口点（薄壳编排：参数解析→信任门禁→Harness 会话→启动台→REPL）。"""
    warnings.filterwarnings(
        "ignore", message=r".*doesn't match a supported version.*")
    _install_warning_formatting()
    _harden_stdio()
    _reset_console_mode()
    _start_supervisor_heartbeat()
    _sup_hb = _SUPERVISOR_HB
    _sup_hb_state = _SUPERVISOR_HB_STATE

    if sys.argv[1:2] == ["config"]:
        sys.exit(_run_config_command(sys.argv))
    _reject_removed_config_flags(sys.argv)

    work_dir_explicit, work_dir_raw = _early_work_dir_option(sys.argv)
    if work_dir_explicit and (
            work_dir_raw is None or not str(work_dir_raw).strip()):
        print("Error: --work-dir 不能为空（显式空值不回落默认工作区）",
              file=sys.stderr)
        sys.exit(2)

    # I1：help/version 必须在 default 解析前短路（不触发 cwd default 配置）。
    if _help_or_version_requested(sys.argv):
        help_work_dir = resolve_work_dir(
            work_dir_raw if work_dir_explicit else None)
        help_source = config_env.resolve_config_dir(help_work_dir)
        if help_source.directory is None:
            _early_help_or_version(sys.argv)
        else:
            _early_help_or_version_with_config(help_work_dir)
        sys.exit(0)

    try:
        resolved_work_dir = config_env.resolve_startup_work_dir(
            work_dir_raw if work_dir_explicit else None)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)
    work_dir = resolved_work_dir.work_dir
    work_dir_source = resolved_work_dir.source
    _source = config_env.resolve_config_dir(work_dir)

    if _source.directory is None:
        _boot_args = _validate_no_config_args()
        _boot_args.work_dir = work_dir
        _boot_args.work_dir_source = work_dir_source
        _boot_plan = getattr(_boot_args, "invocation_plan", InvocationPlan())
        _rc = _run_bootstrap_command(
            work_dir, do_init=True, do_auth=True, target=None,
            interactive=(not _boot_plan.has_steps and _stdin_interactive()),
            show_tip=True)
        if _rc != 0:
            sys.exit(_rc)

    try:
        _boot = _bootstrap_startup(work_dir)
    except ValueError as exc:
        print(f"Error: 会话启动失败（invalid_argument）：{exc}",
              file=sys.stderr)
        sys.exit(1)

    toml_config = dict(_boot.config)
    session_defaults = resolve_session_config(toml_config)
    channel_registry = _channel_registry(work_dir, toml_config)
    channel_names = tuple(
        d.name for d in channel_registry.enabled_channels())
    args = _build_arg_parser(
        session_defaults, channel_names=channel_names).parse_args()
    # 解析结果统一回填 args.work_dir（单源）——app/assembly 消费者不得退回 cwd。
    args.work_dir = work_dir
    args.work_dir_source = work_dir_source
    if getattr(args, "config_command", None):
        print("Error: config 子命令必须作为第一个参数；不得与运行参数组合",
              file=sys.stderr)
        sys.exit(2)
    _arg_problem = _validate_cli_args(args)
    if _arg_problem:
        print(f"Error: {_arg_problem}", file=sys.stderr)
        sys.exit(2)
    plan = getattr(args, "invocation_plan", InvocationPlan())
    startup_session = getattr(args, "session", None)

    if args.channel != "cli" and (
            plan.has_steps or getattr(args, "supervise", False)
            or getattr(args, "session", None)):
        print("Error: 非 CLI 渠道不支持 --task/--exec/--supervise/--session"
              "（这些是 CLI host 能力）", file=sys.stderr)
        sys.exit(2)

    if getattr(args, "supervise", False):
        from deeparche.product.cli.supervise import run_cli_supervisor
        sys.exit(run_cli_supervisor(
            args, list(sys.argv[1:]), work_dir, toml_config, plan))

    if args.channel != "cli":
        from deeparche.product.process import ChannelHostOptions, launch_host
        options = ChannelHostOptions(
            work_dir=work_dir,
            channel=args.channel,
            provider=getattr(args, "provider", None),
            model=getattr(args, "model", None),
            agent=getattr(args, "agent", None),
        )
        sys.exit(launch_host(options, registry=channel_registry))

    control = CliControl(work_dir)
    try:
        try:
            gate = _startup_trust_gate(args, work_dir, control, show=False)
        except HarnessError as exc:
            print(f"Error: 工作目录不存在或不可用（{exc.code}）：{exc.message}",
                  file=sys.stderr)
            control.close()
            sys.exit(2)
        if not gate.allowed:
            control.close()
            sys.exit(3)

        startup_emit: list[tuple[str, str]] = []
        with warnings.catch_warnings(record=True) as _caught:
            warnings.simplefilter("always")
            try:
                _start_session(control, args=args, startup=True)
            except HarnessError as exc:
                print(f"Error: 会话启动失败（{exc.code}）：{exc.message}",
                      file=sys.stderr)
                control.close()
                sys.exit(1)
        startup_emit.extend((str(_w.message), "warn") for _w in _caught)
        _STARTUP_CLEANUPS.clear()

        startup_view = ""
        if startup_session:
            _preflight_rc, startup_view, _startup_parent = (
                _preflight_startup_session(work_dir, str(startup_session)))
            if _preflight_rc:
                control.close()
                sys.exit(_preflight_rc)

        history = None
        from deeparche.product.cli.history import OutputHistory
        args.verbose = session_defaults.display_verbose
        args.history_max = session_defaults.display_history_max
        args.max_turns = session_defaults.max_turns
        args.compact_soft = session_defaults.compact_soft
        args.compact_hard = session_defaults.compact_hard
        args.compact_force = session_defaults.compact_force
        args.compact_tail = session_defaults.compact_tail
        args.compact_tail_turns = session_defaults.compact_tail_turns
        history = OutputHistory(max_entries=args.history_max)
        env = _CliEnv(
            control=control, args=args, work_dir=work_dir,
            history=history, executing={"flag": False, "force_exit": False,
                                        "cancel_sent": False},
            providers_map=_build_providers_map(toml_config),
            toml_config=toml_config,
            reload_toml_config=_load_config_ready,
        )
        env.confirm_handler = _make_turn_confirm(control, work_dir)

        _deferred_resume: dict = {}
        if startup_session:
            _restore_rc = _restore_startup_session(
                env, str(startup_session), startup_view,
                deferred=_deferred_resume)
            if _restore_rc:
                control.close()
                sys.exit(_restore_rc)
            args.session = None
            _rebind_cli_input_history(env)

        try:
            startup = control.startup()
            caps = control.capabilities()
        except HarnessError as exc:
            print(f"Error: 启动投影失败（{exc.code}）：{exc.message}",
                  file=sys.stderr)
            control.close()
            sys.exit(1)
        env.startup = startup
        env.caps = caps
        # 启动台/补全命令集合 = 运行时 scoped registry 的只读目录投影
        # （harness `CapabilitiesInfo.commands`；与命令分发同源）。
        env.command_registry = CommandDirectory.from_capabilities(caps)
        _apply_session_display_defaults(args, toml_config, startup)
        env.context_window = int(getattr(startup, "context_window", 0) or 0)
        _snap_reason = str(
            getattr(startup, "snapshot_unavailable_reason", "") or "")
        if _snap_reason:
            startup_emit.append(snapshot_unavailable_notice(_snap_reason))

        from deeparche import __version__ as _version
        _cmd_names = _all_command_names(env.command_registry)
        _density = ("verbose" if args.verbose
                    else ("quiet" if plan.has_steps else "normal"))
        _wordmark = (make_wordmark()
                     if (_density != "quiet"
                         and bool(getattr(sys.stdout, "isatty",
                                          lambda: False)()))
                     else ())
        _report = build_startup_report(
            version=_version,
            session_id=startup_session or control.session_id,
            exec_steps=plan.exec_texts,
            active_spec=_active_spec_from_startup(startup),
            start_model=str(getattr(startup, "model", "") or ""),
            pricing_source=str(getattr(startup, "pricing_source", "") or ""),
            thinking=bool(getattr(startup, "thinking", False)),
            thinking_effort=str(getattr(startup, "thinking_effort", "") or ""),
            verbose=bool(args.verbose),
            agent_name=str(getattr(startup, "agent", "") or ""),
            agent_desc=_active_agent_desc(caps, startup.agent),
            subagent_configs=tuple(
                getattr(startup, "subagent_configs", ()) or ()),
            subagent_policy=dict(
                getattr(startup, "subagent_policy", {}) or {}),
            approval_desc=_approval_desc(work_dir),
            sandbox_mode=str(getattr(startup, "sandbox_mode", "") or "auto"),
            notices=tuple(startup_emit),
            work_dir=work_dir,
            trust_paths=tuple(getattr(startup, "trust_paths", ()) or ()),
            tools=tuple(getattr(caps, "tools", ()) or ()),
            skills_count=len(getattr(caps, "skills", ()) or ()),
            commands=tuple(_cmd_names),
            compaction=_compaction_dict(caps),
            mcp_results=tuple(
                (m.name, m.connected, m.error)
                for m in (getattr(caps, "mcp", ()) or ())),
            user_tools=tuple(getattr(caps, "user_tools", ()) or ()),
            wordmark=_wordmark,
            toml_config=toml_config,
        )
        print_startup(_report, density=_density)
        # T4（2026-12-10）：恢复启动的提示/历史成本回放延迟到 startup 之后。
        for _text, _level in _deferred_resume.pop("emits", ()):
            _cli_emit(_text, _level)
        _deferred_history = _deferred_resume.pop("history", None)
        if _deferred_history is not None:
            _cli_render_history_adapter(env)(*_deferred_history)
        # 启动只做输入校验（capabilities=None：不编码、不按模型门控）；
        # turn 附件形式由唯一 turn 入口按当前模型能力实时解析。
        _build_media_parts(args, capabilities=None, service=control.service)
        _rebind_cli_input_history(env)

        if _sup_hb is not None:
            _sup_hb_state["loop"] = None
            _sup_hb_state["context"] = None
            _sup_sid = os.environ.get("DACH_SUPERVISOR_SESSION_ID", "")
            _sup_hb.set_session_id(_sup_sid or control.session_id)
            _sup_hb.mark_ready()
            if plan.has_task:
                _sup_hb.stop()

        _install_interrupt_handlers(env.executing, lambda: env.control)

        global _STARTUP_PHASE
        _STARTUP_PHASE = False

        _plan_rc = _run_plan(env, plan, display_mode=display_state.DISPLAY_MODE)
        if _plan_rc is not None:
            return _plan_rc

        _repl_loop(env)
        _cleanup_subagents(None)
        control.close()
    except SystemExit:
        control.close()
        raise
    except KeyboardInterrupt:
        control.close()
        raise


def main() -> int:
    """CLI 入口：只捕获**启动阶段**的 KeyboardInterrupt。"""
    global _STARTUP_PHASE
    _STARTUP_PHASE = True
    try:
        return int(_main_impl() or 0)
    except KeyboardInterrupt:
        if not _STARTUP_PHASE:
            raise
        _cleanup_startup_resources()
        _cleanup_subagents(_ACTIVE_SUBAGENT_MGR)
        print("\n已取消启动。")
        raise SystemExit(130)
    finally:
        _STARTUP_PHASE = False


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        _cleanup_subagents(_ACTIVE_SUBAGENT_MGR)
        print(f"\n{DIM}再见{RESET}")
    except Exception:
        _cleanup_subagents(_ACTIVE_SUBAGENT_MGR)
        raise
