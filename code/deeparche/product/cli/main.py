"""
DeepArche CLI 入口点模块

本模块提供 DeepArche CLI 的入口点和主要功能。

设计原理：
- REPL 循环：交互式命令行界面
- 环境变量加载：从 .env 文件加载配置
- 配置管理：获取和管理配置
- 会话管理：支持会话保存和恢复

核心组件：
- main：主要 CLI 入口点，包含 REPL 循环
- load_env：加载 .env 环境变量（供应商凭证）
- 多供应商：toml [providers.*] 配置端点/凭证/协议/模型，/provider /model 运行时切换

使用场景：
- 启动 DeepArche CLI
- 交互式对话
- 会话管理
"""

from __future__ import annotations

from typing import Any          # C4b：脚本模式签名（env 载体）
from dataclasses import dataclass

import argparse
import os
import sys
import time
import warnings
from pathlib import Path

#: P6.2c：supervised child 的进程级 startup heartbeat。
#: **必须早于本模块的重导入**——supervisor 的 spawn 计时从子进程创建即开始，
#: 只在 run_turn 内起跳会把正常装配时间误判为 hang。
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
    """启动 startup heartbeat（仅 DACH_SUPERVISOR_HEARTBEAT 存在时）。

    入口在模块导入期调用（早于装配/重依赖导入）；`_main_impl` 再调用一次
    幂等。session_id 初始可为空，装配完成由 `set_session_id` 补齐。
    """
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
            except Exception:  # noqa: BLE001
                pass
        _port = getattr(_ctx, "approval_port", None)
        if _port is not None:
            try:
                _port.close()
            except Exception:  # noqa: BLE001
                pass

    hb = Heartbeat.from_env(
        os.environ.get("DACH_SUPERVISOR_SESSION_ID", ""),
        phase="starting", on_cancel=_cancel)
    if hb is None:
        return
    hb.start()
    _SUPERVISOR_HB = hb
    atexit.register(hb.stop)


# 早于重依赖导入启动；普通 CLI 无 env 时 no-op。
_start_supervisor_heartbeat()

# 过滤 requests/urllib3 版本不匹配警告（SDK 依赖链的已知无害警告，污染每次输出）
# 2026-08-26 任务G：自模块导入副作用移入 main()（测试 import 本模块不再
# 全局改 warnings 行为；全部入口（REPL/--task）均在 main() 覆盖范围内）

# 将父目录加入 path 以便导入（2026-08-26 任务G 条件化）：仅脚本直跑
# （python code/deeparche/cli/main.py——__package__ 为空）时兜底；
# pip 安装/包内导入态不需要且不应污染 sys.path
if not __package__:
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from deeparche.product.api.config import (
    resolve_agent_directory_settings,
    resolve_media_exts,
)

from deeparche.product.orch.config import (
    BootstrapTargetError,
    RuntimeConfig,
    SessionConfig,
    SessionOverrides,
    describe_bootstrap_target,
    load_config,
    resolve_bootstrap_target,
    resolve_config_source,
    resolve_session_config,
    resolve_work_dir,
)
# .env 来源层加载（A′5 2026-09-12——自本模块抽出：CLI 与 Agent 门面共用单源）
from deeparche.product.orch.env import load_env
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.orch.session_store import make_session_store, session_active
from deeparche.product.host import ChannelHostOptions, launch_host
from deeparche.product.tools.registry import build_tool_limits
from deeparche.product.orch.app import (
    _resolve_providers_and_model,
    _apply_model_level_config,
    _make_register_builtin_tools,
    _discover_start_preset,
)
from deeparche.product.orch.app import (
    register_subagent_tool,
    _register_skill_tools,
    make_skill_manager,
    make_mcp_manager,
    load_global_hooks,
    _load_user_tool_registrars,
)
from deeparche.orch.providers import (
    load_cost_presets,
    load_providers,
    pricing_for,
    rebuild_llm,
    resolve_api_key,
    select_model,
)

# prompt_toolkit（可选依赖，提供 / 命令选择框 + 历史）
try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.completion import Completer, Completion, WordCompleter
    from prompt_toolkit.document import Document
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.keys import Keys
    HAS_PROMPT_TOOLKIT = True
except ImportError:
    HAS_PROMPT_TOOLKIT = False

# ANSI 颜色（单源——cli/colors.py；此处 re-export 保持既有 import 路径兼容）
from deeparche.product.cli.colors import DIM, BOLD, CYAN, GREEN, YELLOW, RED, RESET

# 可配置常量
DEFAULT_HISTORY_MAX = 50

# 显示模式状态（B3 2026-09-12——单源 cli/display_state.py；本模块经
# display_state.DISPLAY_MODE 读取（导入副本会失效）；set_display_mode
# 同名再导入保持既有引用面）
from deeparche.product.cli import display_state  # noqa: E402


from deeparche.product.cli.media import (
    _media_capabilities,
    _build_media_parts,
    _maybe_hint_media_path,
    _resolve_paste_markers,
    _warn_clipboard_image_once,
    _detect_clipboard_image,
)

from deeparche.product.cli.approval_ui import (
    _format_approval_args,
    _approval_dialog,
    _confirm_yn,
    _approval_from_event,
)

from deeparche.product.cli.commands import LOCAL_COMMANDS
from deeparche.product.cli.input_stack import (
    _all_command_names,
    DeepArcheCompleter,
    _ensure_csi_u_sequences,
    _build_prompt_keybindings,
)
# 控制台卫生单源（2026-09-25 迁入 product/orch/console——web 入口同实现）：
# 私有别名保留（既有 import 路径/测试兼容）
from deeparche.product.orch.console import (
    reset_console_mode as _reset_console_mode,
    set_console_processed as _set_console_processed,
)

from deeparche.product.cli.consume import (
    _cli_emit,
    _print_post_command_cost,
    _strip_env_details,
    _consume_stream,
    _sync_repl_refs,
)

from deeparche.product.cli.banner import _render_history
from deeparche.product.cli.startup import (
    build_startup_report,
    make_wordmark,
    print_startup,
    snapshot_unavailable_notice,
)

from deeparche.product.cli.tasks import (
    _run_task,
    _save_session_on_exit,
    _cleanup_task_env,
    _cleanup_subagents,
)



























# 活跃子代理管理器注册（2026-08-04——KeyboardInterrupt 顶层清理用：
# main() 局部变量在异常传播时不可达——模块级注册让顶层 except 可访问）
_ACTIVE_SUBAGENT_MGR = None

# 启动阶段标记 / 启动期资源清理钩子（2026-10-22——仅启动入口使用；
# 运行期 Ctrl+C 取消当前轮次的逻辑保持不变）。
_STARTUP_PHASE = False
_STARTUP_CLEANUPS: list[tuple[str, Any]] = []


def _register_startup_cleanup(label: str, resource: Any) -> None:
    """登记启动期资源清理器（对象.close 或 callable）；成功装配后移交。"""
    closer = resource if callable(resource) else getattr(resource, "close", None)
    if callable(closer):
        _STARTUP_CLEANUPS.append((label, closer))


def _cleanup_startup_resources() -> None:
    """启动被中断时按逆序释放已创建资源；单个失败不阻断其余清理。"""
    for _label, _closer in reversed(_STARTUP_CLEANUPS):
        try:
            _closer()
        except Exception:  # noqa: BLE001 —— 清理路径不冒泡
            pass
    _STARTUP_CLEANUPS.clear()


























from deeparche.product.cli.repl import (
    _CliEnv,
    _repl_loop,
    _setup_prompt_stack,
    _setup_prompt_stack_attachments,
    _install_interrupt_handlers,
    _drain_background_events,
    _cli_select_adapter,
    _cli_render_history_adapter,
)

def _harden_stdio() -> None:
    """控制台/管道输出编码加固（2026-09-12 安装包实测修复）。

    背景：中文 Windows 控制台默认 GBK（cp936），成本摘要含半角 ¥（U+00A5）
    等非 GBK 字符 → UnicodeEncodeError 直接终断任务（0.5.0 安装验证实测；
    错误处理器自身又打印 ⚠ → 二次崩溃）。显示问题绝不中断功能——入口
    第一步加固：

    - Windows 控制台（tty）：best-effort 切 UTF-8 代码页（65001）并重构
      stdout/stderr 为 UTF-8——中文/符号正常显示
    - 其余（管道/重定向/非 Windows）：仅 errors="replace"（不可编码字符
      降级为 ?，不抛异常）——字节流消费方（脚本/CI）行为可控

    失败静默（无控制台/环境不支持时保持原状——不额外添加崩溃点）。
    """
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
    """包版本（2026-08-17——--version 命令）。

    版本单一来源 = deeparche.__version__（__init__.py——hatchling 动态
    版本：构建 METADATA 与包内同源——安装版/源码运行同一字段——无需
    importlib.metadata 双路、无需 pyproject 文件系统查找）。此前
    "向上 8 层找 pyproject"为魔法数字方案（可能命中无关 pyproject）——
    已废弃（2026-08-17 用户审查）。
    """
    try:
        import deeparche
        return str(getattr(deeparche, "__version__", "unknown"))
    except Exception:
        return "unknown"








# ============================================================
# CLI 装配阶段辅助（2026-08-26 审计任务B——main() 1267 行分段提取：
# 行为等价重构——原逻辑整体搬移 + 参数显式化；banner/事件顺序、
# 引用同步语义、用户可见输出逐字节保留。
# 唯一结构新增：_CliEnv（REPL 跨段共享状态容器——原 main 局部变量
# 被命令分发逐轮重绑，提取后需单一载体；方案共识第二豁免点））
# ============================================================


# F25B：已删除的配置覆盖/展示 flags。仅用于把 unknown 错误说清楚；
# 不解析、不透传、不保留 alias。
_REMOVED_CONFIG_FLAGS = frozenset({
    "--max-output-tokens", "--thinking-effort", "--context-window",
    "--sandbox", "--approval-presenter", "--verbose", "--history-max",
    "--compact-soft", "--compact-hard", "--compact-force", "--compact-tail",
    "--compact-tail-turns", "--replay",
    "--supervise-timeout", "--supervise-startup-grace",
    "--supervise-max-restarts", "--supervise-backoff",
    "--session-id",
    "--agent", "--provider", "--model", "--thinking", "--max-turns",
})


def _reject_removed_config_flags(argv: list[str]) -> None:
    """删除 flag 的 early fail-visible（避免被 config 子 parser 误判为位置参数）。"""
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
    """`--session` 启动前只读预检：精确 ID、可恢复、schema 当前。

    Returns:
        `(exit_code, view, parent_session_id)`；view 是 `/sessions resume` 的
        第一位置（main|subagent|all），parent 供父活跃拒绝判定使用。
    """
    from deeparche.core.context import SystemPromptSpec
    from deeparche.orch.event_journal import EventLogCorrupt

    try:
        store = make_session_store(sessions_dir(work_dir))
        # RES-089：启动预检是**只读**路径——不得在未 acquire 写租约时
        # 触发 recover_window 的 repair/index 写入；真正的 writable 恢复
        # 由 `/sessions resume`（cmd_resume）先 acquire 再 recover。
        loaded = store.load_window(session_id)
    except EventLogCorrupt as exc:
        print(f"Error: 会话 {session_id} 损坏/不可读："
              f"{exc.path.name}:{exc.line_no}（{exc.detail}）", file=sys.stderr)
        return 2, "", ""
    except RuntimeError as exc:
        print(f"Error: 会话 {session_id} 损坏/不可恢复：{exc}", file=sys.stderr)
        return 2, "", ""
    if not loaded:
        print(f"Error: 会话不存在（或缺少 events.jsonl）：{session_id}",
              file=sys.stderr)
        return 2, "", ""
    if SystemPromptSpec.from_dict(loaded.get("system_spec")) is None:
        print(f"Error: 会话 {session_id} 无当前 SystemPromptSpec"
              "（旧格式不可恢复；请 /new）", file=sys.stderr)
        return 2, "", ""
    meta = loaded.get("meta")
    kind = str(getattr(meta, "agent_kind", "") or "")
    if not kind:
        checkpoint = loaded.get("checkpoint") or {}
        kind = ("subagent" if checkpoint.get("agent_type") == "subagent"
                else "primary")
    parent = str(getattr(meta, "parent_session_id", "") or "")
    if not parent:
        parent = str((loaded.get("checkpoint") or {}).get("parent") or "")
    return 0, ("subagent" if kind == "subagent" else "main"), parent


def _restore_startup_session(env: Any, session_id: str, view: str) -> int:
    """通过唯一 `/sessions resume` 原语恢复启动会话；返回 CLI exit code。"""
    from deeparche.product.cli.repl import _dispatch_business_command

    _dispatch_business_command(
        env, f"/sessions resume {view or 'all'} {session_id}")
    result = getattr(env.command_ctx, "last_command_result", None)
    if result is None:
        print(f"Error: 启动恢复失败（未产生命令结果）：{session_id}",
              file=sys.stderr)
        return 1
    if result.ok:
        return 0
    return 1 if result.status == "internal_error" else 2


def _validate_cli_args(args) -> str | None:
    """CLI 显式参数语义校验（parser 之后、装配之前）。

    返回错误文本（调用方打印并以 2 退出）；None = 通过。
    配置覆盖/展示/压缩事实只来自配置文件或运行期命令，本函数不再校验它们。
    """
    plan = getattr(args, "invocation_plan", None) or InvocationPlan()
    for step in plan.steps:
        if isinstance(step, TaskStep) and not str(step.text).strip():
            return "--task 不能为空（空任务不进入 REPL/空回合）"
    session = getattr(args, "session", None)
    if session is not None and (
            not str(session).strip() or str(session) != str(session).strip()):
        return "--session 需要精确会话 ID（不得为空或含首尾空白）"
    return None


def _close_session_mgr(env: Any) -> None:
    """RES-089：释放本进程持有的会话写租约（正常 release ⇒ epoch+1）。"""
    mgr = getattr(env, "session_mgr", None)
    if mgr is None:
        return
    try:
        mgr.close()
    except BaseException:      # 退出路径不冒泡（OS 兜底释放）
        pass


def _run_plan(env: Any, plan: InvocationPlan, *,
              display_mode: str = "normal") -> int | None:
    """统一启动计划执行器（TaskStep / CommandStep 按 argv 顺序）。

    - 无 steps ⇒ None（调用方进入 REPL）；
    - 有 steps ⇒ 全部执行后返回退出码（不进入 REPL）；
    - task 与 `_run_task` 同语义；command 与 `/xxx` 同 handler；
    - command 用户错误聚合（退出 2）；internal_error 立即停止（退出 1）。
    """
    if not plan.has_steps:
        return None
    from deeparche.core.command_grammar import CommandResult
    from deeparche.product.cli.repl import _dispatch_business_command

    def _task_turn(text: str, *, session_banner: bool) -> None:
        _run_task(env, text, display_mode=display_mode,
                  session_banner=session_banner)

    failures: list[CommandResult] = []
    try:
        for step in plan.steps:
            if isinstance(step, TaskStep):
                # 纯 task 保持启动任务语义；混排 task 保留既有摘要横幅。
                _task_turn(step.text, session_banner=plan.has_exec)
                continue
            text = step.text
            if env.master_tools.find_command(text) is None:
                name = (text.split() or [""])[0].lower()
                if name in LOCAL_COMMANDS or (name.startswith("/")
                                              and name[1:].isdigit()):
                    print(f"{RED}Error: 展示层本地命令不支持 --exec: {name}——"
                          f"它是 {LOCAL_COMMANDS.get(name, '/N（/t N 快捷）')}；"
                          f"交互式 CLI 内可用，等价能力见 /help{RESET}")
                else:
                    print(f"{RED}Error: 未知命令（--exec）: {text!r}——"
                          f"业务命令与交互同源（/help 查看全部）{RESET}")
                failures.append(CommandResult.unknown_command(
                    f"未知命令（--exec）：{text!r}"))
                continue
            request_run = _dispatch_business_command(env, text)
            result = getattr(env.command_ctx, "last_command_result", None)
            if result is not None and not result.ok:
                if result.status == "internal_error":
                    return 1
                failures.append(result)
            if request_run:
                _task_turn(request_run, session_banner=True)
    finally:
        if not plan.has_exec:
            _cleanup_task_env(env)
        _cleanup_subagents(env.subagent_mgr)
        # 脚本模式即将返回（同进程宿主可能继续复用）⇒ 释放写租约。
        _close_session_mgr(env)
    return 2 if failures else 0

def _early_work_dir_arg() -> str:
    """从命令行**预扫** `--work-dir`（配置读取锚——见 `main()` 内注释）。

    为什么不用 argparse 再建一个 parser：生成区（功能树）按 `add_argument` 出现次数
    统计 CLI 参数面 ⇒ 多一个 parser 就会被计成"多一个参数"（文档失真）。
    这里只取值、不建 parser：`--work-dir X` 与 `--work-dir=X` 两种写法都认；
    取不到 ⇒ 返回空串（`resolve_work_dir` 的空值分支 = cwd，与历史行为一致）。
    """
    argv = list(sys.argv[1:])
    for i, item in enumerate(argv):
        if item == "--work-dir" and i + 1 < len(argv):
            return argv[i + 1]
        if item.startswith("--work-dir="):
            return item.split("=", 1)[1]
    return ""


_CONFIG_WORK_DIR_HELP = (
    "工作目录（缺省 = 当前目录）。与运行时 /cd 同源"
    "（resolve_work_dir 单源，见 product/orch/config.py）")
_CONFIG_TARGET_HELP = (
    "config init/auth 的写入层：local=.deeparche / user=~/.deeparche；"
    "auth 要求所选层已存在（先 config init）；init --target local 可在 "
    "user 唯一来源时显式创建 local")


def _build_arg_parser(session_defaults: "SessionConfig",
                      channel_names: tuple[str, ...] | None = None
                      ) -> "argparse.ArgumentParser":
    """构建 CLI 参数解析器。

    2026-09-13 配置加载语义重设计（用户批准）：**参数默认值不代表合并结果**——
    会话级参数默认 None（"未显式"），有效值由装配层单点合并
    （显式 > 智能体预设 > toml 四层 > 域默认）；provider/display 默认从解析
    结果取（展示用途）。

    `channel_names` = 当前工作区 ChannelRegistry 的 enabled 渠道名。
    `--channel` 的 choices 只来自该集合；默认 `cli` 保持原 CLI 路径。
    """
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
    """注册 `config init|auth`（bootstrap 独立生命周期）。

    只挂在主 parser 的 `config` 子命令上；运行参数（--task/--exec/
    --supervise/--channel 等）不属于子命令，argparse 会可见拒绝。
    """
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
    """内部提醒统一渲染（2026-09-15）。

    背景：平台/编排列用 warnings.warn 上报非致命提醒（会话 meta、热重载、
    预设兼容等）——默认 formatwarning 输出 "路径:行: RuntimeWarning: …"
    与 CLI 风格割裂（用户实测反馈"很割裂"）。统一为一行 DIM 提示
    （去文件路径/类名）；warnings 的一次性去重语义保持不变。
    """
    def _format(message, category, filename, lineno, line=None) -> str:
        return f"{DIM}[提示] {message}{RESET}\n"
    warnings.formatwarning = _format


def _startup_trust_gate(args, work_dir: str, *, show: bool = True):
    """启动信任门禁（定稿 3 —— 命令面补全批次·第 3 步）。

    职责（薄壳）：把**交互式**判定与 CLI 输入接给 `require_trusted`（决策单源
    在 `product/orch/workspaces.py`），并渲染其展示行/修复指引。
    - 交互式 = 无 `--exec`/`--task` 且 stdin 是 TTY；
    - `--allow-workdir` ⇒ 显式授权（`allow-flag`）并**记入审计日志**（定稿 3·终：
      "非交互显式授权口 = `--allow-workdir <path>`（显式动作）……**记入日志与会话记录**"）；
    - 已登记 ⇒ 放行且**始终**展示命中工作区 + 生效配置来源（定稿 3·终·3 附带）。
    """
    from deeparche.product.orch.workspaces import require_trusted

    def _confirm(prompt: str) -> bool:
        try:
            return input(prompt).strip().lower() in ("", "y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False

    _plan = getattr(args, "invocation_plan", InvocationPlan())
    interactive = (not _plan.has_steps
                   and bool(getattr(sys.stdin, "isatty", lambda: False)()))
    # `--allow-workdir <路径>` 是**显式动作**（定稿 3·终）：路径须与实际工作目录
    # 一致才计授权（normalize 双侧——短路径/大小写不误伤）；不一致 ⇒ 可见拒绝。
    allow_val = getattr(args, "allow_workdir", None)
    allow_flag = False
    if str(allow_val or "").strip():
        from deeparche.product.orch.workspaces import normalize_path
        if normalize_path(str(allow_val)) == normalize_path(work_dir):
            allow_flag = True
        else:
            print(f"{RED}Error: --allow-workdir 路径与实际工作目录不一致："
                  f"{allow_val} ≠ {work_dir}{RESET}")
            print(f"  授权是显式动作——请指向实际目录：--allow-workdir \"{work_dir}\"")
            from deeparche.product.orch.workspaces import TrustDecision
            return TrustDecision(False, "refused", None, tuple(),
                                fix_hint=f'--allow-workdir "{work_dir}"')
    decision = require_trusted(
        work_dir, interactive=interactive, allow_flag=allow_flag,
        confirm=_confirm if interactive else None)
    from deeparche.product.cli.banner import print_trust_display
    # 两档密度（2026-10-11 用户裁定）：默认**精简**（层名 + 状态标记）；
    # `[display].verbose` / `/verbose` ⇒ 明细（层头 + 目录 + 文件名）——长路径只在需要时进屏。
    # 2026-10-20（item 2）：允许调用方关掉（启动台统一渲染时由 CONFIG 分区呈现；
    # **拒绝路径**仍由本函数打印错误/修复指引，不受 show 影响）。
    if show:
        print_trust_display(decision, detail=bool(getattr(args, "verbose", None)))
    if decision.allowed and decision.mode == "allow-flag":
        try:
            from deeparche.product.orch.approval import audited_decision
            # U3 单点：决策审计须经 audited_decision（截断/容错策略收单点）
            audited_decision(work_dir, "workspace-trust", "allow-flag",
                             summary=f"--allow-workdir 显式授权未登记目录：{work_dir}")
        except Exception:            # noqa: BLE001 —— 审计失败不阻断启动（可见提示）
            print(f"{DIM}[提示] 审计日志写入失败（门禁已放行——--allow-workdir）{RESET}")
    if not decision.allowed:
        print(f"{RED}Error: 未登记工作区，拒绝启动：{work_dir}{RESET}")
        if decision.fix_hint:
            print(f"  {decision.fix_hint}")
    return decision


def _make_confirm(work_dir: str) -> Any:
    """命令确认注入（**单点**——`CommandContext` 的 `confirm` 实参只由本函数产出）。

    为什么单独成函数（2026-10-20 真实 CLI 测试）：本处原先是一个内联 lambda
    `lambda prompt, command="", args="": _confirm_yn(...)`——**形参 `args` 遮蔽了
    外层 argparse 的 `args`**，任何要读外层 `args` 的分支都拿不到真值（首版写
    `batch=bool(getattr(args, "exec", None))` 时它恒为 None，修了等于没修，且从
    代码上完全看不出）。抽成函数后闭包内不再出现与外部同名的形参，这类遮蔽从
    结构上不可能发生；同时本函数可直接被测（不需要装配整个 CLI）。

    ⚠ 语义（2026-10-20 用户裁定 C）：**`--exec` 批处理同样走 approval bus**——
    面板会打印待批 id 与 `/decide … allow|deny` 的作答命令，外部主体（另一个
    终端 / 父代理）作答即继续；无人作答会一直等（可用 `DACH_APPROVAL_TIMEOUT_S`
    设上限）。此前一版在此处做批处理 fail-fast，依据是"批处理没有决策方"——
    该前提不成立（外部主体可作答），且把一个本就可用的能力砍掉了。

    Args:
        work_dir: 确认请求的落点工作区（待批记录写这里）
    """
    def _confirm(prompt: str, command: str = "", cmd_args: str = "") -> bool:
        return _confirm_yn(prompt, work_dir=work_dir, command=command,
                           args=cmd_args)
    return _confirm


def _build_command_ctx(objs: dict, *, args, runtime, history, cost_display,
                       messages_log) -> Any:
    """构造命令上下文（**可重入**——启动期与工作区重载期**同一段代码**）。

    ⚠ 这是"命令真源"的**唯一构造点**。`command_ctx` 是 REPL/命令层每轮取引用的
    真源（`product/cli/consume.py::_sync_repl_refs`：loop / context /
    current_session_id / messages_log / cost_tracker）。**工作区重载必须经本函数
    产出新 ctx 并原地更新真源**——否则每轮同步会把旧引用覆盖回去
    （实测：`/cd` 后显示已切换，但模型看到的 `cwd` 仍是旧目录）。

    Args:
        objs: 装配产物字典（`_do_assemble` 的返回——键见该函数 return）。
        args / runtime / history / cost_display: 展示特有字段（`main()` 局部）。
        messages_log: 会话日志共享列表（**新会话 = 新列表**——工厂基参不设）。
    """
    from functools import partial

    from deeparche.product.api.commands import command_context_from

    tools_cfg = objs.get("tools_cfg") or {}
    toml_config = objs.get("toml_config") or {}
    _session_config = getattr(objs.get("result"), "session_config", None)
    _agent_settings = resolve_agent_directory_settings(toml_config)
    # 命令确认注入：`--exec` 批处理与交互式**同一语义**——非 TTY 时走 approval
    # bus（面板打印待批 id 与 `/decide` 作答命令），外部主体作答即继续。不做
    # 批处理特判（2026-10-20 用户裁定 C：批处理一样可以有决策方，特判会砍掉一个
    # 本就可用的能力；无人作答时的等待上限用 `DACH_APPROVAL_TIMEOUT_S`）。
    return command_context_from(
        objs["result"],
        session_mgr=objs["session_mgr"],
        emit=_cli_emit,
        confirm=_make_confirm(objs.get("work_dir") or ""),
        select=_cli_select_adapter,
        render_history=partial(_cli_render_history_adapter,
                               args=args, history=history),
        # ---- 展示特有字段（工厂标准映射之外）----
        # P2（2026-09-25）：CLI 本地命令表注入——/help（注册表命令）合并展示
        # 「本地命令（仅 CLI）」段；WebUI/--exec 无此段
        local_commands=LOCAL_COMMANDS,
        providers=objs["providers"], active_spec=objs["active_spec"], args=args,
        runtime=runtime, history=history, prompts_cfg=objs["prompts_cfg"],
        toml_config=toml_config, cost_presets=objs["cost_presets"],
        command_visibility=getattr(
            _session_config, "command_visibility", None),
        messages_log=messages_log,  # 会话日志共享列表（工厂基参不设——overrides 唯一来源）
        cost_display=cost_display,
        thinking_effort=args.thinking_effort,
        # persistent 阈值（[tools.persistent] max_tokens——**默认值单源**
        # 在 ToolLimits；A2 2026-10-16：此前此处自带 2048 字面量 ⇒ 双源）
        persistent_max_tokens=build_tool_limits(tools_cfg).persistent_max_tokens,
        # 模型/参数显式契约（命令不再直接访问 args）
        model=args.model or "", provider=args.provider or "",
        thinking=bool(args.thinking),
        max_output_tokens=args.max_output_tokens,
        context_window=args.context_window,
        media_exts=objs["media_exts"],
        history_max=args.history_max,
        compact_soft=args.compact_soft, compact_hard=args.compact_hard,
        compact_force=args.compact_force, compact_tail=args.compact_tail,
        verbose=args.verbose,
        # 预设目录声明（/agent 刷新发现时透传）
        agents_dirs=list(_agent_settings.values),
        agents_include_defaults=_agent_settings.include_defaults,
    )



def _load_config_ready(work_dir: str) -> dict:
    """读配置——**保证来源层 `.env` 已就绪**（"env → config" 的**单源序列**）。

    为什么需要它（2026-10-16 用户实测报障）：`load_config` **自身不加载 `.env`**
    ——那会绕过 `AgentFacade` / `ProductRuntime` 的 `load_env=False` 隔离契约
    （见 `product/orch/config.py::load_config` 的说明与既有回归测试
    `test_agent_facade::test_facade_loads_env_default`）。契约是"**环境就绪由
    调用方保证**"，而 CLI 有**两处**读配置：`main()` 的早读（argparse 默认值来自
    配置）与 `_do_assemble()`（装配）。

    早读此前**漏了** `load_env` ⇒ 解析 `${VAR}` 时环境里还没有 `.env` 的值 ⇒
    `resolve_env_tree(strict=False)` 对**每个**引用都告警——实测每次启动 9 条
    `[配置] 配置.providers.*.api_key 引用的环境变量 … 未设置（该字段保留原样）`，
    而变量其实都写在 `.env` 里（用户会以为配置坏了）。

    本函数把"先 `load_env` 再 `load_config`"收成**一处**，两个调用点都走它
    （序列单源——与工作区切换的 `product/orch/reload.py` 同一纪律）。
    `load_env` 幂等（`精确 > 模糊` 覆盖式写入），重复调用无副作用。
    """
    load_env(work_dir)
    return load_config(work_dir)


def _startup_mcp_factory(tools_cfg: dict, work_dir: str,
                                  toml_config: dict):
    """装配期 MCP 工厂：创建即登记 close——启动中断不残留 MCP 子进程。"""
    def _factory(reg):
        mgr = make_mcp_manager(
            reg, tools_cfg, work_dir,
            mcp_config=toml_config.get("mcp") or {})
        _register_startup_cleanup("mcp", mgr)
        return mgr
    return _factory


def _do_assemble(target: str, *, args, emit: Any = None,
                 startup: bool) -> dict:
    """完整装配（**单源**——启动期与工作区重载期同一段代码）。

    把 `target` 作为工作区：加载配置 / 权限 / 指令 / 技能 / MCP / 预设 / 沙箱
    → 装配（`assemble_session`——它本身建**新会话**）→ 解构装配产物 + 接线。

    **为什么是"重装配"而不是"窄化重建"**：配置 / 权限 / 指令 / 技能 / MCP /
    预设全部在装配期固化 ⇒ 只重建执行面（sandbox / 工具闭包 / 渲染 / 会话目录 /
    checkpoint）会让"切到新项目后那里的 `AGENTS.md` / 权限 / 技能不生效"。

    Args:
        startup: True = 进程启动装配（唯一允许沿用 `--session` 恢复语义的
            入口）；False = `/cd` / `/workspace use` 的工作区重装配（总是
            新 pending 会话，不得携带启动恢复状态）。新会话无论哪种都只
            创建内存 pending，不落盘。

    返回：装配产物字典（`main()` 首次解构到局部变量；工作区重载期解构到 `env`）。
    失败（配置/预设解析错误）**raise ValueError**——调用方决定退出还是可见失败
    （重载期不得 `sys.exit`）。
    """
    # 启动期由调用方注入**收集器**（启动台统一渲染——装配期不直接 print）；
    # 重载期沿用 `_cli_emit`（保留 `/cd` 后的可见反馈）。
    em = emit or _cli_emit
    _STARTUP_CLEANUPS.clear()
    if not startup and getattr(args, "session", None):
        raise ValueError(
            "工作区重装配不得携带 --session 恢复状态（启动与会话恢复"
            "互斥）")
    work_dir = target
    # ⚠ `args.work_dir` 必须同步：工具注册工厂 `orch/app.py::_make_register_builtin_tools`
    # 内的 `_wd = resolve_work_dir(args.work_dir)`）与沙箱锚都取它——不同步会让
    # **工具闭包仍指向旧目录**（实测：切换后 `file_read(".")` 仍列旧目录内容）。
    args.work_dir = target

    # `.env` 就绪 + 读 TOML 配置（**单源序列**——见 `_load_config_ready`：
    # `load_config` 自身不加载 `.env`，环境就绪由调用方保证；本处既是启动装配
    # 也是工作区切换的装配点，故 `.env` 必须按**目标**工作区重新加载）
    toml_config = _load_config_ready(work_dir)
    session_defaults = resolve_session_config(toml_config)

    # 注：`args` 由 `main()` 解析**一次**后传入——本方法只按**目标工作区**的配置
    # 重设其配置派生字段（provider/model/max_turns/thinking，见下）

    # C4b（2026-09-24——命令面收束）：旧平行 flag **已删除**（--exec 同路径替代，
    # 不留弃用别名）——内部**属性契约保留**（装配/命令/横幅读取；None = 未显式 →
    # 配置链解析；运行期经 /provider /model /thinking /max-turns /sessions resume 切换）。
    # S2 会话自动命名并入通道 C（`[model_calls.title]` 默认开——配置即开关）。
    args.session_id = None
    args.agent = None
    # H1 修正（2026-09-25——C4b 回归）：--provider 删除后此处曾硬置 None——
    # [agent] provider 配置链被跳过（CLI 落到注册表第一个供应商；服务面
    # default_provider 保留同链）。恢复 argparse 时代 default 语义。
    args.provider = session_defaults.agent_provider or None
    args.model = None

    # 注：auth 快速配置分支在 `main()`（**只做一次**——配置后退出）——本方法不重复

    from deeparche.product.cli.auth import run_first_run_guide
    resolved = _resolve_providers_and_model(
        args, toml_config, emit=em,
        guide=lambda key_env="": run_first_run_guide(
            key_env or None, work_dir=work_dir))
    if resolved is None:
        # 配置错误（重载期不得 sys.exit——由调用方决定退出或可见失败）
        raise ValueError("供应商/模型解析失败（配置错误）")
    (providers, active_spec, start_model, cost_presets, pricing,
     pricing_source) = resolved

    # 模型级配置解析（配置文件/模型能力表）+ 有效值回写（仅下游展示/装配副本）
    model_cfg = _apply_model_level_config(
        start_model, toml_config, spec=active_spec)
    args.thinking = model_cfg["thinking"]
    args.thinking_effort = model_cfg["thinking_effort"]
    args.max_output_tokens = model_cfg["max_output_tokens"]
    args.context_window = model_cfg["context_window"]
    # 生效的**模型/供应商**也回写（同上：`args.model = None` 只是"未显式"的**输入**
    # 语义；解析之后下游要的是**生效值**）。不回写 ⇒ `ctx.model` / `ctx.provider`
    # 为空（`repl.py` 每轮还会把 `ctx.model` 同步回 `args.model`，把空值带回）。
    args.model = start_model
    args.provider = str(getattr(active_spec, "id", "") or "") or args.provider

    # 装配准备：媒体扩展名 / 工具过滤 / 提示词 / 安全 / 工作区基准
    media_exts = resolve_media_exts(
        (toml_config.get("tools") if isinstance(toml_config, dict) else None))
    tools_cfg = toml_config.get("tools", {}) if isinstance(toml_config, dict) else {}
    prompts_cfg = toml_config.get("prompts", {}) if isinstance(toml_config, dict) else {}
    safety_cfg = toml_config.get("safety", {}) if isinstance(toml_config, dict) else {}
    # work_dir 已在配置读取之前解析好（`--work-dir` 预扫——配置读取的锚，见上）；
    # 此处不再重复解析（避免两处各取一次造成"谁说了算"再分叉）。

    # 注：**配置来源展示**在 `main()`（启动期，与信任门禁同序——保证 banner 的
    # `config[...]` 行与「配置来源」行同锚）与 `_reload_workspace`（重载后展示
    # 新来源层）——本方法只负责装配，不打印。

    # 注：**启动信任门禁**在 `main()`（只做一次——`--allow-workdir` 是启动期
    # 显式授权，路径须与启动工作目录一致）。运行期切换由序列的
    # `is_trusted_workspace` 把关（单源）——本方法不重复校验启动参数。

    hooks = load_global_hooks(toml_config, work_dir)

    presets_resolved = _discover_start_preset(args, toml_config, emit=em)
    if presets_resolved is None:
        raise ValueError("智能体预设发现失败")
    agent_presets, default_preset, start_preset_name, start_preset = presets_resolved

    # 工具面策略（0.50.0）：global + 启动智能体 -> 单一 effective PolicySpec。
    # 用户工具加载/产品注册/视图过滤共用同一对象（DEC-000096）。
    from deeparche.product.tools.policy import effective_policy
    _startup_policy = effective_policy(
        tools_cfg, getattr(start_preset, "tool_policy", None),
        agent_source=f"智能体预设 {start_preset.name!r}")
    tool_registrars, extra_dirs = _load_user_tool_registrars(
        toml_config, work_dir, policy=None)

    # 异步执行（2026-08-03）：后台任务容器——经 BuildConfig 官方通道传入
    from deeparche.core.background import BackgroundRunner
    background_runner = BackgroundRunner()
    # 注：`[tools] default_async` 由**装配层自持**（`assembly.py` 读 `cfg.tools_cfg`
    # 并传入 bootstrap）——此处不再重复计算（2026-10-11 ruff F841：此前算了没用）。

    # 统一编排层装配（2026-08-04——编排逻辑归 orch/assembly.py）
    from deeparche.product.orch.assembly import AssemblyConfig, assemble_session

    # 会话管理器（2026-08-16 有状态子代理：装配前创建）
    # S3 2026-09-12（平台零约定）：默认目录由产品层提供（本地级/会话）
    # 2026-10-13（构造单源 + **路径锚修复**）：改经 `make_session_store`。此前传的是
    # **相对常量** `SESSIONS_DIR`（`Path(".deeparche")/"sessions"`）⇒ 锚 **cwd**；
    # 而服务面与工具状态锚 **work_dir** ⇒ `--work-dir X`（X≠cwd）时会话落 cwd、
    # 工具状态落 X（`/fork` 复制的源目录与状态真实落点不是同一个目录）。
    session_mgr = make_session_store(sessions_dir(work_dir))
    # Skill 管理器单实例（2026-09-10 Phase 1 修复）：装配与热重载共用
    # （此前各建一个——热重载刷新后工具绑定到第二个实例、装配侧残留旧实例）
    skill_manager = make_skill_manager(work_dir, toml_config)

    # 可变引用容器（persistent ctx / 热重载 mcp / completer registry——装配后填充）
    # 2026-10-13：新增两槽服务**会话级工具状态**（todo/goal）的接线——
    # `session_id`（装配期已知值，`--task` 单任务路径靠它——该路径在
    # `command_ctx` 创建**之前**执行）· `command_ctx`（**运行期活真源**：
    # 交互 REPL 与 `--exec` 脚本都走它——脚本模式在 `command_ctx` 之后执行，
    # `/sessions resume all X` 经命令分发直接改它 ⇒ 自动跟随）。此前装配层从 `ctx`
    # （= ContextManager）取 `current_session_id` ⇒ 恒 None ⇒ 工具永远退回内存
    # （真实 CLI 实测：todo 调用成功但状态从不落盘）。
    mcp_ref: dict = {"mgr": None}
    #: hot reload 的 agent 源共享句柄（CLI 提供源集时由装配末尾填充；
    #: catalog/components/master_tools 只有装配后存在）。
    hot_ref: dict = {}
    ctx_ref: dict = {"ctx": None, "command_ctx": None, "session_id": ""}
    loop_ref: dict = {"loop": None, "registry": None}

    # F25B：配置覆盖只来自配置文件/运行期命令；CLI 不再构造显式覆盖层。
    session_overrides = SessionOverrides()
    # H1 2026-09-25（统一模板占位符）：CLI 面渲染上下文（live 取值——
    # command_ctx（命令唯一真源）→ env（REPL 会话引用）→ 装配初值
    # （--task 单任务路径在 env 之前执行）；/sessions resume /provider /model /agent
    # 切换后自动生效，无需重建）
    from deeparche.product.orch.template import RenderContext
    _h1_face: dict = {}

    def _h1_live(kind: str) -> str:
        """CLI 面动态值（多级 live 源——脚本/REPL 同源）。"""
        ctx = _h1_face.get("command_ctx")
        env = _h1_face.get("env")
        if kind == "session_id":
            val = (getattr(ctx, "current_session_id", None)
                   or getattr(env, "current_session_id", None))
        elif kind == "provider_id":
            spec = (getattr(ctx, "active_spec", None)
                    or getattr(env, "active_spec", None))
            val = getattr(ctx, "provider", None) or getattr(spec, "id", None)
        elif kind == "model":
            adapter = getattr(getattr(getattr(env, "loop", None), "llm", None),
                              "adapter", None)
            val = getattr(ctx, "model", None) or getattr(adapter, "model", None)
        else:  # agent_name
            preset = (getattr(ctx, "start_preset", None)
                      or getattr(env, "start_preset", None))
            val = getattr(preset, "name", None)
        return str(val or _h1_face.get(kind) or "")

    render_ctx = RenderContext(
        session_id=lambda: _h1_live("session_id"),
        work_dir=work_dir,
        provider_id=lambda: _h1_live("provider_id"),
        model=lambda: _h1_live("model"),
        agent_name=lambda: _h1_live("agent_name"),
    )
    # 产品工具面注册 + **子实例装配**回调（F3 2026-10-13：同一注册路径，实例绑定不同）
    _register_product_tools, _assemble_child_tools = _make_register_builtin_tools(
        toml_config, args, tools_cfg, media_exts, ctx_ref, emit=em,
        # 0.50.0 Phase 3：定义池只按全局 [tools.policy] 注册；per-agent
        # 准入在 scoped registry 构建时应用（不再固化启动预设策略）。
        policy=None)
    from deeparche.product.api.commands import register_commands
    try:
        result = assemble_session(AssemblyConfig(
            work_dir=work_dir,
            toml_config=toml_config,
            args=args,
            overrides=session_overrides,
            active_spec=active_spec,
            api_key=resolve_api_key(active_spec),
            # 供应商注册表（模型选择能力：双段跨供应商解析/凭证校验 + model_info 目录）
            providers=providers,
            cost_presets=cost_presets,
            start_model=start_model,
            pricing=pricing,
            media_exts=media_exts,
            tools_cfg=tools_cfg,
            effective_policy=_startup_policy,
            prompts_cfg=prompts_cfg,
            safety_cfg=safety_cfg,
            hooks=hooks,  # A2（2026-08-16）：配置级 hook（[hooks] 节加载）
            tool_registrars=tool_registrars,
            register_tools=_register_product_tools,
            # always-on 业务命令层：随 scoped registry 构建（不参与 policy）
            always_on_commands=register_commands,
            subagent_child_tools=_assemble_child_tools,
            thinking_efforts=model_cfg["thinking_efforts"],
            max_output_tokens=model_cfg["max_output_tokens"],
            context_window=model_cfg["context_window"],
            capabilities=_media_capabilities(model_cfg, media_exts),
            sampling=model_cfg["sampling"],  # 2026-08-16 A3——采样参数面
            session_mgr=session_mgr,
            # 后台等待语义——CLI 用 detach（主回合结束、子代理继续）
            wait_policy="detach",
            # 2026-12-05（统一延迟会话物化）：启动（含 --session 由随后的
            # /sessions resume 接管）与 /cd 重装配都只建内存 pending——
            # 装配不得先落空 journal；命令/首轮才 materialize。
            bind_new_session_journal=False,
            subagent_tool_register=(
                lambda reg, mgr: register_subagent_tool(
                    reg, mgr, providers, toml_config, cost_presets)),
            skill_tool_register=_register_skill_tools,
            skill_manager=skill_manager,
            mcp_manager_factory=_startup_mcp_factory(
                tools_cfg, work_dir, toml_config),
            # MCP 活引用容器（装配/热重载/命令闭包共用同一对象）
            mcp_ref=mcp_ref,
            # 热重载源由装配按 [tools] 配置单点构造（不接受外部源表）
            hot_reload_ref=hot_ref,
            presets=agent_presets,
            agent_catalog=agent_presets,
            default_preset=default_preset,
            start_preset_name=start_preset_name,
            start_preset=start_preset,
            render_ctx=render_ctx,
        ))
    except ValueError:
        # 配置解析/校验错误（文案自带 节.键与期望——单一来源）
        raise
    # Phase 5 收尾：CLI 回合驱动统一经 ChannelHost（loop 模式）
    from deeparche.product.orch.channel import ChannelHost
    loop = ChannelHost.for_loop(result.loop)
    context = result.context
    session = result.session
    cost_tracker = result.cost_tracker
    components = result.components
    current_session_id = result.current_session_id
    # H1：装配初值入 live holder（--task 单任务路径在 command_ctx/env 之前执行）
    _h1_face.update(
        session_id=current_session_id,
        provider_id=getattr(active_spec, "id", ""),
        model=start_model,
        agent_name=start_preset_name,
    )
    background_runner = result.background_runner
    subagent_mgr = result.subagent_mgr
    global _ACTIVE_SUBAGENT_MGR
    _ACTIVE_SUBAGENT_MGR = subagent_mgr
    subagent_configs = result.subagent_configs
    subagent_policy = result.subagent_policy
    # 0.50.0 Phase 3：命令/补全/REPL 消费 scoped registry（当前 agent 能力集）；
    # 全量定义池只在 result.master_tools（诊断/构建源）。
    master_tools = result.tools
    start_preset = result.start_preset
    # 2026-08-24（热重载）：装配完成后填充 mcp_ref（refresh 闭包延迟取 MCPManager）
    mcp_ref["mgr"] = getattr(components, "mcp_manager", None)
    # 能力快照启动同步（2026-09-15 A5）——**2026-10-13 收口到装配**
    # （`product/orch/assembly.py`）：此前只此一处调用 ⇒ 服务面从不对比/从不写基线。
    # 现由 `assemble_session` 统一做（时序相同：装配后、首回合前）⇒ 本处不再调用
    # （单源——避免"第二接线点"回潮）。
    # 目标「重启保护」**已迁至恢复路径**（2026-10-13）：goal 自 R4 起是**会话级**
    # （落点 `<sid>.state/goal.json`），启动期建的是**新会话** ⇒ 不存在"上次未收口的
    # 目标"；此处旧实现传 `GoalStore(work_dir)`（未注入会话 state ⇒ 读**内存** store）
    # ⇒ **恒空转**（可证明：新进程内存为空）。真正需要保护的时刻 = **恢复既有会话**
    # ⇒ 见 `product/orch/restore.py::apply_goal_guard`（CLI /sessions resume、--task、服务面
    # 同一 apply 单源；否则恢复后回合边界会立即自动续跑烧预算）。
    # persistent 工具 context 绑定（装配后填充——工具执行时经闭包取）
    ctx_ref["ctx"] = context
    # 会话级工具状态的装配期值（`--task` 单任务路径不经 command_ctx ⇒ 靠它；
    # 交互 REPL 建立 command_ctx 后以那里为准——见下方 `ctx_ref["command_ctx"]`）
    ctx_ref["session_id"] = current_session_id
    # 运行期能力钩子**不在此处接线**（2026-10-15 修正）：此前把 `rebind_sandbox`
    # 赋给 `context`（= ContextManager），而命令读的是 `command_ctx`
    # （CommandContext）⇒ **注错对象**（全仓零消费者 = 死代码）。现统一在 `main()`
    # 的 `command_ctx` 构造后**单点注入**（见下方 `_inject` 段）。
    # 命令分发/补全 scoped registry（0.50.0 Phase 3）
    loop_ref["registry"] = master_tools
    loop_ref["loop"] = loop
    # api 业务命令已由 CapabilitySetBuilder 以 always-on 层注入每个
    # scoped registry；此处不再向任何注册表补注册。
    agent_prompt_text = result.agent_prompt_text

    return {
        "result": result,
        "loop": loop,
        "context": context,
        "session": session,
        "cost_tracker": cost_tracker,
        "components": components,
        "current_session_id": current_session_id,
        "background_runner": background_runner,
        "subagent_mgr": subagent_mgr,
        "subagent_configs": subagent_configs,
        "subagent_policy": subagent_policy,
        "master_tools": master_tools,
        "start_preset": start_preset,
        "agent_prompt_text": agent_prompt_text,
        "active_spec": active_spec,
        "start_model": start_model,
        "providers": providers,
        "pricing": pricing,
        "pricing_source": pricing_source,
        "cost_presets": cost_presets,
        "work_dir": work_dir,
        "toml_config": toml_config,
        "session_mgr": session_mgr,
        "render_ctx": render_ctx,
        "tool_registrars": tool_registrars,
        "extra_dirs": extra_dirs,
        "hooks": hooks,
        "skill_manager": skill_manager,
        "agent_presets": agent_presets,
        "default_preset": default_preset,
        "tools_cfg": tools_cfg,
        "prompts_cfg": prompts_cfg,
        "media_exts": media_exts,
        "model_cfg": model_cfg,
        "session_overrides": session_overrides,
        "mcp_ref": mcp_ref,
        "ctx_ref": ctx_ref,
        "loop_ref": loop_ref,
        "_h1_face": _h1_face,
    }


def _rebind_after_reload(*, env: Any, command_ctx: Any,
                         old_components: Any, live_ctx_ref: dict,
                         reload_hook: Any, media_builder: Any = None) -> None:
    """`/cd` · `/workspace use` 重装配后的**单点重绑**（装配链审计 F1–F4/F6）。

    为什么抽成模块级函数：这些事此前散在 `_reload_workspace` 闭包里——闭包要跑到
    需要 prompt_toolkit 输入栈，只能靠源码结构锁守卫（弱）。抽出来后
    `tests/test_reload_chain_complete.py` 用 fake env/ctx 做**行为断言**。

    五件事（缺一即「重装配链断裂」）：

    - **F1** 活引用槽写回：`live_ctx_ref["command_ctx"]` 里的 `command_ctx` 是装配期
      占位 `None`，容器 `clear()+update()` 之后活槽被清空 ⇒ 会话级工具状态降级为静态
      `session_id`（`/sessions resume` 后不再跟随）；
    - **F2** 旧热重载停掉：重装配 `start()` 了新 manager，旧的不停即泄漏线程并继续
      刷新**已死**注册表；
    - **F3** 模块级 `_ACTIVE_SUBAGENT_MGR` 指向新 manager（退出清理用它，否则杀旧实例、
      新会话的子代理空悬）；
    - **F4** `env.cached_media_parts` 按**新模型能力**重建（否则媒体门控按旧模型）；
    - **F6** 子代理审批 tick 重接线：重装配产生**新** `background_runner`（`tick`
      初始为 `None`）⇒ 用新 `command_ctx` 的新 loop/runner + 新 `subagent_mgr`
      重新调用既有 `_wire_subagent_approval_tick`（不复制第二套实现、不闭包捕获旧
      env），否则工作区切换后 turn-boundary tick 丢失，父线程不再推进子代理审批。

    另外重新注入能力钩子（`reload_workspace` / `rebind_sandbox` / `sandbox_mode`）——
    `_new_ctx` 没有这些属性，`__dict__.update` 不会覆盖。
    """
    global _ACTIVE_SUBAGENT_MGR
    live_ctx_ref["command_ctx"] = command_ctx                       # F1
    _old_hr = getattr(old_components, "hot_reload_manager", None)   # F2
    if _old_hr is not None and hasattr(_old_hr, "stop"):
        _old_hr.stop()
    _ACTIVE_SUBAGENT_MGR = getattr(env, "subagent_mgr", None)       # F3
    # F6：新 runner 的 tick 必须指回新 manager/新 loop（工作区/`/cd` 重装配）。
    from deeparche.product.cli.approval_ui import _wire_subagent_approval_tick
    _wire_subagent_approval_tick(
        command_ctx, getattr(env, "subagent_mgr", None),
        work_dir=str(getattr(env, "work_dir", "") or ""))
    _builder = media_builder or _build_media_parts                  # F4
    env.cached_media_parts = _builder(
        getattr(env, "args", None),
        capabilities=getattr(getattr(command_ctx, "loop", None),
                             "capabilities", None))
    command_ctx.reload_workspace = reload_hook
    command_ctx.rebind_sandbox = live_ctx_ref.get("rebuild_sandbox")
    command_ctx.sandbox_mode = str(live_ctx_ref.get("sandbox_mode") or "") or "auto"
    # OUT-000240 C2：status 的 effective/source 真源（随重装配后的新装配槽）
    command_ctx.sandbox_runner = live_ctx_ref.get("sandbox_runner")
    command_ctx.sandbox_effective = (
        type(command_ctx.sandbox_runner).__name__
        if command_ctx.sandbox_runner is not None else "")
    command_ctx.sandbox_source = str(live_ctx_ref.get("sandbox_source") or "")
    # F5（OUT-424）：completer 捕获的 session_mgr/providers/work_dir 必须跟随
    # 重装配；对象本身不替换（`_repl_loop` 仍持同一实例）。
    _completer = getattr(env, "completer", None)
    _rebind = getattr(_completer, "rebind", None)
    if callable(_rebind):
        _rebind(session_mgr=getattr(env, "session_mgr", None),
                providers=getattr(env, "providers", None),
                work_dir=getattr(env, "work_dir", None))


def _run_config_command(argv: list[str]) -> int:
    """执行 `config init|auth`（**不读配置层、不装配会话**）。

    独立 parser 在配置加载前运行；配置损坏时 auth 仍是自救入口。
    """
    parser = _build_arg_parser(resolve_session_config({}),
                               channel_names=("cli",))
    args = parser.parse_args(list(argv[1:]))
    command = getattr(args, "config_command", None)
    if command not in ("init", "auth"):
        # `config` 子命令本身由 argparse required 子命令拒绝；此处兜底。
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
    """bootstrap 是否可交互（脚本模式判定由调用方从 plan 取得）。"""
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
    """执行 config init/auth（**不装配会话、不读密钥外的模型配置**）。"""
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
        from deeparche.product.orch.actions.config import init_config
        init_config(resolved, emit=lambda text, level="info": print(text))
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
    """--help/--version 在首次引导前退出（不依赖已存在的配置层）。"""
    if not any(a in ("-h", "--help", "--version") for a in argv[1:]):
        return
    parser = _build_arg_parser(resolve_session_config({}),
                               channel_names=("cli",))
    parser.parse_args(argv[1:])  # argparse help/version 自己 sys.exit


def _validate_no_config_args() -> argparse.Namespace:
    """无配置时先用真实 parser 校验 argv，避免未知 flag 被首次引导遮蔽。

    返回解析结果供首次引导从 `invocation_plan` 派生 interactivity；
    只做参数契约校验；不装配、不读配置层。
    """
    defaults = resolve_session_config({})
    parser = _build_arg_parser(defaults, channel_names=("cli",))
    args = parser.parse_args()
    problem = _validate_cli_args(args)
    if problem:
        print(f"Error: {problem}", file=sys.stderr)
        sys.exit(2)
    return args


def _main_impl() -> None:
    """CLI 主入口点（2026-08-26 审计任务B——薄壳编排：阶段细节见模块级辅助函数，
    原 1267 行内联逻辑按 参数解析→供应商/模型→装配→横幅→输入栈→命令上下文→REPL 分段提取）。"""
    # 警告过滤归位（2026-08-26 任务G——自模块导入副作用移入入口）：
    # requests/urllib3 版本不匹配警告为 SDK 依赖链已知无害警告
    warnings.filterwarnings("ignore", message=r".*doesn't match a supported version.*")
    # 内部提醒统一渲染（2026-09-15——见函数 docstring）
    _install_warning_formatting()

    # 控制台编码加固（2026-09-12——GBK 控制台 ¥/⚠ 崩断实测修复；先于一切输出）
    _harden_stdio()

    # 控制台模式卫生（2026-08-16——先于一切输入/服务：修复上次非正常退出
    # 遗留的 raw 模式；prompt_toolkit 初始化时会重新应用自己的模式）
    _reset_console_mode()

    # P6.2c：模块导入期已启动 startup heartbeat（早于重依赖导入）；
    # 这里幂等再调一次，覆盖少数在设置 env 后直接调用 main 的宿主。
    _start_supervisor_heartbeat()
    _sup_hb = _SUPERVISOR_HB
    _sup_hb_state = _SUPERVISOR_HB_STATE

    # 2026-10-01：子命令 `web` **已摘除**——`webui` 展示层封存归档
    # （`code/archived/webui/`，恢复步骤见其 `RESTORE.md` §2.1）。
    # 摘除理由：DSH 宿主提供对话界面，不再自养第二套 WebUI；留着委托会
    # 使 CLI 在归档后 import 失败（守卫 `scripts/check_face_residue.py` 机械拦住）。

    # config init|auth 是独立生命周期：先于配置加载/会话装配处理。
    # 必须是第一个参数；运行参数不属于 config 子命令（argparse 会拒绝）。
    if sys.argv[1:2] == ["config"]:
        sys.exit(_run_config_command(sys.argv))
    _reject_removed_config_flags(sys.argv)

    # work_dir 锚（2026-10-11 用户裁定 A：统一到 `--work-dir`）——这是**配置读取的锚**。
    # 为什么必须在这里先解析一次：argparse 的默认值来自配置（`session_defaults`），
    # ⇒ 必须先读配置；而"配置从哪读"又取决于 `--work-dir` ⇒ 先预扫该 flag（主 parser
    # 稍后照常解析，同一命令行 ⇒ 值一致）。
    # 此前这里硬用 `os.getcwd()`：cwd ≠ `--work-dir` 时**读 cwd、写 work_dir**
    # （读写不同源），横幅显示的层也与实际加载的层不符。
    work_dir = resolve_work_dir(_early_work_dir_arg())

    # 无配置时 --help/--version 仍需可用；有配置时走正常 parser，保留
    # 当前工作区动态 channel choices。
    if resolve_config_source(work_dir).dir is None:
        _early_help_or_version(sys.argv)

    # 首次引导：两级都没有配置时，先 target → init → auth，再继续本次启动。
    # 非交互（--exec/--task/管道）由 resolver 可见报错，不静默选层。
    if resolve_config_source(work_dir).dir is None:
        # 未知 flag/非法范围不得被首次引导遮蔽；真实 parser 同时产出 plan。
        _boot_args = _validate_no_config_args()
        _boot_plan = getattr(_boot_args, "invocation_plan", InvocationPlan())
        _rc = _run_bootstrap_command(
            work_dir, do_init=True, do_auth=True, target=None,
            interactive=(not _boot_plan.has_steps and _stdin_interactive()),
            show_tip=True)
        if _rc != 0:
            sys.exit(_rc)

    # 命令行解析（**只解析一次**）：`args` 是可变对象——装配期按**目标工作区**的
    # 配置派生字段重设（provider/model/max_turns/thinking，见 `_do_assemble`）。
    # 为什么在此处先读一次配置：argparse 的默认值来自配置（`session_defaults`）。
    # ⚠ 必须经 `_load_config_ready`（先 `.env`）——2026-10-16 修复：此前直接
    # `load_config` ⇒ 每次启动误报一批"引用的环境变量 … 未设置"。
    toml_config = _load_config_ready(work_dir)
    session_defaults = resolve_session_config(toml_config)
    # 渠道 choices 必须在 parse_args 前从当前工作区注册表得到；
    # 扫描只读 channel.toml，不 import entry（entry 只在 Launcher.activate 时加载）。
    from deeparche.product.channels import build_channel_registry
    _channels_cfg = toml_config.get("channels") or {}
    _channel_dirs = ((_channels_cfg.get("directories")
                      if isinstance(_channels_cfg, dict) else None) or [])
    channel_registry = build_channel_registry(
        work_dir, extra_dirs=_channel_dirs)
    channel_names = tuple(d.name for d in channel_registry.enabled_channels())
    args = _build_arg_parser(
        session_defaults, channel_names=channel_names).parse_args()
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

    # 非 CLI 渠道不承载 CLI host 的任务/命令/supervisor 能力——先于 legacy 分支拒绝。
    if args.channel != "cli" and (
            plan.has_steps or getattr(args, "supervise", False)
            or getattr(args, "session", None)):
        print("Error: 非 CLI 渠道不支持 --task/--exec/--supervise/--session"
              "（这些是 CLI host 能力）", file=sys.stderr)
        sys.exit(2)

    # P6.2：supervisor 父进程入口（只包装 task/sessions resume；不进入第二条执行路径）
    if getattr(args, "supervise", False):
        from deeparche.product.cli.supervise import run_cli_supervisor
        sys.exit(run_cli_supervisor(
            args, list(sys.argv[1:]), work_dir, toml_config, plan))

    # 配置来源 / 信任展示并入**统一启动台**（item 2 2026-10-20）：
    # 不再各自 print —— `build_startup_report` 从同一份数据组装，`print_startup`
    # 是唯一打印点（`describe_config_sources` 仍保留：重载期与测试继续使用）。
    # ⚠ 顺序：先门禁（拒绝即退出，不花装配成本），再装配。
    gate = _startup_trust_gate(args, work_dir, show=False)
    if gate is not None and not gate.allowed:
        sys.exit(3)          # 拒绝 ⇒ 不进入（定稿 3：明确说明与退出码）
    startup_view = ""
    if startup_session:
        _preflight_rc, startup_view, _startup_parent = (
            _preflight_startup_session(work_dir, str(startup_session)))
        if _preflight_rc:
            sys.exit(_preflight_rc)
        if startup_view == "subagent" and _startup_parent:
            if session_active(work_dir, _startup_parent):
                print(f"Error: 父会话 {_startup_parent} 仍在运行——"
                      "子会话不能以根身份恢复（不静默 promote）。",
                      file=sys.stderr)
                print("  如需显式脱离父子链："
                      f"--exec \"/sessions resume subagent "
                      f"{startup_session} --detach\"", file=sys.stderr)
                sys.exit(2)

    # 宿主分路：同一进程只激活一种宿主。
    # cli -> 下方 legacy 装配（行为不变）；其它渠道 -> ProductRuntime 唯一 API host。
    if args.channel != "cli":
        options = ChannelHostOptions(
            work_dir=work_dir,
            channel=args.channel,
            provider=getattr(args, "provider", None),
            model=getattr(args, "model", None),
            agent=getattr(args, "agent", None),
        )
        sys.exit(launch_host(options, registry=channel_registry))

    # 装配（**单源**——与工作区重载期同一段代码）。
    # 启动期注入**收集器**：装配期的 em/warn 不直接打印，由启动台统一呈现；
    # 重载期默认 `_cli_emit`（保留 `/cd` 后的可见反馈）。
    startup_emit: list[tuple[str, str]] = []
    import warnings as _warnings
    from deeparche.product.orch.checkpoint import (
        SnapshotUnavailable as _SnapshotUnavailable)
    try:
        with _warnings.catch_warnings(record=True) as _caught:
            _a = _do_assemble(
                work_dir, args=args, startup=True,
                emit=lambda text, level="info": startup_emit.append((text, level)))
    except _SnapshotUnavailable as exc:
        # 2026-11-13（OUT-000236）：on_failure="fail" 的领域化错误——
        # 干净呈现（不打印 Python 栈），按配置中止启动。
        print(f"快照不可用：{exc}", file=sys.stderr)
        print("（[snapshot].on_failure=\"fail\"——按配置中止启动；"
              "改为 \"skip\" 或放宽预算/超时后可继续）", file=sys.stderr)
        sys.exit(1)
    startup_emit.extend((str(_w.message), "warn") for _w in _caught)
    # 装配成功 = 资源所有权移交 env（启动清理钩子只服务中断路径）
    _STARTUP_CLEANUPS.clear()
    result = _a["result"]
    loop = _a["loop"]
    context = _a["context"]
    session = _a["session"]
    cost_tracker = _a["cost_tracker"]
    components = _a["components"]
    current_session_id = _a["current_session_id"]
    background_runner = _a["background_runner"]
    subagent_mgr = _a["subagent_mgr"]
    subagent_configs = _a["subagent_configs"]
    subagent_policy = _a["subagent_policy"]
    master_tools = _a["master_tools"]
    start_preset = _a["start_preset"]
    agent_prompt_text = _a["agent_prompt_text"]
    active_spec = _a["active_spec"]
    start_model = _a["start_model"]
    providers = _a["providers"]
    cost_presets = _a["cost_presets"]
    work_dir = _a["work_dir"]
    toml_config = _a["toml_config"]
    session_mgr = _a["session_mgr"]
    agent_presets = _a["agent_presets"]
    default_preset = _a["default_preset"]
    tools_cfg = _a["tools_cfg"]
    prompts_cfg = _a["prompts_cfg"]
    media_exts = _a["media_exts"]
    mcp_ref = _a["mcp_ref"]
    ctx_ref = _a["ctx_ref"]
    loop_ref = _a["loop_ref"]
    _h1_face = _a["_h1_face"]


    # 展示层回填（2026-09-13 配置加载语义重设计）：args 的会话/展示字段以
    # 装配结果（有效值）为准——展示与命令显示读取；语义决策已在装配单点完成。
    session_cfg = result.session_config
    args.verbose = session_cfg.display_verbose
    args.history_max = session_cfg.display_history_max
    args.max_turns = session_cfg.max_turns
    args.compact_soft = session_cfg.compact_soft
    args.compact_hard = session_cfg.compact_hard
    args.compact_force = session_cfg.compact_force
    args.compact_tail = session_cfg.compact_tail
    args.compact_tail_turns = session_cfg.compact_tail_turns
    # 优先级 1：RuntimeConfig（/xxx 命令覆盖——以装配期有效值为基座）
    runtime = RuntimeConfig(
        verbose=args.verbose,
        max_turns=args.max_turns,
        compact_soft=args.compact_soft,
        compact_hard=args.compact_hard,
        compact_force=args.compact_force,
    )

    # 启动台（**单源渲染**——item 2 2026-10-20）：
    # 数据（StartupReport）→ render（纯函数）→ print_startup（唯一打印点）。
    from deeparche import __version__ as _version
    from deeparche.product.cli.history import OutputHistory
    from deeparche.product.cli.approval_ui import _wire_subagent_approval_tick
    from deeparche.product.orch import approval_presenters as _presenters

    _cmd_names = _all_command_names(master_tools)
    # 2026-11-13（OUT-000236）：快照降级警告（skip）——启动台输出一次。
    _snap_reason = str(getattr(
        components, "snapshot_unavailable_reason", "") or "")
    if _snap_reason:
        startup_emit.append(snapshot_unavailable_notice(_snap_reason))
    # 密度：verbose（显式）> quiet（--exec/--task 批处理，不污染脚本输出）> normal
    _density = ("verbose" if args.verbose
                else ("quiet" if plan.has_steps else "normal"))
    # wordmark：只给**交互式**启动（非 TTY/quiet 不生成、不 import pyfiglet）
    _wordmark = (make_wordmark()
                 if (_density != "quiet"
                     and bool(getattr(sys.stdout, "isatty", lambda: False)()))
                 else ())
    _report = build_startup_report(
        version=_version,
        session_id=startup_session or current_session_id,
        exec_steps=plan.exec_texts,
        active_spec=active_spec,
        start_model=start_model,
        pricing_source=str(_a.get("pricing_source") or ""),
        thinking=bool(args.thinking),
        thinking_effort=str(args.thinking_effort or ""),
        verbose=bool(args.verbose),
        agent_name=start_preset.name,
        agent_desc=start_preset.description,
        subagent_configs=subagent_configs,
        subagent_policy=subagent_policy,
        approval_desc=_presenters.resolve(work_dir).describe(),
        sandbox_mode=str((ctx_ref or {}).get("sandbox_mode") or "auto"),
        notices=tuple(startup_emit),
        work_dir=work_dir,
        trust_paths=tuple(getattr(gate, "paths", ()) or ()),
        tools=tuple(result.tools.names),
        skills_count=len(components.discovered_skills),
        commands=tuple(_cmd_names),
        compaction={
            "soft": args.compact_soft, "hard": args.compact_hard,
            "force": args.compact_force, "tail": args.compact_tail,
            "turns": args.compact_tail_turns,
        },
        mcp_results=tuple(components.mcp_results),
        user_tools=tuple(components.user_tools),
        wordmark=_wordmark,
        toml_config=_a.get("toml_config"),
    )
    print_startup(_report, density=_density)
    history = OutputHistory(max_entries=args.history_max)
    # T3-P2 追补：子代理审批落点与会话 work_dir 同源（缺省才回退 cwd）
    _wire_subagent_approval_tick(result, subagent_mgr, work_dir=work_dir)

    # 执行中优雅取消标志（SIGINT/console Ctrl 处理器共享——安装移至 REPL
    # 启动前：2026-09-14 改为调用期取值，见下方 _install_interrupt_handlers）
    executing = {"flag": False, "force_exit": False}

    # ===== api 层命令上下文（业务命令动作集中——CLI/TUI 共用）=====
    messages_log: list = []
    cost_display = True

    from functools import partial

    from deeparche.product.api.commands import CommandContext, command_context_from

    command_ctx = _build_command_ctx(
        _a, args=args, runtime=runtime, history=history,
        cost_display=cost_display, messages_log=messages_log)

    # 会话级工具状态的**运行期活真源**（装配层经 `ctx_ref` 延迟取——见
    # `product/orch/app.py::_live_session_id`）：command_ctx 是"命令唯一真源"，
    # `/new` `/fork` `/sessions resume` 都改它的 `current_session_id`，REPL 每轮由它同步。
    # （脚本/REPL 的活引用 `env` 在下方创建后补填——两者都填：交互走前者，
    #  `--exec` 脚本可能只含命令步 ⇒ 必须走后者。）
    ctx_ref["command_ctx"] = command_ctx

    # CLI 媒体附件参数启动时解析一次（--image/--audio/--video 会话内不变；
    # 剪贴板图片每轮单独检测）（A3：capabilities 透传——纯文本模型不编码）
    cached_media_parts = _build_media_parts(args, capabilities=loop.capabilities)

    # ===== REPL 共享环境收敛（任务B：原 main 局部变量跨段共享 → 单载体）=====
    env = _CliEnv(
        providers=providers, active_spec=active_spec,
        session_mgr=session_mgr, runtime=runtime, args=args,
        toml_config=toml_config, tools_cfg=tools_cfg,
        prompts_cfg=prompts_cfg, media_exts=media_exts,
        cost_presets=cost_presets, agent_presets=agent_presets,
        default_preset=default_preset, master_tools=master_tools,
        components=components, background_runner=background_runner,
        subagent_mgr=subagent_mgr, session=session, executing=executing,
        cached_media_parts=cached_media_parts,
        mcp_ref=mcp_ref, ctx_ref=ctx_ref, loop_ref=loop_ref,
        work_dir=work_dir, history=history,
    )
    env.loop = loop
    env.context = context
    env.current_session_id = current_session_id
    env.messages_log = messages_log
    env.cost_tracker = cost_tracker
    env.tools = result.tools
    env.start_preset = start_preset
    env.agent_prompt_text = agent_prompt_text
    env.cost_display = cost_display
    env.command_ctx = command_ctx
    _h1_face["command_ctx"] = command_ctx
    _h1_face["env"] = env
    # --session：启动期恢复（唯一 /sessions resume 原语；先于 task/exec/REPL）。
    if startup_session:
        _restore_rc = _restore_startup_session(
            env, str(startup_session), startup_view)
        if _restore_rc:
            _close_session_mgr(env)
            sys.exit(_restore_rc)
        # 后续 /cd 重装配必须恢复普通新 journal 行为。
        args.session = None
        env.cached_media_parts = _build_media_parts(
            args, capabilities=getattr(env.loop, "capabilities", None) or {})
    # P6.2c：装配完成 = ready。纯 task/脚本含 task 时，随后由 run_turn
    # 的单回合 heartbeat 接管；resume-only 脚本没有 run_turn，继续用
    # 进程级 heartbeat 直到 atexit。
    _has_task_step = plan.has_task
    if _sup_hb is not None:
        _sup_hb_state["loop"] = env.loop
        _sup_hb_state["context"] = env.context
        # 初始 task：装配产生 session id；resume child：必须保留父进程
        # 在 DACH_SUPERVISOR_SESSION_ID 给的既有 session，不能被新建装配覆盖。
        _sup_sid = os.environ.get("DACH_SUPERVISOR_SESSION_ID", "")
        _sup_hb.set_session_id(_sup_sid or env.current_session_id)
        _sup_hb.mark_ready()
        if _has_task_step:
            _sup_hb.stop()

    # ---- 运行期能力钩子：**单点注入**（2026-10-15 P0-1） ---------------------
    # 命令读的是 `command_ctx`（CommandContext）——钩子必须注入**它**（不是
    # `context`）。此前 CLI 把 `rebind_sandbox` 赋给 `context` ⇒ 注错对象（死代码），
    # 且 `reload_workspace` 根本没实现/没接 ⇒ `/cd`、`/workspace use`、
    # `/sandbox <模式>` 在 CLI **全部可见拒绝**（用户实测报障）。
    def _reload_workspace(target: str) -> dict:
        """工作区重载（**重装配 + 新会话**）——CLI 侧实现。

        序列（归一化 / 信任门禁 / 幂等 / 结果契约）**单源**在
        `product/orch/reload.py`；本闭包只提供"重建实现"（重装配 + 活引用替换）。
        """
        from deeparche.product.api import reload_workspace as _seq

        def _rebuild(resolved: str) -> dict:
            _old_components = env.components      # 旧装配产物（审计 F2：停旧热重载）
            _old_store = env.session_mgr           # RES-089：旧工作区租约收口
            _a2 = _do_assemble(                        # 重装配（**单源**）
                resolved, args=args, startup=False)     # /cd 新会话 = pending
            # 重装配的可见反馈（item 2：启动台统一渲染后，装配期不再直接打印）
            _cli_emit(f"  定价: {_a2['start_model']} → {_a2['pricing_source']}",
                      "dim")
            _cli_emit(f"  sandbox: {_a2['ctx_ref'].get('sandbox_mode', '')}",
                      "dim")
            # 配置来源展示（切工作区后——**新来源层可见**；与启动期同格式）
            from deeparche.product.orch.config import describe_config_sources
            for _i, _line in enumerate(describe_config_sources(resolved)):
                print(_line if _i == 0 else f"{DIM}{_line}{RESET}")
            # ① **真源**：用**同一段代码**（`_build_command_ctx`）产出新 ctx，
            #    再**原地更新**（对象身份不变——`env.command_ctx` / `ctx_ref` 指向它）。
            #    ⚠ 必须落到真源：REPL 每轮 `_sync_repl_refs(command_ctx)` 取的就是它
            #    （loop/context/session_id/messages_log/cost_tracker）——只改 `env`
            #    （副本）会被下一轮覆盖回去（实测：`/cd` 显示已切换，模型 cwd 不变）。
            _new_log: list = []          # 新会话 ⇒ 新消息日志（原会话已落盘）
            _new_ctx = _build_command_ctx(
                _a2, args=args, runtime=runtime, history=history,
                cost_display=cost_display, messages_log=_new_log)
            command_ctx.__dict__.update(_new_ctx.__dict__)
            # ② 副本：`env` 从**真源**派生（不再各写一份清单——消除第二处维护点）
            (env.loop, env.context, env.current_session_id, env.messages_log,
             env.cost_tracker, env.tools) = _sync_repl_refs(command_ctx)
            for _k in ("tools", "session", "components", "master_tools",
                       "session_mgr", "background_runner", "subagent_mgr",
                       "agent_presets", "default_preset", "start_preset",
                       "agent_prompt_text", "active_spec",
                       "providers", "work_dir"):
                setattr(env, _k, getattr(command_ctx, _k))
            env.toml_config = _a2["toml_config"]
            env.tools_cfg = _a2["tools_cfg"]
            env.prompts_cfg = _a2["prompts_cfg"]
            env.media_exts = _a2["media_exts"]
            env.cost_presets = _a2["cost_presets"]
            # RES-089：旧工作区会话已不是当前 writable owner ⇒ 释放其租约
            # （新工作区 store 由重装配创建并持有新会话租约）。
            if (_old_store is not None
                    and _old_store is not command_ctx.session_mgr):
                try:
                    _old_store.close()
                except BaseException:        # 退出/切换路径不冒泡
                    pass
            # ③ 容器**保持对象身份**（外部闭包/槽指向旧对象）⇒ 清空后合并内容
            _a2["_h1_face"].update({"env": env, "command_ctx": command_ctx})
            for _cur, _name in ((mcp_ref, "mcp_ref"), (ctx_ref, "ctx_ref"),
                                (loop_ref, "loop_ref"), (_h1_face, "_h1_face")):
                _cur.clear()
                _cur.update(_a2[_name])
            # ④–⑧ 重装配后**单点重绑**（审计 F1 活槽写回 / F2 停旧热重载 /
            #      F3 全局 manager 跟随 / F4 媒体缓存按新能力重建 / F6 审批 tick
            #      重接线 / 能力钩子重注入）
            #      ——行为由 `tests/test_reload_chain_complete.py` 直接测该函数，
            #      不再依赖源码结构锁。
            _rebind_after_reload(
                env=env, command_ctx=command_ctx,
                old_components=_old_components, live_ctx_ref=ctx_ref,
                reload_hook=_reload_workspace)
            return {"session_id": _a2["current_session_id"],
                    "rebuilt": ["work_dir", "toml_config", "skill_manager",
                                "presets", "sandbox", "tools", "render_ctx",
                                "session_mgr", "assembly"],
                    "not_rebuilt": []}

        return _seq(target=target, rebuild=_rebuild, current=env.work_dir)

    ctx_ref["reload_workspace"] = _reload_workspace
    command_ctx.reload_workspace = _reload_workspace
    command_ctx.rebind_sandbox = ctx_ref.get("rebuild_sandbox")
    command_ctx.sandbox_mode = str(ctx_ref.get("sandbox_mode") or "") or "auto"
    # OUT-000240 C2：status 的 effective/source 真源（启动装配槽）
    command_ctx.sandbox_runner = ctx_ref.get("sandbox_runner")
    command_ctx.sandbox_effective = (
        type(command_ctx.sandbox_runner).__name__
        if command_ctx.sandbox_runner is not None else "")
    command_ctx.sandbox_source = str(ctx_ref.get("sandbox_source") or "")

    # 执行中优雅取消安装（2026-09-14：getter 调用期取值——/sessions resume、/new
    # 替换会话 loop 后，Ctrl+C 取消作用于**当前** loop；此前闭包捕获装配期
    # loop，切换后第一按失效、第二按强退）
    # 批5（2026-09-22）：输入队列装配（唯一业务入口——四类 handler）
    from deeparche.product.cli.queue_wiring import install_cli_input_queue
    install_cli_input_queue(env)
    _install_interrupt_handlers(executing, lambda: env.loop,
                                lambda: env.subagent_mgr,
                                cancel_router=env.cancel_router)

    # 模块级注册（中断/异常兜底清理路径可访问——2026-09-14：赋值移到
    # REPL 启动**前**；此前在 _repl_loop 返回后赋值——交互期崩溃时仍为
    # None，__main__ 兜底清理空转）
    global _ACTIVE_SUBAGENT_MGR
    _ACTIVE_SUBAGENT_MGR = env.subagent_mgr

    global _STARTUP_PHASE
    _STARTUP_PHASE = False

    # 统一计划执行：有 steps ⇒ 全部执行后退出；无 steps ⇒ REPL。
    _plan_rc = _run_plan(env, plan, display_mode=display_state.DISPLAY_MODE)
    if _plan_rc is not None:
        return _plan_rc

    # REPL 主循环（EOF/Ctrl+C、/quit、force_exit 之外持续运行）
    _repl_loop(env)

    # 热重载线程收尾（2026-09-14：daemon 线程显式 stop——退出干净）
    _hot = getattr(components, "hot_reload_manager", None)
    if _hot is not None:
        try:
            _hot.stop()
        except Exception:
            pass

    # 退出清理（2026-08-04——统一函数：审批拒绝 + 子代理级联取消 + 后台任务
    # 软取消 + 反馈；KeyboardInterrupt 路径经模块级注册同样清理）
    _cleanup_subagents(env.subagent_mgr)
    # RES-089：退出释放当前工作区的 writable 会话租约。
    _close_session_mgr(env)


def main() -> int:
    """CLI 入口：只捕获**启动阶段**的 KeyboardInterrupt（运行期交给既有逻辑）。

    启动期（配置/ MCP / 装配 / 接线）按 Ctrl+C：清理已创建资源 + 单行提示 +
    exit 130，不打印 Python 堆栈；进入 REPL/脚本模式后置 `_STARTUP_PHASE=False`，
    运行期 Ctrl+C 仍由 `_repl_loop`/`_install_interrupt_handlers` 处理。
    """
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
        # 生成/快照期间用户 Ctrl+C 终止（如 git 快照等待中）——优雅退出不崩溃
        # （快照层已单独捕获：checkpoint._git 返回 130 由上层判定失败）
        # 2026-08-04：统一清理（子代理不空悬——模块级注册访问）
        _cleanup_subagents(_ACTIVE_SUBAGENT_MGR)
        print(f"\n{DIM}再见{RESET}")
    except Exception:
        # 2026-08-18（空悬缺口修复）：普通异常崩溃路径补子代理清理——
        # 此前只捕 KeyboardInterrupt——其他异常直接冒泡（子代理线程
        # 继续跑——空悬）。清理后重抛（保持崩溃 traceback 可见）。
        _cleanup_subagents(_ACTIVE_SUBAGENT_MGR)
        raise
