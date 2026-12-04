"""
CLI 交互循环（B3 2026-09-12——自 cli/main.py 拆出）。

职责：REPL 运行环境（_CliEnv）、输入栈装配（prompt_toolkit 会话/补全/
键位）、主循环（命令分发 + 回合驱动 + 中断处理 + 后台事件抽干 + 退出保存）。
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.history import FileHistory
    HAS_PROMPT_TOOLKIT = True
except ImportError:
    HAS_PROMPT_TOOLKIT = False

from deeparche.orch.session import FileSessionStore
from deeparche.product.cli import display_state
from deeparche.product.cli.colors import DIM, RESET, YELLOW
from deeparche.product.cli.commands import handle_transcript
from deeparche.product.cli.picker import SelectOption, interactive_select
from deeparche.product.cli.renderer import DisplayRenderer, _print_separator
from deeparche.product.channels import BUILTIN_CLI_SOURCE
from deeparche.product.orch.agents import agent_options
from deeparche.product.orch.config import RuntimeConfig, config_write_target
from deeparche.orch.model_config import load_toml
from deeparche.product.orch.revert import (
    finalize as revert_finalize,
    snapshot_recorder as revert_snapshot_recorder,
)
from deeparche.product.cli.input_stack import (
    DeepArcheCompleter,
    _build_prompt_keybindings,
)
# 控制台卫生单源（2026-09-25 迁入 product/orch/console——CLI/web 同实现）
from deeparche.product.orch.console import (
    reset_console_mode as _reset_console_mode,
    set_console_processed as _set_console_processed,
)
from deeparche.product.cli.consume import (
    _cli_emit,
    _consume_stream,
    _print_post_command_cost,
    _strip_env_details,
    _sync_repl_refs,
    print_cost_line,
)
from deeparche.product.cli.media import (
    _detect_clipboard_image,
    _maybe_hint_media_path,
    _resolve_paste_markers,
)
from deeparche.product.cli.banner import _render_history
from deeparche.product.cli.tasks import (
    _cleanup_subagents,
    _save_session_on_exit,
    sync_cli_runtime,
)
from deeparche.product.api.commands import dispatch_command


class _FeishuTargetNameProjection:
    """CLI 只读 target 名称投影（#6——不装配、不解析 ${VAR}、不碰 ID）。

    读取**当前写入来源层**的 TOML（`config_write_target`），按
    `(mtime_ns, size)` 缓存；文件缺失/解析失败回退装配期快照。
    只返回 `enabled != false` 的 target 名称。
    """

    def __init__(self, work_dir: str | Path,
                 fallback: Callable[[], list[str]]) -> None:
        self._work_dir = work_dir
        self._fallback = fallback
        self._stamp: tuple[int, int] | None = None
        self._names: list[str] = []

    def __call__(self) -> list[str]:
        try:
            path = Path(config_write_target(str(self._work_dir)))
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if stamp == self._stamp:
                return list(self._names)
            data = load_toml(path, raise_on_error=True)
            tools = (data.get("tools") or {}) if isinstance(data, dict) else {}
            feishu = (tools.get("feishu_notify") or {})
            targets = (feishu.get("targets") or {})
            if not isinstance(targets, dict):
                raise ValueError("tools.feishu_notify.targets 必须是表")
            names = [str(name) for name, table in targets.items()
                     if isinstance(table, dict)
                     and table.get("enabled", True) is not False]
        except Exception:  # noqa: BLE001 —— 读取失败不阻断输入，回退旧快照
            return list(self._fallback())
        self._stamp = stamp
        self._names = names
        return list(names)


def feishu_target_name_projection(
        work_dir: str | Path,
        fallback: Callable[[], list[str]]) -> Callable[[], list[str]]:
    """构造只读 target 名称投影（公共契约；实现类保持私有）。"""
    return _FeishuTargetNameProjection(work_dir, fallback)


def _config_completion_data(work_dir: str | Path,
                            kind: str = "deeparche") -> dict[str, list]:
    """`/config` 补全的只读数据投影（CLI 展示面；不写配置）。"""
    try:
        base = Path(config_write_target(str(work_dir)))
        path = (base.parent / "permissions.toml"
                if kind == "permissions" else base)
        data = load_toml(path, raise_on_error=True)
        if not isinstance(data, dict):
            data = {}
        keys: list[str] = []

        def walk(value, prefix: str) -> None:
            if not isinstance(value, dict):
                return
            for key, child in value.items():
                item = f"{prefix}.{key}" if prefix else str(key)
                keys.append(item)
                if isinstance(child, dict):
                    walk(child, item)

        walk(data, "")
        base = path.parent / "config_backup" / kind
        backups = sorted(
            (p.name for p in base.glob("*.bak.*") if p.is_file()),
            reverse=True) if base.is_dir() else []
        return {
            "config_keys": sorted(set(keys)),
            "config_sections": sorted(str(k) for k in data),
            "config_backups": backups,
        }
    except Exception:                                      # noqa: BLE001
        return {"config_keys": [], "config_sections": [], "config_backups": []}


@dataclass
class _CliEnv:
    """REPL 运行期共享环境（main 拆分后的跨段状态单载体）。

    常量字段（装配期一次确定）：providers / active_spec / session_mgr /
    runtime / components / background_runner / subagent_mgr / master_tools /
    session / args / toml_config / tools_cfg / prompts_cfg / media_exts /
    cost_presets / agent_presets / default_preset / prompt_session /
    completer / executing / cached_media_parts / history / mcp_ref /
    _ctx_ref / _loop_ref / work_dir

    可变字段（命令分发每轮从 command_ctx 重绑——原 main 局部变量）：
    loop / context / current_session_id / messages_log / cost_tracker /
    tools / start_preset / agent_prompt_text / cost_display /
    command_ctx
    """
    providers: Any
    active_spec: Any
    session_mgr: FileSessionStore
    runtime: RuntimeConfig
    args: Any
    toml_config: dict
    tools_cfg: dict
    prompts_cfg: dict
    media_exts: frozenset
    cost_presets: dict
    agent_presets: dict
    default_preset: Any
    master_tools: Any
    components: Any
    background_runner: Any
    subagent_mgr: Any
    session: Any
    executing: dict
    cached_media_parts: list
    mcp_ref: dict
    ctx_ref: dict          # 原 _ctx_ref（persistent 工具延迟绑定容器）
    loop_ref: dict         # 原 _loop_ref（completer 延迟取 registry/loop）
    work_dir: str
    # ---- 可变状态（命令同步重绑）----
    loop: Any = None
    context: Any = None
    current_session_id: str = ""
    messages_log: list = field(default_factory=list)
    cost_tracker: Any = None
    tools: Any = None
    start_preset: Any = None
    agent_prompt_text: str = ""
    cost_display: bool = True
    command_ctx: Any = None
    prompt_session: Any = None
    completer: Any = None
    history: Any = None
    # ---- 输入队列（批5 2026-09-22——main 装配经 queue_wiring 安装）----
    input_queue: Any = None
    input_queue_events: Any = None
    confirm_router: Any = None
    cancel_router: Any = None

def _shutdown_session(env: "_CliEnv") -> None:
    """退出收尾（保存会话 → 停 MCP → 打印再见）——**对 Ctrl+C 免疫**（单源）。

    为什么需要（2026-10-13 用户实测缺陷）：退出收尾发生在用户按下 Ctrl+C
    **之后**——此时**再按一次** Ctrl+C 会在收尾内部的等待里抛出
    `KeyboardInterrupt`（`mcp` 会话 `close()` 的 `future.result()` 停在
    `threading.Condition.wait()`），冒泡出来就是退出时一整段 traceback。
    语义：收尾是**尽力而为**——落盘与停子进程都要做，中断只影响"是否继续等"
    （`mcp` 侧等待自带超时上限，最坏数秒返回，不会永久挂）。

    四个退出路径（EOF / Ctrl+C 双击 / `/quit` / 执行中第二按）统一走本函数
    ⇒ **单源**（此前四处各自复制三行，漏一处就少一层保护）。
    """
    try:
        _save_session_on_exit(env.session_mgr, env.current_session_id,
                              env.messages_log, env.session, env.cost_tracker)
    except BaseException:                                        # noqa: BLE001
        pass
    try:
        env.components.mcp_manager.stop_all()
    except BaseException:                                        # noqa: BLE001
        pass
    # 2026-10-21（Phase 2）：常驻进程随 CLI 会话退出收口
    try:
        from deeparche.core.process import stop_all_processes
        stop_all_processes(env.work_dir)
    except BaseException:                                        # noqa: BLE001
        pass
    print(f"{DIM}再见{RESET}")


def _discover_presets_now(env: "_CliEnv") -> dict:
    """**实时**发现智能体预设（补全候选 / 菜单用——2026-10-13 用户报障修复）。

    为什么不用装配期快照 `env.agent_presets`：用户**手动**新建/改名/删除
    `.deeparche/agents/<name>/agent.toml`（或改 `description`）后，快照仍是旧列表
    ⇒ `/agent ` 的二级候选与无参菜单都看不到新预设（唯一会重扫的路径是
    `/agent` 命令边界）。本函数每次调用都重扫（与 `/agent` 同源
    `discover_presets`）⇒ 目录变更**立即可见**。

    失败（目录不可读等）⇒ 回退快照（不阻断输入——与补全器 `_safe` 同款容错）。
    """
    try:
        catalog = getattr(env, "agent_presets", None)
        refresh = getattr(catalog, "refresh", None)
        if not callable(refresh):
            return dict(catalog or {})
        refresh()
        return dict(catalog)
    except Exception:                                            # noqa: BLE001
        return dict(env.agent_presets or {})


def _cost_total(env: _CliEnv) -> float | None:
    try:
        return float(getattr(env.cost_tracker, "total_cost", None))   # noqa: B009
    except (TypeError, ValueError):
        return None


def _continuation():
    """延迟导入（避免 CLI 装配期循环）；全文件唯一 import 点。"""
    from deeparche.product.orch import continuation as _cont
    return _cont


def _notify_user_activity(env: _CliEnv, reason: str) -> None:
    """通用入口：告知续跑来源“用户有新输入/命令/待办”（不解释具体来源）。"""
    _cont = _continuation()
    for line in _cont.notify_user_activity(
            work_dir=env.work_dir, context=env.context,
            session_id=env.current_session_id, cost_total=_cost_total(env),
            reason=reason):
        print(f"{DIM}{line}{RESET}")


def _pending_user_activity(env: _CliEnv) -> str:
    """待处理输入/审批存在时返回可见原因；空串 = 无。"""
    queue = getattr(env, "input_queue", None)
    try:
        pending = queue.list_pending() if queue is not None else []
    except Exception:                                            # noqa: BLE001
        pending = []
    if pending:
        return "检测到待处理用户输入"
    service = getattr(getattr(env, "context", None), "_approval_pending", None)
    try:
        pending_approval = (service.list_pending()
                            if service is not None else [])
    except Exception:                                            # noqa: BLE001
        pending_approval = []
    if pending_approval:
        return "检测到待处理审批"
    return ""


def _maybe_continue(env: _CliEnv) -> str | None:
    """**回合间续跑**（2026-10-11 用户裁定）：询问通用入口；就绪则注入并返回下一回合输入。

    职责边界（架构约束）：本函数**不认识任何具体来源**（goal 等）——只按
    `product/orch/continuation.Continuation` 契约行事。
    **实现单源**（2026-10-13）：驱动件搬到
    `continuation.next_turn_input`（问入口 → 节奏等待 → 通用注入 → 返回输入文本）
    ⇒ 服务面同源复用（此前只此一处实现 ⇒ 服务面永不续跑）。本函数只剩**展示**。

    B7：待处理输入/审批存在 ⇒ 通知来源并**不续跑**（用户优先；不自动 resume）。

    Returns:
        下一回合的输入文本；`None` = 本次不续跑（正常等待用户输入）。
    """
    _cont = _continuation()

    pending = _pending_user_activity(env)
    if pending:
        _notify_user_activity(env, pending)
        return None
    return _cont.next_turn_input(
        work_dir=env.work_dir, context=env.context,
        session_id=env.current_session_id, cost_total=_cost_total(env),
        interval_wait=True,
        # D2（2026-10-16）：注入文案表从装配产物取（真源唯一——面侧不读 toml）
        inject_messages=getattr(env.components, "inject_messages", None),
        on_notice=lambda line: print(f"{DIM}{line}{RESET}"))


def _repl_loop(env: _CliEnv) -> None:
    """REPL 主循环（原 main 2376-2630 while True 段——语义逐项保留）。

    输入获取 → 后台事件 → 媒体/粘贴 → 命令分发（业务+本地）→ run_turn
    → force_exit/取消/成本摘要。可变引用统一经 env 属性读写。
    """
    paste_attachments, known_paste_paths = _setup_prompt_stack_attachments(env)
    env._paste_parts = []  # 最近一轮解析出的粘贴媒体 Part（run_turn 消费）
    prompt_session = env.prompt_session
    completer = env.completer
    _last_interrupt = 0.0  # Ctrl+C 双击退出窗口（2026-09-15）

    while True:
        # 回合间续跑（2026-10-11 用户裁定）：上回合结束后若某**来源**请求继续 ⇒
        # 不等输入、直接起下一回合。本处只经**通用入口**（`continuation`），
        # **不认识 goal** 等具体来源（避免为某功能单开实现——来源自己判断与渲染）。
        _next_input = _maybe_continue(env)
        if _next_input is not None:
            _run_user_turn(env, _next_input)
            continue
        try:
            if prompt_session:
                user_input = prompt_session.prompt(
                    HTML("<dim>&gt; </dim>"),
                    completer=completer,
                    complete_while_typing=True,
                ).strip()
            else:
                user_input = input(f"{DIM}> {RESET}").strip()
            # 去除 IDE 注入的 <environment_details>
            user_input = _strip_env_details(user_input)
        except EOFError:
            # M10：EOF/Ctrl+C 退出统一清理 MCP 子进程（此前仅 /quit 调 stop_all——
            # 退出残留 npx/node 进程）。收尾单源 + 中断免疫见 `_shutdown_session`。
            _shutdown_session(env)
            break
        except KeyboardInterrupt:
            # Ctrl+C 双击语义（2026-09-15）：首次只提示（不退出——覆盖
            # "命令输出期排队按键"与 prompt 绑定未生效的兜底路径）；
            # 2 秒内二次 → 保存退出。（EOF/Ctrl+D 保持直接退出）
            _now = time.monotonic()
            if _now - _last_interrupt <= 2.0:
                _shutdown_session(env)
                break
            _last_interrupt = _now
            print(f"{DIM}  （再按一次 Ctrl+C 退出；或输入 /quit）{RESET}")
            continue

        if not user_input:
            continue

        # B7：用户新输入/命令优先——auto_continue 模式下来源自行暂停，
        # 不自动恢复（后续仍须显式 `/goal resume`）。
        _notify_user_activity(env, "检测到用户新输入/命令")

        # 输入前后台事件处理（detach 语义配套）＋ 待决审批 tick
        if env.background_runner is not None:
            # 通知按**用户消息**样式渲染（2026-10-13——渲染单源，见
            # `banner.render_user_message`；`record_history=False` ⇒ 不重复进
            # OutputHistory）
            _drain_background_events(
                env.background_runner, env.subagent_mgr, env.context,
                env.messages_log, components=env.components,
                work_dir=env.work_dir,
                renderer=DisplayRenderer(
                    verbose=bool(getattr(env.args, "verbose", False)),
                    history=getattr(env, "history", None),
                    record_history=False,
                    display_mode=display_state.DISPLAY_MODE))

        # 媒体路径粘贴检测（轻量提示，不自动注入）
        _maybe_hint_media_path(user_input)

        # 剪贴板图片兜底检测（2026-08-17 回退到 69e1f58 验证正常状态——
        # 排查回归：此前改为自动注入+调换顺序；回退恢复"只提示不注入"
        # 原顺序（兜底在标记解析之前）。验证正常后按需单独评估）
        if not user_input.startswith("/"):
            clip_path = _detect_clipboard_image()
            if clip_path and clip_path not in known_paste_paths:
                known_paste_paths.add(clip_path)
                print(f"{YELLOW}  检测到剪贴板图片（粘贴事件未生效）: {clip_path}{RESET}")
                print(f"{DIM}  可用 --image {clip_path} 传入，或直接输入路径让模型读取{RESET}")

        # 粘贴附件标记解析：[Image N] → 媒体 Part（标记从输入移除；未使用附件清理）
        user_input, paste_parts = _resolve_paste_markers(user_input, paste_attachments)
        env._paste_parts = paste_parts  # 本轮粘贴媒体——run_turn media_parts 消费

        # ===== 业务分发（批5 2026-09-22——唯一业务入口：输入队列）=====
        # 本地 UI 命令（纯展示操作）保留在 REPL；业务命令/用户文本 →队列
        # （handlers 全部指向既有路径——零第二套业务）
        _is_cmd = user_input.startswith("/")
        _spec = (env.master_tools.find_command(user_input)
                 if _is_cmd else None)
        if _is_cmd and _spec is None:
            # ---- 本地命令（**纯 CLI 呈现 / 退出**——展示层保留，不进审计）----
            # 判据（2026-10-17）：**是否改变运行期可观测状态**。改状态的
            # （/verbose / /cost-display）已收进命令注册表 ⇒ 走命令单源
            # + 自动审计；此处只留纯呈现/退出类——/clear 清屏、/quit
            # 退出、/t 看转录：不改变会话语义 ⇒ **不记录**（无信息量）。
            # 2026-08-15：队列消息（request_run 落入）非 "/" 开头——整体
            # 守卫跳过本地命令/未知命令分支，直接落入下方"运行 Agent"
            if user_input.startswith("/"):
                if user_input == "/clear":
                    os.system("cls" if os.name == "nt" else "clear")
                    continue

                if user_input in ("/quit", "/exit", "/q"):
                    _shutdown_session(env)
                    break

                _local_name = _local_command_head(user_input)
                if _local_name == "/display":
                    # A2（2026-11-30）：判定/文案单源在 display_state.apply_command
                    # ——无参显示当前、合法档位切换、未知参数可见报错（不静默）。
                    ok, text = display_state.apply_command(
                        user_input[len(_local_name):])
                    color = DIM if ok else YELLOW
                    for line in text.splitlines():
                        print(f"{color}{line}{RESET}")
                    continue

                if _local_name == "/t":
                    args_str = user_input[2:].strip()
                    handle_transcript(args_str, env.history)
                    continue

                # /N 快捷方式（/5 = /t 5）
                if user_input.startswith("/") and user_input[1:].strip().isdigit():
                    entry_id = user_input[1:].strip()
                    handle_transcript(entry_id, env.history)
                    continue

                # 未知命令
                print(f"{YELLOW}  未知命令: {user_input}。输入 /help 查看帮助。{RESET}")
                continue

        _kind = "command" if _is_cmd else "user_text"
        _r = env.input_queue.enqueue(_kind, {"text": user_input},
                                     source=BUILTIN_CLI_SOURCE)
        if not _r.accepted:
            print(f"{YELLOW}  （输入未被受理：{_r.error}）{RESET}")
            continue
        _results = env.input_queue.process_all()
        if _results and _results[-1] == "exit":
            break
        continue

def _local_command_head(user_input: str) -> str:
    """本地命令判定只看**精确首词**（禁 startswith——/displayx 不是 /display）。"""
    return str(user_input or "").split(None, 1)[0]


def _sync_cli_after_command(env: "_CliEnv", ctx: Any) -> None:
    """命令执行后 CLI 特有同步（唯一真源：ctx）。"""
    # loop/context/journal/tools/消息/成本 → env + ctx_ref/loop_ref；
    # 命令（尤其 /sessions resume /new /revert /agent）重建的对象必须立刻跟随，
    # 否则紧随其后的 --task/--exec 会使用旧 context 的已关闭 journal。
    sync_cli_runtime(env)
    st = env
    st.start_preset = ctx.start_preset
    st.agent_prompt_text = ctx.agent_prompt_text
    st.cost_display = ctx.cost_display
    st.active_spec = ctx.active_spec
    # 模型/参数回写 args（2026-08-05 显式契约——/provider /model
    # /thinking /sessions resume 修改 ctx 字段——completer/后续命令经 args 读取；
    # 2026-08-16 补 context_window/max_output_tokens——/sessions resume
    # 恢复模型配置后 args 同步一致）
    args = env.args
    args.model = ctx.model
    args.provider = ctx.provider
    args.thinking = ctx.thinking
    args.thinking_effort = ctx.thinking_effort
    args.context_window = ctx.context_window
    args.max_output_tokens = ctx.max_output_tokens
    args.verbose = ctx.verbose


def _dispatch_business_command(env: _CliEnv, user_input: str) -> str | None:
    """业务命令分发（批5 2026-09-22 自 _repl_loop 提取——行为逐字保持）。

    调用方保证：user_input 以 "/" 开头且**命中注册表**（本地 UI 命令
    不进入本函数）。命中命令 → 既有 handler + ctx 同步；返回 request_run
    文本（命令语义 = 输入一轮——调用方入队 user_text）；否则 None。
    异常/打断 → 会话保持 + 反馈，返回 None（原语义）。
    """
    spec = env.master_tools.find_command(user_input)
    assert spec is not None, "调用方应保证命中注册表"
    try:
        dispatch_command(env.command_ctx, spec, user_input)
    except KeyboardInterrupt:
        # 命令被 Ctrl+C 打断（如 /sessions resume 重放中途）——保存后
        # 回输入态（不退出；2026-09-15 用户定稿语义）
        _save_session_on_exit(env.session_mgr,
                              env.current_session_id,
                              env.messages_log, env.session,
                              env.cost_tracker)
        print(f"{YELLOW}  （命令已打断——会话已保存；"
              f"可继续输入）{RESET}")
        return None
    except Exception as _cmd_exc:
        # 命令异常不再冒泡退出（异常终止必须保持会话）
        print(f"{YELLOW}  （命令执行失败："
              f"{type(_cmd_exc).__name__}: {_cmd_exc}）{RESET}")
        return None

    # OUT-000167（L-01）：命令成功后的 CLI 同步独立处理——同步异常不能
    # 被误报成命令执行失败；命令成功状态保留，同步失败可见。
    try:
        _sync_cli_after_command(env, env.command_ctx)
    except Exception as _sync_exc:
        print(f"{YELLOW}  （命令已执行，但同步失败："
              f"{type(_sync_exc).__name__}: {_sync_exc}）{RESET}")
    # 命令请求驱动一轮运行（2026-08-15 真实验证修复）：
    # 命令置 request_run 时以该消息代替本次输入落入下方
    # "运行 Agent"流程（命令语义 = 输入一轮；消费后置回 None）
    if env.command_ctx.request_run:
        text = env.command_ctx.request_run
        env.command_ctx.request_run = None
        return text              # 命令语义=输入一轮（调用方入队 user_text）
    # 对话结束命令（/new /fork——不重放渲染）：打印单行成本状态
    # （_print_post_command_cost——失败可见不静默；resume/revert/
    # revert undo 逐轮 cost 已随渲染内嵌）
    _print_post_command_cost(spec, env.command_ctx, env.cost_display)
    return None

def _run_user_turn(env: _CliEnv, user_input: str, *,
                   user_ts: str | None = None) -> str:
    """用户文本回合（批5 2026-09-22 自 _repl_loop 提取——行为逐字保持）。

    Args:
        user_ts: user 消息 ts（0.26.1——**入队时刻**；队列 handler 自 payload
            透传；None = run_turn 收到时刻兜底）

    Returns: "continue"（回输入态）| "exit"（强制退出——保存已做）。
    本函数即输入队列 user_text handler 的实现（既有 run_turn 路径）。
    """
    args = env.args
    # 运行 Agent
    # 2026-08-16（重启调查——根因修复）：命令可能重建运行时对象
    # （/sessions resume //revert 重建 loop/context；/sessions resume 切换会话 id、
    # messages_log 与成本追踪器）——REPL 每轮从 command_ctx 取最新
    # 引用（此前用装配时局部变量——resume 重建被架空）
    (env.loop, env.context, env.current_session_id, env.messages_log,
     env.cost_tracker, env.tools) = _sync_repl_refs(env.command_ctx)

    # 回合（2026-08-26 收敛——run_turn 单入口：prepare → 流式消费
    # （consume 回调——渲染/审批交互/执行窗口）→ finalize）
    from deeparche.orch.turn import run_turn

    full_input = user_input

    _print_separator()

    executing = env.executing
    pasted_media = env._paste_parts  # 最近一轮解析出的粘贴媒体 Part

    # 执行中标志（SIGINT 优雅取消判定）+ 执行窗口内恢复
    # ENABLE_PROCESSED_INPUT（Ctrl+C 即时取消前提；窗口结束恢复
    # prompt_toolkit raw 模式）——consume 闭包持有（run_turn 保持展示无关）
    def _repl_consume(l, u, m, sm, ct, ml):
        executing["flag"] = True
        if sys.platform == "win32":
            # 切换失败可见（2026-09-15——静默失败会让 Ctrl+C 行为不一致：
            # 回退为按键语义 → 由 prompt 层双击逻辑接管）
            global _CONSOLE_MODE_WARNED
            if not _set_console_processed(True) and not _CONSOLE_MODE_WARNED:
                _CONSOLE_MODE_WARNED = True
                print(f"{DIM}  （控制台 Ctrl+C 事件模式不可用——"
                      f"Ctrl+C 将按按键语义处理：双击退出）{RESET}")
        try:
            return _consume_stream(l, u, m, sm, ct, ml,
                                   verbose=args.verbose, history=env.history,
                                   display_mode=display_state.DISPLAY_MODE,
                                   # 批5：审批经输入队列（control 即时派发）
                                   confirm_router=env.confirm_router,
                                   # T3-P2 追补：审批落点与会话 work_dir 同源
                                   work_dir=env.work_dir)
        finally:
            if sys.platform == "win32":
                _set_console_processed(False)
            executing["flag"] = False

    try:
        turn_result = run_turn(
            loop=env.loop, user_input=full_input,
            messages_log=env.messages_log,
            session=env.session, session_mgr=env.session_mgr,
            current_session_id=env.current_session_id,
            components=env.components, cost_tracker=env.cost_tracker,
            args=args, emit=_cli_emit,
            # A1（2026-08-16）：[prompts] title_prompt 配置覆盖
            title_prompt=env.prompts_cfg.get("title_prompt"),
            # 2026-08-17：取消轮从 context 取中间产物落盘
            context=env.context,
            subagent_mgr=env.subagent_mgr,
            media_parts=env.cached_media_parts + pasted_media,
            # 0.26.1：user 消息 ts = 入队时刻（队列 handler 透传）
            user_ts=user_ts,
            # 产品语义注入（平台零约定——S3）：轮次快照 + 回退永久化
            snapshot=revert_snapshot_recorder(env.components),
            revert_finalize=revert_finalize,
            consume=_repl_consume)
    except KeyboardInterrupt:
        # 回合被 Ctrl+C 打断（落在流消费保护窗口之外——如快照/保存期；
        # 2026-09-15 用户定稿：打断=回输入态，不退出）：取消 + 保存后继续
        try:
            env.loop.cancel()
        except Exception:
            pass
        _save_session_on_exit(env.session_mgr, env.current_session_id,
                              env.messages_log, env.session,
                              env.cost_tracker)
        print(f"{YELLOW}  （本轮已打断——会话已保存；"
              f"可继续对话）{RESET}")
        return "continue"
    except Exception as _turn_exc:
        # 回合异常（快照/保存/渲染等）——风格化报错 + **保持会话**
        # （异常终止不再带 traceback 退出；2026-09-15 用户定稿）
        try:
            _save_session_on_exit(env.session_mgr,
                                  env.current_session_id,
                                  env.messages_log, env.session,
                                  env.cost_tracker)
        except Exception:
            pass
        print(f"{YELLOW}  （本轮异常终止："
              f"{type(_turn_exc).__name__}: {_turn_exc}——中间产物已保留；"
              f"可继续对话，或用 /revert 回退）{RESET}")
        return "continue"

    # 第二按强制退出（2026-08-15 v2——控制台处理器置位后）：保存会话退出
    if executing["force_exit"]:
        _shutdown_session(env)
        return "exit"

    if turn_result.cancelled:
        # 2026-08-17（取消数据保存）：中间产物已落盘（stopped 标记）——
        # resume 后模型可见、渲染有"此轮被用户中断"提示。
        print(f"{DIM}  （本轮已中断——思考与工具产物已保留，resume 后可见）{RESET}")
        return "continue"
    _abort = getattr(turn_result, "abort_reason", None)
    if _abort:
        # 错误终止（非用户取消——崩溃回收 2026-09-14 语义分离）：明确
        # 原因与恢复路径；**会话可继续**（可直接发下一条，或用 /revert
        # 回退、/sessions resume 重载）——熔断不锁会话
        print(f"{YELLOW}  （本轮因错误终止：{_abort}——中间产物已保留；"
              f"可直接继续对话，或用 /revert 回退、/sessions resume 重载）{RESET}")
        return "continue"

    # 2026-10-21（回合头合并）：完成时刻 + 耗时 + 协议一行；
    # 不再使用 renderer.status 的第二个 `[elapsed | stream]`。
    try:
        from deeparche.product.cli.banner import _local_ts
        _tail = None
        for _m in reversed(list(env.messages_log or [])):
            if isinstance(_m, dict) and _m.get("role") == "assistant":
                _tail = _m
                break
        _meta = getattr(turn_result, "display_meta", {}) or {}
        _elapsed = _meta.get("elapsed")
        _protocol = _meta.get("protocol") or "stream"
        _ts = _local_ts(_tail.get("ts")) if _tail else "—"
        if _elapsed is None:
            _dur = _tail.get("duration_ms") if _tail else None
            if isinstance(_dur, (int, float)) and _dur:
                _elapsed = int(_dur) / 1000
        if _elapsed is not None:
            if _ts == "—":
                _ts = time.strftime("%Y-%m-%d %H:%M:%S")
            print(f"{DIM}  ✓ {_ts} · {float(_elapsed):.1f}s | "
                  f"{_protocol}{RESET}")
    except Exception:  # noqa: BLE001 —— 展示行不影响回合
        pass

    # 每轮成本摘要（2026-08-17：追加上下文占用显示——当轮输入/窗口/
    # 占比，>80% 预警硬压缩；数据 = 最近一次调用 API 实计 input）
    if env.cost_display:
        # 2026-08-17（D3 一致化）：getattr 保护与 --task 路径一致
        # 2026-09-14（P4 成本展示单源）：打印收敛到 print_cost_line；
        # last_call 不传——保持 UNSET 语义（本轮段自动取 turn_usage）
        _win = getattr(getattr(env.components, "compaction", None),
                       "max_tokens", None)
        print_cost_line(
            env.cost_tracker, context_window=_win,
            multimodal=bool((env.loop.capabilities or {}).get("modalities")))
        # 2026-08-24（persistent 可见非隐含——用户定稿）：REPL 每轮
        # 显示当前持久化注入（级别 + 摘要——非隐蔽操作——用户知情）
        for _p in env.context.list_persistent():
            _lv = _p.get("level", "user")
            _txt = _p["text"].replace("\n", " ")[:60]
            print(f"{DIM}  [Ⓟ {_lv}] {_txt}{RESET}")

    # 后台任务继续运行提示（2026-08-05——detach：主回合结束、子代理继续；
    # 完成结果/审批在下一轮输入前处理）。2026-09-16 F9：has_running 与
    # has_active 重复 → 合并（此处改调单一名）
    if env.background_runner is not None and env.background_runner.has_active():
        print(f"{DIM}  （后台任务运行中——输入任意内容查看完成结果/处理审批）{RESET}")

def _setup_prompt_stack(env: _CliEnv):
    """输入栈准备（原 main 2128-2211 段）。

    构建粘贴附件容器/prompt_toolkit 会话/completer；写入 env.prompt_session
    与 env.completer。prompt_toolkit 缺失或构造失败 → input() 降级（可见警告）。
    """
    # 粘贴附件容器（2026-08-17 作用域修正——**无条件定义**）：此前前移至
    # HAS_PROMPT_TOOLKIT 分支内——prompt_toolkit 未安装（HAS_PROMPT_TOOLKIT
    # =False）时 REPL 循环引用 → NameError 崩溃。修正：无条件定义（kb
    # 构造在分支内引用——作用域可见；无 prompt_toolkit 时 input() 降级
    # 路径同样需要）
    paste_attachments: list[dict] = []
    # 已通过粘贴事件处理的剪贴板图片路径（提交时兜底检测去重——
    # 同一剪贴板图片粘贴事件已处理过（含用户主动删除标记）不再重复提示）
    known_paste_paths: set[str] = set()

    # prompt_toolkit 选择框 + 历史
    prompt_session = None
    if HAS_PROMPT_TOOLKIT:
        try:
            prompt_history = FileHistory(os.path.join(os.path.dirname(__file__), ".deeparche_history"))

            def _current_model_efforts():
                """当前模型的可用思考档位（**单源** = `actions.helpers` 同函数）。

                2026-10-20（装配链审计 F7）：此前本处是**第二份实现**，且把回写后的
                `args.*`（已是「为当前模型解析出来的值」）当 `cli` 显式覆盖传进去
                ——与 `cli` 的「None = 未显式指定」契约相悖（同名函数在 helpers 里
                已修为空覆盖）。现直接复用 helpers，杜绝两份语义漂移。
                """
                from deeparche.product.orch.actions.helpers import (
                    _current_model_efforts as _shared)
                return _shared(env.command_ctx)

            # /workspace 第二位候选的数据源（函数内 import——避免模块级耦合）
            from deeparche.product.orch.workspaces import entries_for as _entries_for
            # `/decide` `/pending` 的待批 id 候选——**复用命令面同一 bus 工厂**
            # （2026-10-17；不另建查询路径）
            from deeparche.product.orch.approval_command import _bus_for

            def _skill_name_choices() -> list:
                """`/skills show <名称>` 位 1 候选（与 `/skills list` 同一管理器）。"""
                mgr = getattr(getattr(env, "components", None),
                              "skill_manager", None)
                if mgr is None:
                    return []
                return [(s.name, getattr(s, "description", "") or "")
                        for s in mgr.list_skills()]

            def _feishu_target_choices_fallback() -> list:
                """装配期旧快照（文件不可读时回退；只读）。"""
                try:
                    tools = (env.toml_config or {}).get("tools") or {}
                    feishu = tools.get("feishu_notify") or {}
                    targets = feishu.get("targets") or {}
                except Exception:  # noqa: BLE001
                    return []
                return [str(name) for name, table in targets.items()
                        if isinstance(table, dict)
                        and table.get("enabled", True) is not False]

            def _feishu_target_choices() -> list:
                """`/feishu pair|targets test` 的 target 名称（按 live work_dir）。

                不在装配期缓存投影：`/cd`/`/workspace use` 重装配后 env.work_dir
                换新，闭包必须使用新值（否则补全仍读旧工作区配置）。
                """
                return feishu_target_name_projection(
                    env.work_dir, _feishu_target_choices_fallback)()

            completer = DeepArcheCompleter(
                env.session_mgr, env.providers,
                lambda: env.args.provider or next(iter(env.providers), ""),
                checkpoint_getter=lambda: env.session.checkpoint,
                work_dir=env.work_dir,
                efforts_getter=_current_model_efforts,
                # /agent 参数补全（2026-08-03——预设名动态；2026-10-13 改为
                # **实时重扫** `_discover_presets_now`：此前取装配期快照
                # `env.agent_presets` ⇒ 手动增删改预设目录后候选仍是旧列表；
                # 候选与 `/agent` 菜单统一走 `agent_options`（discovered 优先，
                # 仅缺 code 时补 fallback——不再重复 prepend）。
                agents_getter=lambda: agent_options(_discover_presets_now(env)),
                # 命令注册表（**grammar 的唯一声明处**——命令名与参数候选
                # 都从它取；可变容器延迟取：补全器首次使用时才构建清单，
                # 装配期早于 loop_ref 填充也不丢命令）
                registry_getter=lambda: env.loop_ref.get("registry"),
                # /subagent-cancel 参数补全（2026-08-18——活跃后台任务
                # id 候选——可取消的对象）
                subagent_getter=lambda: (
                    env.command_ctx.subagent_mgr.list_background_tasks()
                    if env.command_ctx is not None and env.command_ctx.subagent_mgr is not None else []),
                # /mcp restart <名称> 第二位候选（2026-10-12——服务器名动态：
                # 从 MCPManager 实时取；管理器缺失 ⇒ 空候选，不阻断输入）
                mcp_servers_getter=lambda: (
                    env.components.mcp_manager.list_servers()
                    if getattr(env.components, "mcp_manager", None) is not None else []),
                # /workspace <子命令> <路径|别名> 第二位候选（2026-10-12——已登记工作区；
                # 异常由补全器 `_safe` 兜底 ⇒ 不阻断输入）
                workspaces_getter=lambda: _entries_for(str(env.work_dir or ".")),
                # ── 子菜单补齐（2026-10-17）────────────────────────────────
                # `/decide <id>` 与 `/pending <id>` 的位 0 候选——**与 `/pending`
                # 同一数据面**（approval bus 的 `list_pending`）：不另建查询，
                # 异常由补全器 `_safe` 兜底（候选面不阻断输入）。
                approval_ids_getter=lambda: [
                    {"id": r.request_id, "tool": r.tool_name,
                     "requester": r.requester}
                    for r in _bus_for(env.command_ctx).list_pending(ensure=False)],
                # `/skills show <名称>` 位 1 候选（见 `_skill_name_choices`）
                skill_names_getter=_skill_name_choices,
                # `/feishu pair|targets test` 的已有 target 名称（只读配置投影）
                feishu_targets_getter=_feishu_target_choices,
                # `/t <N>` 位 0 候选：`all` 由候选源内补，这里给**近期**条目 id
                # （倒序取最近 20 条——`/t` 日常就是看最近几条）
                transcript_getter=lambda: [
                    (str(e.entry_id), e.entry_type)
                    for e in ((env.history.get_all()
                               if getattr(env, "history", None) else []) or [])][-20:],
                # OUT-420：goals/persistent/config/cleanup 的只读投影
                persistent_ids_getter=lambda: (
                    env.context.list_persistent() if env.context else []),
                cleanup_ops_getter=lambda: (
                    (env.context.cleanup_status().get("active", [])
                     if env.context is not None
                     and hasattr(env.context, "cleanup_status") else [])),
                config_getter=lambda kind="deeparche": _config_completion_data(
                    env.work_dir, kind),
            )
            # 2026-08-17（Ctrl+Enter 失效回归修复——版本定位 760acb8）：
            # 自定义 kb 传入 PromptSession 会**替换**默认 basic bindings
            # （不 merge）——760acb8 引入多行输入时只绑了 enter/escape+enter，
            # 默认绑定中 multiline 模式的 c-enter 处理器随之丢失——Ctrl+Enter
            # 无绑定无响应。修复：显式补 c-enter 换行绑定（提取
            # _build_prompt_keybindings——含全部绑定——单测锁定注册）
            kb = _build_prompt_keybindings(paste_attachments, known_paste_paths)

            prompt_session = PromptSession(
                history=prompt_history,
                multiline=True,
                key_bindings=kb,
                # 2026-08-17（死锁防护——机制核实修正）：Application
                # timeoutlen **默认 1.0 秒**（application.py L197——实例属性
                # 非构造参数）——escape 键挂起 1 秒后自动 flush（不永久
                # 冻结——"死锁"不成立；CSI-u 未命中时退化为乱码）。曾误
                # 判"默认 None 永久挂起"并尝试传 timeoutlen=0.5——Prompt
                # Session 无此参数——构造失败 → 降级 input()（Ctrl+V 等
                # 全部功能静默失效——用户实测）。修正：不传参数——依赖
                # 默认 1.0 秒超时 + 哨兵注册（CSI-u 命中即时换行）双保险。
            )
        except Exception as _pt_exc:
            # 2026-08-17（Ctrl+V 静默失效教训——不静默）：prompt_toolkit
            # 会话构造失败此前静默 pass → 降级 input()——粘贴处理器/补全/
            # 多行/剪贴板图片功能**静默消失**（用户实测"Ctrl+V 坏了"——
            # 实为构造 NameError 被吞）。修复：降级必须可见——打印警告
            # （用户至少知道功能受限；同时引用顺序 bug 已修复）
            print(f"{YELLOW}  ⚠ 增强输入不可用（降级基础 input）："
                  f"prompt_toolkit 会话构造失败: {_pt_exc}{RESET}")
            completer = None

    env.prompt_session = prompt_session
    env.completer = completer
    return paste_attachments, known_paste_paths

def _setup_prompt_stack_attachments(env: _CliEnv):
    """粘贴容器桥接（任务B：_setup_prompt_stack 构建的容器供 repl 使用）。"""
    if not hasattr(env, "_paste_attachments"):
        att, known = _setup_prompt_stack(env)
        object.__setattr__(env, "_paste_attachments", att)
        object.__setattr__(env, "_known_paste_paths", known)
    return env._paste_attachments, env._known_paste_paths

# 控制台处理器强引用（2026-09-15——ctypes 回调若仅函数局部持有，可能被 GC
# → 处理器静默失效 → Ctrl+C 落到默认处理器在任意时刻抛 KeyboardInterrupt
# （时序相关"流式中一按就退"的嫌疑根因之一））。同时防重复注册（幂等）。
_CONSOLE_HANDLER_REFS: list = []
_CONSOLE_CTRL_INSTALLED = False
# 控制台模式切换失败的一次性提示标记（2026-09-15）
_CONSOLE_MODE_WARNED = False


def _make_sigint_handler(executing: dict, get_loop, get_subagent_mgr,
                         cancel_router=None):
    """构造 SIGINT 处理器（独立工厂——可单测；loop/mgr 均为调用期取值）。

    2026-08-03 语义（逐字保留）：
    - 执行中第一按 Ctrl+C：取消当前轮次（loop 每轮检查 is_cancelled → [Cancelled]；
      后台子代理 wait_all 经 cancel_check 中断、未决审批拒绝）——回 REPL 继续；
    - 执行中第二按：恢复默认 KeyboardInterrupt 强制退出；
    - 等待输入时（非执行中）Ctrl+C 保持原语义（prompt 层 KeyboardInterrupt → 保存退出）。

    2026-09-14：/sessions resume、/new 会替换会话 loop（actions.agent/session 写回
    ctx.loop）——getter 调用期取值保证取消作用于**当前** loop；此前闭包捕获
    装配期 loop，切换后第一按"取消中"作用于旧 loop、第二按直接强退。
    """

    def _sigint_handler(sig, frame):
        if executing["flag"]:
            loop = get_loop()  # 调用期取值（/sessions resume、/new 后作用于当前 loop）
            if loop is not None and loop.is_cancelled:
                # 第二次：强制退出（恢复默认处理）
                import signal as _sig
                _sig.signal(_sig.SIGINT, _sig.default_int_handler)
                os.kill(os.getpid(), _sig.SIGINT)
            else:
                if cancel_router is not None:
                    # 批5：取消经输入队列（control 即时派发——审计可见）；
                    # handler 执行既有回路（loop.cancel + 子代理级联取消）
                    cancel_router(loop, get_subagent_mgr())
                else:
                    if loop is not None:
                        loop.cancel()
                    subagent_mgr = get_subagent_mgr()
                    if subagent_mgr is not None:
                        # 级联取消（2026-08-03——问题 2 修复）：子代理线程的
                        # loop 同步 cancel——其 LLM 流即时中断（不再消耗 token）
                        subagent_mgr.cancel_all_subagents()
                print(f"\n{YELLOW}  ⌛ 取消中（当前轮次结束后返回；再按 Ctrl+C 强制退出）{RESET}")
        else:
            # 等待输入：恢复默认 → prompt 层正常 KeyboardInterrupt 路径（保存退出）
            import signal as _sig
            _sig.signal(_sig.SIGINT, _sig.default_int_handler)
            os.kill(os.getpid(), _sig.SIGINT)

    return _sigint_handler


def _install_interrupt_handlers(executing: dict, get_loop, get_subagent_mgr,
                                cancel_router=None) -> None:
    """SIGINT/console Ctrl 处理器安装（原 main 2213-2297 段——逐字保留）。

    2026-09-14：处理器经 `_make_sigint_handler` 构造（loop/mgr 调用期取值
    ——/sessions resume、/new 切换会话后取消仍作用于当前 loop）。
    """
    _sigint_handler = _make_sigint_handler(executing, get_loop, get_subagent_mgr,
                                           cancel_router=cancel_router)

    # 2026-08-17（管道崩溃 P0 修复——真实入口复验教训第二实例）：
    # _set_console_processed 此前定义在下方 isatty 分支内——管道/非 tty
    # 输入时 def 不执行 → REPL 执行窗口调用 UnboundLocalError——任何管道
    # 驱动第一轮必崩（单元/集成测试不跑 main 全流程所以漏网）。已提升
    # 模块级无条件定义（win32 门控——见 _set_console_processed）。
    if sys.stdin.isatty():
        if sys.platform == "win32":
            # 2026-08-15 v2（真实终端验证修复）：prompt_toolkit 把控制台设为
            # raw 模式（ENABLE_PROCESSED_INPUT 关闭）——Ctrl+C 变成按键
            # \x03 而非 CTRL_C_EVENT：生成期间无人读取（排队），回合结束
            # prompt 恢复读取 → 补触发退出（"缓存操作"）。v1 的控制台
            # 处理器收不到事件（事件根本没产生）。修复：执行窗口内恢复
            # ENABLE_PROCESSED_INPUT（Ctrl+C → CTRL_C_EVENT → 处理器即时
            # cancel——主循环 chunk 边界观察到 → [Cancelled]）；窗口结束
            # 恢复 prompt_toolkit 模式（输入期 Ctrl+C 保持原语义：保存退出）。
            import ctypes
            _K32 = ctypes.windll.kernel32
            _STD_INPUT = -10

            def _win_ctrl(ctrl_type: int) -> int:
                if ctrl_type == 0:  # CTRL_C_EVENT
                    if executing["flag"]:
                        loop = get_loop()  # 调用期取值（会话切换后生效）
                        subagent_mgr = get_subagent_mgr()
                        if loop is not None and not loop.is_cancelled:
                            try:
                                if cancel_router is not None:
                                    # 批5：console Ctrl 取消经输入队列（同源）
                                    cancel_router(loop, subagent_mgr)
                                else:
                                    loop.cancel()
                                    if subagent_mgr is not None:
                                        # 级联取消子代理（LLM 流即时中断）
                                        subagent_mgr.cancel_all_subagents()
                                sys.stdout.write(
                                    f"\n{YELLOW}  ⌛ 取消中（当前轮次结束后返回；"
                                    f"再按 Ctrl+C 强制退出）{RESET}\n")
                                sys.stdout.flush()
                            except Exception:
                                pass
                            return True  # 已处理——不终止进程
                        # 第二次：强制退出——置位 + 主线程中断（_consume_stream
                        # 返回后 REPL 检查 force_exit 保存退出；若中断
                        # 提前到达由顶层 except 兜底清理）。返回 False
                        # 前恢复控制台行编辑模式（2026-08-16：硬终止
                        # 不执行 finally——否则遗留 raw 模式污染下次启动）
                        try:
                            executing["force_exit"] = True
                            _reset_console_mode()
                            ctypes.pythonapi.PyErr_SetInterrupt()
                        except Exception:
                            return False
                        return True
                    return False  # 输入期不应到达（processed input 已关闭）——防御
                return False

            global _CONSOLE_CTRL_INSTALLED
            if _CONSOLE_CTRL_INSTALLED:
                return  # 幂等：重复安装会叠加处理器（一次按键多次回调）
            _CTRL_FUNC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulong)
            _win_ctrl_handler = _CTRL_FUNC(_win_ctrl)
            # 强引用保持（2026-09-15）：仅局部持有 → 回调可能被 GC →
            # 处理器静默失效（异常时序的 Ctrl+C 行为——见模块头注释）
            _CONSOLE_HANDLER_REFS.append(_win_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_ctrl_handler, True)
            _CONSOLE_CTRL_INSTALLED = True
        else:
            # POSIX：信号处理器在主线程即时执行（EINTR 中断阻塞调用）——
            # 保留信号方案（执行中第一按取消 / 第二按强制退出 / 输入中保存退出）
            import signal as _sig
            _sig.signal(_sig.SIGINT, _sigint_handler)

def _drain_background_events(background_runner, subagent_mgr, context,
                             messages_log: list, *, components=None,
                             work_dir=None, renderer=None) -> None:
    """输入前后台事件处理（原 main 2400-2421 段——detach 语义配套）。

    **实现单源**（2026-10-13）：机制（取回 / 注入 / 落盘 / 快照刷新）搬到
    `product/orch/turn_boundary.flush_turn_boundary`——此前只此一处实现，
    服务面与 `--task`/`--exec` 全漏（后台结果永久丢失）。

    **渲染单源**（2026-10-13 用户裁定）：通知行按**用户消息**样式渲染
    （`banner.render_user_message`——与历史渲染**同一实现**）⇒ 不再有"裸行打印"
    的第二套样式（用户报障："挤在 `>` 提示符处、半像半不像"）。`renderer=None`
    ⇒ 回退既有 `print`（非交互/测试路径，行为不变）。

    D2（2026-10-16）：`inject_messages` 从**装配产物**取（`components`——
    真源是装配期解析的 `[prompts].inject_messages` 生效表），**不自己读 toml**
    （原始全局节 ≠ 并层结果 ⇒ 第二条读取路径）。
    """
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    for _kind, line in flush_turn_boundary(background_runner=background_runner,
                                          context=context,
                                          messages_log=messages_log,
                                          components=components,
                                          work_dir=work_dir,
                                          subagent_mgr=subagent_mgr,
                                          inject_messages=getattr(
                                              components, "inject_messages", None)):
        # 2026-10-17（存储 role 体系）：边界行经**分派单点**渲染——系统通知
        # （模型可见）与**内部记录**（用户可见、模型不可见）各走各的样式；
        # 与重放渲染同一判定 ⇒ **对话时 == 重放时**。
        if renderer is not None:
            renderer.boundary_line(_kind, line)
        else:
            print(DisplayRenderer.boundary_text(_kind, line), end="")

def _cli_select_adapter(title: str, options) -> str | None:
    """api 选择器适配（(value, title, footer) → CLI 网格选择器）。

    C4b（2026-09-24——无 TTY 语义）：stdin/stdout 非 tty（脚本/管道/--exec）→
    **可见取消**（选择不替用户猜——对齐 WebUI select 超时=取消；不挂死）。

    2026-10-20 真实 CLI 测试修正两处：① 取消提示曾是写死的「请用显式参数
    （如 /sessions resume all <id>）」——`/model` `/provider` 也照抄这句，示例与当前命令
    无关；② 只说不做——脚本里 `/model` 敲下去**什么都拿不到**（TTY 下那是
    选择器，非交互下只剩"已取消"）。现改为**列出候选值**：任何调用方都成立
    （不写死命令名），用户/脚本看到即可直接用显式参数重跑。
    """
    options = list(options)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{YELLOW}  （非交互环境：选择器不可用——用显式参数，"
              f"候选见下）{RESET}")
        shown = options[:20]
        for value, opt_title, _footer in shown:
            print(f"{DIM}    {value}  {opt_title}{RESET}")
        if len(options) > len(shown):
            print(f"{DIM}    … 共 {len(options)} 条（其余略——"
                  f"完整清单见对应查看命令）{RESET}")
        return None
    opts = [SelectOption(title=t, value=v, footer=f) for v, t, f in options]
    return interactive_select(title, opts)

def _cli_render_history_adapter(messages: list[dict], cost_rows: list[str] | None = None,
                                *, args=None, history=None) -> None:
    """api 渲染历史适配（/sessions resume //revert 重放——record_history=False）。

    cost_rows（2026-08-17）：命令层预计算逐轮成本行——渲染每轮内容后
    紧跟该轮 cost（与 REPL 每轮同款）。（2026-08-26 任务B：模块级化——
    args/history 显式入参——经 partial 绑定保持 CommandContext 契约）
    """
    # record_history=False（2026-08-13 P2）：/sessions resume //revert 重放渲染
    # 不写入 OutputHistory——此前重放重复记录（/t 列表成对重复）
    _render_history(messages, DisplayRenderer(verbose=args.verbose,
                                              history=history,
                                              record_history=False,
                                              display_mode=display_state.DISPLAY_MODE),
                    cost_rows)
