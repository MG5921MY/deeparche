"""
CLI 交互循环（B3 2026-09-12——自 cli/main.py 拆出；T5 迁移到 Harness）。

职责：REPL 运行环境（_CliEnv）、输入栈装配（prompt_toolkit 会话/补全/
键位）、主循环（本地命令 + 业务命令 + 回合驱动 + 中断处理 + 退出）。

业务命令与回合只经 `CliControl`（`deeparche.product.harness` 公共面）；CLI 不持有
ProductRuntime / CommandContext / session_mgr / EventLog / 审批总线对象。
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
    from prompt_toolkit.history import InMemoryHistory
    HAS_PROMPT_TOOLKIT = True
except ImportError:
    HAS_PROMPT_TOOLKIT = False

from deeparche.llm.adapter import THINKING_EFFORTS
from deeparche.product.cli import display_state
from deeparche.product.cli.colors import DIM, RED, RESET, YELLOW
from deeparche.product.cli.commands import (
    LOCAL_COMMANDS,
    LOCAL_SPECS,
    handle_transcript,
)
from deeparche.product.cli.picker import SelectOption, interactive_select
from deeparche.product.cli.renderer import DisplayRenderer, _print_separator
from deeparche.product.orch.config import config_write_target  # noqa: F401
from deeparche.orch.model_config import load_toml
from deeparche.product.cli.input_stack import (
    DeepArcheCompleter,
    _all_command_names,
    _build_prompt_keybindings,
)
from deeparche.product.orch.console import (
    reset_console_mode as _reset_console_mode,
    set_console_processed as _set_console_processed,
)
from deeparche.product.cli.consume import (
    _cli_emit,
    consume_turn,
    print_command_cost,
    print_cost_text,
    print_user_timestamp,
    _strip_env_details,
)
from deeparche.product.cli.media import (
    _detect_clipboard_image,
    _maybe_hint_media_path,
    _resolve_paste_markers,
    build_turn_media_parts,
)
from deeparche.product.cli.banner import _render_history
from deeparche.product.cli.tasks import (
    _durable_session_id,
    _print_saved_session_if_durable,
)


class _FeishuTargetNameProjection:
    """CLI 只读 target 名称投影（#6——不装配、不解析 ${VAR}、不碰 ID）。

    E4b display-only allowlist（显式保留，理由）：本类只读**配置写入目标**
    TOML 的 `[tools.feishu_notify.targets]` 名称做补全展示，不装配会话、
    不解析环境变量、不持有/派生任何 target ID；走通用 `config` 公共面会
    丢失 mtime stamp 缓存并在每次按键重解析整份 TOML，且需要活动句柄。
    因此直接 `config_write_target` + `load_toml` 读取作为 display-only
    例外登记（`tests/test_api_contract.py::CLI_DISPLAY_ORCH_EXCEPTIONS`），
    不得在此扩展为配置写/装配路径。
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
        except Exception:                                      # noqa: BLE001
            return list(self._fallback())
        self._stamp = stamp
        self._names = names
        return list(names)


def feishu_target_name_projection(
        work_dir: str | Path,
        fallback: Callable[[], list[str]]) -> Callable[[], list[str]]:
    """构造只读 target 名称投影（公共契约；实现类保持私有）。"""
    return _FeishuTargetNameProjection(work_dir, fallback)


def _config_completion_data(env: "_CliEnv",
                            kind: str = "deeparche") -> dict[str, list]:
    """`/config` 补全的只读数据投影（经 harness config 面；不写配置）。

    E4（2026-12-09）：不再自行解析 TOML/备份目录——键/节/备份全部来自
    `service.config.keys/sections/backups`（与 `/config` 命令同源）。
    """
    control = getattr(env, "control", None)
    empty = {"config_keys": [], "config_sections": [], "config_backups": []}
    if control is None:
        return empty
    try:
        from deeparche.product.harness import CONFIG_BACKUPS_MAX_LIMIT
        target = "permissions" if kind == "permissions" else "deeparche"
        handle = control.require_handle()
        api = control.service.config
        backups: list[str] = []
        cursor: str | None = None
        while True:
            page = api.backups(
                handle, target=target, limit=CONFIG_BACKUPS_MAX_LIMIT,
                cursor=cursor)
            backups.extend(
                str(row.get("name") or "")
                for row in page.items
                if str(row.get("name") or ""))
            if not page.page.has_more:
                break
            cursor = page.page.next_cursor
            if cursor is None:
                raise ValueError(
                    "config backups page has_more 但缺少 next_cursor")
            cursor = cursor.value
        return {
            "config_keys": list(api.keys(handle, target=target).items),
            "config_sections": list(
                api.sections(handle, target=target).items),
            "config_backups": backups,
        }
    except Exception:                                          # noqa: BLE001
        return empty


def _runtime_candidates(env: "_CliEnv", text: str,
                        cursor: int) -> dict | None:
    """业务命令候选的 Harness 最终结果（方案 B——**唯一数据面**）。

    `None` = 无活动句柄/调用失败/不可用：补全器回退本地 resolver（测试/
    离线路径），不在 CLI 侧复制候选数据。
    """
    control = getattr(env, "control", None)
    if control is None:
        return None
    try:
        return control.candidates(text, cursor) or None
    except Exception:                                          # noqa: BLE001
        return None


def _event_ids_getter(env: "_CliEnv") -> list[tuple[str, str, str]]:
    """`/sessions fork|revert event` 的 event 候选（harness 单源）。

    数据面 = 显式分页循环 `control.event_targets(limit=MAX, before_seq=...)`：
    完整事件时间线中可见的 user turn start（压缩/窗口裁剪后旧轮仍在），
    每页有界、按 seq 游标向前拼接；未开句柄/异常 ⇒ 空候选。
    """
    from deeparche.core.event_window import EVENT_TARGETS_MAX_LIMIT
    control = getattr(env, "control", None)
    if control is None:
        return []
    try:
        pages: list[list[tuple[str, str, str]]] = []
        before_seq: int | None = None
        while True:
            page = control.event_targets(
                limit=EVENT_TARGETS_MAX_LIMIT, before_seq=before_seq)
            pages.append([
                (str(row.event_id), str(row.label), str(row.footer))
                for row in page.items])
            if not page.page.has_more:
                break
            cursor = page.page.next_cursor
            if cursor is None:
                raise ValueError(
                    "event_targets has_more=True 但 next_cursor 为空")
            before_seq = int(cursor.value)
        return [row for chunk in reversed(pages) for row in chunk]
    except Exception:                                          # noqa: BLE001
        return []


@dataclass
class _CliEnv:
    """REPL 运行期共享环境（Harness 控制面 + 展示状态单载体）。"""

    control: Any
    args: Any
    work_dir: str
    history: Any
    executing: dict
    #: 成本展示开关（`/cost-display`；运行时持会话内状态、命令后经
    #: CommandOutcome 回写——CLI 只读投影，默认 on 与旧 CLI 一致）。
    cost_display: bool = True
    context_window: int | None = None
    confirm_handler: Any = None
    command_registry: Any = None
    providers_map: dict = field(default_factory=dict)
    toml_config: dict = field(default_factory=dict)
    caps: Any = None
    startup: Any = None
    prompt_session: Any = None
    completer: Any = None
    input_history: Any = None
    #: 工作区配置加载器（入口注入——`/cd` 后重解析 toml；CLI 不自建读取实现）
    reload_toml_config: Any = None


class _SessionListAdapter:
    """补全器只读会话列表适配（Harness `session.list` 分页单源）。

    补全候选需要完整集合，但必须**显式**按 cursor 分批读取（默认 50 不再
    代表全量），不依赖旧 `limit=0` 全量语义。
    """

    def __init__(self, control: Any) -> None:
        self._control = control

    def list_sessions(self) -> list:
        if self._control is None:
            return []
        return list(self._control.iter_sessions(view="all"))


def _shutdown_session(env: "_CliEnv", *, force: bool = False) -> None:
    """退出收尾（关闭会话 runtime → 停常驻进程 → 已保存提示/再见）。

    正常退出（`/exit`/EOF）若会话仍在 retiring：可见提示并等 worker
    settle 后关闭会话（不提前关 runtime/释放 writer）。二次 Ctrl+C/强退
    `force=True` 不等待 settle：保留恢复语义（未完成 finalize 由恢复路径
    识别为 interrupted/cancelled，不伪造 completed）。
    """
    control = getattr(env, "control", None)
    sid = _durable_session_id(control)
    try:
        if control is not None:
            if not force:
                try:
                    state = control.turn_driver_state()
                except Exception:                              # noqa: BLE001
                    state = None
                if state == "running":
                    # 退出时仍有活动回合：先请求取消（落取消终态/不伪报完成）
                    try:
                        control.cancel()
                    except Exception:                              # noqa: BLE001
                        pass
                    state = "retiring"
                if state == "retiring":
                    print(f"{YELLOW}  ⌛ 取消收尾中"
                          f"（等待收尾完成后退出）…{RESET}")
                    while True:
                        try:
                            if control.wait_turn_settled(timeout=0.25):
                                break
                        except KeyboardInterrupt:
                            print(f"{YELLOW}  ⌛ 强制退出"
                                  f"（收尾未完成，保留恢复语义）{RESET}")
                            break
                        if getattr(env, "executing", {}).get("force_exit"):
                            break
            env.control.close()
        else:
            raise AttributeError("legacy env")
    except BaseException:                                      # noqa: BLE001
        try:
            mcp = getattr(getattr(env, "components", None), "mcp_manager", None)
            if mcp is not None:
                mcp.stop_all()
        except BaseException:                                  # noqa: BLE001
            pass
    _print_saved_session_if_durable(control, sid=sid)
    try:
        from deeparche.core.process import stop_all_processes
        stop_all_processes(str(getattr(env, "work_dir", "") or ""))
    except BaseException:                                      # noqa: BLE001
        pass
    print(f"{DIM}再见{RESET}")


def _agent_options_from_harness(control: Any, work_dir: str,
                                toml_config: dict | None = None,
                                ) -> list[tuple[str, str]]:
    """`/agent` 候选的只读 live 投影（harness `agents.options` 单源——E4b）。

    每次补全都会调用 harness `agents.options(work_dir=..., toml_config=...)`：
    由 harness 在**调用时**重扫预设目录并构造候选，恢复旧 CLI
    「新增/改名/删除预设立即反映」的语义。`toml_config` 是调用方当前
    会话配置快照（应用 `[agents].directories / directories_mode`）；
    不读 `CapabilitiesInfo.agent_options` 快照，不在 CLI 侧自拼发现。
    """
    service = getattr(control, "service", None) if control is not None else None
    if service is None:
        return []
    try:
        rows = service.agents.options(
            work_dir=str(work_dir or ""), toml_config=toml_config).items
    except Exception:                                          # noqa: BLE001
        return []
    return [(str(agent.name), str(agent.description)) for agent in rows]


def _pending_queue_rows(env: "_CliEnv") -> list[Any]:
    try:
        return list(env.control.iter_queue_items())
    except Exception:                                          # noqa: BLE001
        return []


def _pending_user_activity(env: "_CliEnv") -> str:
    """待处理用户输入/审批存在时返回可见原因；空串 = 无（B7）。

    只读投影（Harness `queue.list` / `approval.list` 游标分页）——不持有
    队列/审批总线对象，也不得复制第二队列。
    """
    rows = _pending_queue_rows(env)
    if any(str(getattr(row, "source", "") or "") != "continuation"
           for row in rows):
        return "检测到待处理用户输入"
    try:
        approvals = list(env.control.iter_approvals())
    except Exception:                                          # noqa: BLE001
        approvals = []
    if approvals:
        return "检测到待处理审批"
    return ""


def _notify_user_activity(env: "_CliEnv", reason: str) -> None:
    """通用入口：告知续跑来源"用户有新输入/命令/待办"（不解释具体来源）。

    实现单源：Harness `turn.user_activity` 委托运行时调用
    `continuation.notify_user_activity`（CLI 不持有 context/来源状态）。
    """
    control = getattr(env, "control", None)
    if control is None:
        return
    try:
        lines = control.user_activity(reason=reason)
    except Exception:                                          # noqa: BLE001
        return
    for line in lines or ():
        print(f"{DIM}{line}{RESET}")


def _maybe_continue(env: "_CliEnv") -> str | None:
    """回合间续跑（恢复旧 CLI `interval_wait=True` 语义——R4）。

    旧 CLI 在 `_maybe_continue` 里先查 `_pending_user_activity`（B7 用户
    优先），再以 `interval_wait=True` 驱动续跑来源。新架构中"问来源/注入/
    入队"由运行时单源完成（`_queue_user_text` 入队 source="continuation"），
    CLI 只负责**检查用户活动 → 按来源过滤 pending → 显示节奏提示 → 驱动
    下一回合**：

    - 待处理用户输入/审批存在 ⇒ 通知来源（goal 等自行暂停）并**不续跑**；
    - 仅 `source == "continuation"` 的待办可自动续跑；其它待办（用户/外部
      输入）属用户活动（B7 用户优先）——不自动执行；
    - `interval_s`/`reason` 由行元数据携带（运行时未带 ⇒ 0，不重复等待，
      节奏已由交互回合在运行时侧完成；notice 已即时展示）。
    """
    pending = _pending_user_activity(env)
    if pending:
        _notify_user_activity(env, pending)
        return None
    rows = _pending_queue_rows(env)
    if not rows:
        return None
    candidates = [row for row in rows
                  if str(getattr(row, "source", "") or "")
                  == "continuation"]
    if not candidates:
        return None
    row = candidates[0]
    text = str(getattr(row, "text", "") or "").strip()
    item_id = str(getattr(row, "item_id", "") or "")
    if not text or not item_id:
        return None
    try:
        interval_s = float(getattr(row, "interval_s", 0.0) or 0.0)
    except (TypeError, ValueError):
        interval_s = 0.0
    try:
        if not env.control.queue_remove(item_id):
            return None
    except Exception:                                          # noqa: BLE001
        return None
    if interval_s > 0:
        reason = str(getattr(row, "reason", "")
                     or getattr(row, "source", "") or "续跑")
        print(f"{DIM}⏱ {reason}：{interval_s:g}s 后继续"
              f"（Ctrl+C 暂停当前续跑）{RESET}")
        try:
            time.sleep(interval_s)
        except KeyboardInterrupt:
            print(f"{DIM}（已中断续跑——回到等待输入）{RESET}")
            return None
    return text


def _emit_boundary_rows(env: "_CliEnv") -> None:
    """空闲期 boundary drain（旧 CLI `_drain_background_events` 语义——R4b）。

    在**下一提示前**取走算力边界行（后台结果 / 能力变更 / 热重载）并展示；
    实现单源：Harness `turn.boundary` → 运行时 `flush_boundary`（幂等）。
    失败不阻断输入（提示前展示是增强，不是回合语义）。
    """
    control = getattr(env, "control", None)
    if control is None:
        return
    try:
        rows = control.boundary()
    except Exception:                                          # noqa: BLE001
        return
    for kind, text in rows or ():
        sys.stdout.write(DisplayRenderer.boundary_text(str(kind), str(text)))
        sys.stdout.flush()


def _repl_loop(env: _CliEnv) -> None:
    """REPL 主循环（输入 → 媒体/粘贴 → 本地/业务命令 → turn → 成本）。"""
    paste_attachments, known_paste_paths = _setup_prompt_stack_attachments(env)
    env._paste_parts = []
    prompt_session = env.prompt_session
    completer = env.completer
    _last_interrupt = 0.0

    while True:
        _next_input = _maybe_continue(env)
        if _next_input is not None:
            if _run_user_turn(env, _next_input, source="continuation",
                              show_user_ts=False) == "exit":
                break
            continue
        # 空闲期边界 drain（R4b）：上一回合结束后、下一提示前——后台结果/
        # 能力变更不得等到下一次回合收尾才出现（旧 CLI 输入前 drain）。
        _emit_boundary_rows(env)
        try:
            if prompt_session:
                user_input = prompt_session.prompt(
                    HTML("<dim>&gt; </dim>"),
                    completer=completer,
                    complete_while_typing=True,
                ).strip()
            else:
                user_input = input(f"{DIM}> {RESET}").strip()
            user_input = _strip_env_details(user_input)
        except EOFError:
            _shutdown_session(env)
            break
        except KeyboardInterrupt:
            _now = time.monotonic()
            if _now - _last_interrupt <= 2.0:
                _shutdown_session(env)
                break
            _last_interrupt = _now
            print(f"{DIM}  （再按一次 Ctrl+C 退出；或输入 /quit）{RESET}")
            continue

        if not user_input:
            continue

        _record_cli_input(env, user_input)
        # B7（R4c 2026-12-09）：用户输入后、**本地/业务命令分发前**统一通知
        # 续跑来源一次（旧 CLI `repl.py:394` 同位置）——命令/本地命令/普通
        # 输入同覆盖；运行时不再按 source 重复通知（保持单次）。
        _notify_user_activity(env, "检测到用户新输入/命令")
        _maybe_hint_media_path(user_input)
        if not user_input.startswith("/"):
            clip_path = _detect_clipboard_image()
            if clip_path and clip_path not in known_paste_paths:
                known_paste_paths.add(clip_path)
                print(f"{YELLOW}  检测到剪贴板图片（粘贴事件未生效）: "
                      f"{clip_path}{RESET}")
                print(f"{DIM}  可用 --image {clip_path} 传入，或直接输入路径让"
                      f"模型读取{RESET}")

        user_input, paste_parts = _resolve_paste_markers(
            user_input, paste_attachments)
        env._paste_parts = paste_parts

        _local = _handle_local_command(env, user_input)
        if _local == "exit":
            break
        if _local:
            continue

        if user_input.startswith("/"):
            request_run = _dispatch_business_command(env, user_input)
            if request_run:
                if _run_user_turn(env, request_run,
                                  show_user_ts=False) == "exit":
                    break
            continue

        if _run_user_turn(env, user_input) == "exit":
            break


def _local_command_head(user_input: str) -> str:
    """本地命令判定只看**精确首词**（禁 startswith——/displayx 不是 /display）。"""
    return str(user_input or "").split(None, 1)[0]


def _local_help_query_lines(user_input: str) -> list[str] | None:
    """`/help <本地命令>` 的详情行；None = 不是本地命令帮助查询。

    本地命令属于 CLI 展示层（`LOCAL_SPECS`），不在产品命令注册表——
    因此该查询必须在 CLI 拦截，交给 Harness 只会落入产品 `/help` 的
    注册表查找（unknown）。这是**只读查询**：不执行本地命令本身，
    `/help <local>` 之外的本地命令仍按原路径处理。
    """
    parts = str(user_input or "").split()
    if len(parts) < 2 or parts[0] != "/help":
        return None
    name = parts[1]
    if not name.startswith("/"):
        name = f"/{name}"
    spec = LOCAL_SPECS.get(name)
    if spec is None:
        return None
    return [
        f"  {spec.name:<20} {spec.help}",
        "    （CLI 本地命令——参数候选由展示层声明）",
    ]


def _render_local_help_query(user_input: str) -> bool:
    """渲染 `/help <本地命令>`；True = 已处理（不再交 Harness）。"""
    lines = _local_help_query_lines(user_input)
    if lines is None:
        return False
    print("\n".join(lines))
    return True


def _render_cli_help(env: _CliEnv, *, execute: bool = True) -> None:
    """`/help` 无参：frame 命令（Harness 注册表）+ CLI 本地段（仅 CLI）。"""
    lines: list[str] = []
    if execute:
        try:
            outcome = env.control.command(
                "/help", emit=None,
                confirm=_make_confirm(env.work_dir, env.control),
                select=_cli_select_adapter,
                render_history=_cli_render_history_adapter(env))
            for row in (outcome.output or ()):
                lines.extend(str(row.text).splitlines())
            if not outcome.ok:
                lines.clear()
        except Exception:                                      # noqa: BLE001
            lines.clear()
    if not lines:
        lines = ["命令："]
        caps = getattr(env, "caps", None)
        rows = list(getattr(caps, "commands", ()) or ())
        if rows:
            for row in sorted(rows,
                              key=lambda item: str(getattr(item, "name", ""))):
                lines.append(f"  {str(getattr(row, 'name', '')):<20} "
                             f"{str(getattr(row, 'help', '') or '')}")
        else:
            reg = getattr(env, "command_registry", None)
            if reg is not None:
                for name in sorted(reg.command_names()):
                    spec = reg.find_command(name)
                    lines.append(f"  {name:<20} {getattr(spec, 'help', '')}")
        lines.append("提示：/ 开头 = 命令（CLI：/ 后 Tab 补全；"
                     "服务面：命令候选经 /api 消费）")
    if LOCAL_COMMANDS:
        local = ["本地命令（仅 CLI）："]
        local.extend(f"  {name:<20} {desc}"
                     for name, desc in LOCAL_COMMANDS.items())
        insert_at = next(
            (i for i, line in enumerate(lines)
             if str(line).startswith("提示：")), len(lines))
        lines[insert_at:insert_at] = local
    print("\n".join(lines))


def _handle_local_command(env: _CliEnv, user_input: str) -> str:
    """纯 CLI 展示/退出命令（不进命令注册表）。

    Returns:
        `""` = 非本地命令；`"handled"` = 已处理（继续循环）；
        `"exit"` = 退出信号（`/quit` 收尾后由调用方 break）。
    """
    if not user_input.startswith("/"):
        return ""
    head = _local_command_head(user_input)
    rest = user_input[len(head):].strip()
    if head == "/help" and not rest:
        _render_cli_help(env)
        return "handled"
    if head == "/help" and _render_local_help_query(user_input):
        return "handled"
    if head in LOCAL_COMMANDS or (
            user_input.startswith("/") and user_input[1:].strip().isdigit()):
        if user_input == "/clear":
            os.system("cls" if os.name == "nt" else "clear")
            return "handled"
        if user_input in ("/quit", "/exit", "/q"):
            _shutdown_session(env)
            return "exit"
        if head == "/display":
            ok, text = display_state.apply_command(user_input[len(head):])
            color = DIM if ok else YELLOW
            for line in text.splitlines():
                print(f"{color}{line}{RESET}")
            return "handled"
        if head == "/t":
            handle_transcript(user_input[2:].strip(), env.history)
            return "handled"
        if user_input[1:].strip().isdigit():
            handle_transcript(user_input[1:].strip(), env.history)
            return "handled"
        print(f"{YELLOW}  未知命令: {user_input}。输入 /help 查看帮助。{RESET}")
        return "handled"
    return ""


def _refresh_cli_projection(env: _CliEnv) -> None:
    """命令后刷新只读投影（/model /agent /reload /cd 等——Harness 公共面）。

    R4（2026-12-08）：除 caps/命令目录外，还需同步 **work_dir / toml /
    审批呈现器 / 补全器绑定**——`/cd`、`/workspace use` 换工作区、`/model`
    换模型后，CLI 不得继续用旧目录/旧能力的投影。turn 附件形式由
    `_run_user_turn` 的 turn 入口按当前模型能力实时解析。
    """
    control = getattr(env, "control", None)
    if control is None:
        return
    prev_key = (
        str(getattr(getattr(env, "startup", None), "provider", "") or ""),
        str(getattr(getattr(env, "startup", None), "model", "") or ""),
        str(getattr(env, "work_dir", "") or ""),
    )
    live_work_dir = str(getattr(control, "work_dir", "") or "")
    if live_work_dir:
        env.work_dir = live_work_dir
    try:
        env.startup = control.startup()
        env.caps = control.capabilities()
        # 补全/启动台命令目录 = 运行时只读投影（与命令分发同源）。
        from deeparche.product.cli.input_stack import CommandDirectory
        env.command_registry = CommandDirectory.from_capabilities(env.caps)
        env.context_window = int(
            getattr(env.startup, "context_window", 0) or 0)
    except Exception:                                          # noqa: BLE001
        pass
    new_key = (
        str(getattr(getattr(env, "startup", None), "provider", "") or ""),
        str(getattr(getattr(env, "startup", None), "model", "") or ""),
        str(getattr(env, "work_dir", "") or ""),
    )
    if new_key[2] != prev_key[2]:
        # 工作区切换：配置真源随工作区（媒体扩展/模型参数按新目录重解析）。
        # 加载器由入口注入（CLI 不新增 toml 读取实现/导入）。
        loader = getattr(env, "reload_toml_config", None)
        if callable(loader):
            try:
                env.toml_config = dict(loader(env.work_dir) or {})
            except Exception:                                  # noqa: BLE001
                pass
    # 审批呈现器与补全器绑定 live 工作区（/cd 后审批面板/路径补全同目录）。
    try:
        from deeparche.product.cli.approval_ui import _make_turn_confirm
        env.confirm_handler = _make_turn_confirm(control, env.work_dir)
    except Exception:                                          # noqa: BLE001
        pass
    completer = getattr(env, "completer", None)
    if completer is not None:
        try:
            completer.rebind(work_dir=env.work_dir)
        except Exception:                                      # noqa: BLE001
            pass


def _dispatch_business_command(env: _CliEnv, user_input: str) -> str | None:
    """业务命令分发（Harness CommandService 单源；返回 request_run）。"""
    try:
        outcome = env.control.command(
            user_input, emit=_cli_emit,
            confirm=_make_confirm(env.work_dir, env.control),
            select=_cli_select_adapter,
            render_history=_render_history_adapter(env))
    except KeyboardInterrupt:
        print(f"{YELLOW}  （命令已打断——可继续输入）{RESET}")
        return None
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  （命令执行失败："
              f"{type(exc).__name__}: {exc}）{RESET}")
        return None
    result = outcome.last_command_result
    if not outcome.ok and result is None:
        print(f"{YELLOW}  未知命令: {user_input}。输入 /help 查看帮助。{RESET}")
    elif result is not None and not result.ok and result.exit_code != 0:
        if result.status == "unknown_command" or result.code == "unknown_command":
            print(f"{YELLOW}  未知命令: {user_input}。输入 /help 查看帮助。{RESET}")
    # 展示开关回写（命令上下文是可变状态真源；/cost-display /verbose）。
    if getattr(outcome, "verbose", None) is not None:
        env.args.verbose = bool(outcome.verbose)
    if getattr(outcome, "cost_display", None) is not None:
        env.cost_display = bool(outcome.cost_display)
    _refresh_cli_projection(env)
    print_command_cost(env.control, user_input,
                       bool(getattr(env, "cost_display", True)),
                       context_window=env.context_window, ok=outcome.ok)
    if outcome.new_handle is not None:
        _rebind_cli_input_history(env)
    if outcome.request_run:
        return outcome.request_run
    return None


def _run_user_turn(env: _CliEnv, user_input: str, *,
                   user_ts: str | None = None,
                   source: str = "cli",
                   show_user_ts: bool = True) -> str:
    """用户文本回合（Harness turn.stream 单源）。

    `source`：`"cli"` = 用户输入；`"continuation"` = 续跑驱动的回合
    （运行时不把续跑回合当"用户活动"——否则来源会自我暂停）。
    `show_user_ts`：是否展示用户行时间（续跑/命令驱动文本不是用户手输，
    不复用提示符行）。
    """
    args = env.args
    executing = env.executing
    pasted_media = list(getattr(env, "_paste_parts", []) or [])
    # turn 媒体唯一入口：当前模型能力（control.capabilities().media）由
    # build_turn_media_parts 在**每个回合进入时**解析——不用启动快照/旧缓存。
    try:
        media_info = build_turn_media_parts(
            getattr(env, "control", None), args, paste_parts=pasted_media)
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  （附件解析失败：{type(exc).__name__}: "
              f"{exc}——本回合未发送）{RESET}")
        return "continue"
    if media_info.errors:
        for err in media_info.errors:
            print(f"{RED}[错误] {err}{RESET}")
        print(f"{YELLOW}  附件未附加（本回合未发送）{RESET}")
        return "continue"
    media_parts = list(media_info.parts)
    # 回合边界行（hot_reload/background 注入）：运行时经 emit 推送——CLI
    # 收集后在本回合收尾、下一回合输入前显示（不复制 loop/queue）。
    boundary_lines: list[tuple[str, str]] = []

    def _turn_emit(text: str, level: str = "info") -> None:
        boundary_lines.append((str(text), str(level)))

    def _turn_notice(text: str, level: str = "info") -> None:
        # 即时展示（R4b）：节奏提示 `⏱ …` 必须在 interval 睡眠**之前**可见
        # ——旧 CLI 在 `_maybe_continue` 里 sleep 前直接打印。
        _cli_emit(text, level)

    def _mark_executing() -> None:
        executing["flag"] = True
        if sys.platform == "win32":
            global _CONSOLE_MODE_WARNED
            if not _set_console_processed(True) and not _CONSOLE_MODE_WARNED:
                _CONSOLE_MODE_WARNED = True
                print(f"{DIM}  （控制台 Ctrl+C 事件模式不可用——"
                      f"Ctrl+C 将按按键语义处理：双击退出）{RESET}")

    stream = None
    try:
        _mark_executing()
        attempts = 0
        while True:
            try:
                stream = env.control.turn_stream(
                    user_input, media_parts=media_parts or None,
                    on_approval=env.confirm_handler, user_ts=user_ts,
                    emit=_turn_emit, notice=_turn_notice, source=source)
                break
            except Exception as exc:                           # noqa: BLE001
                details = getattr(exc, "details", None) or {}
                if (getattr(exc, "code", "") == "turn_busy"
                        and details.get("state") == "retiring"):
                    if attempts < 2:
                        attempts += 1
                        print(f"{YELLOW}  ⌛ 取消收尾中（输入已保留，"
                              f"等待收尾完成后自动重试提交）…{RESET}")
                        while True:
                            if executing.get("force_exit"):
                                break
                            if env.control.wait_turn_settled(timeout=0.25):
                                break
                        if executing.get("force_exit"):
                            _shutdown_session(env, force=True)
                            return "exit"
                        executing["cancel_sent"] = False
                        continue
                    print(f"{YELLOW}  ⌛ 取消收尾中（等待仍未完成；"
                          f"输入已保留，请稍后重试或再按 Ctrl+C "
                          f"强制退出）{RESET}")
                    return "continue"
                raise
        if show_user_ts:
            print_user_timestamp(stream)
        # 2026-12-12 PLAN-000430：user_ts 在顶部分隔线**外**（live==history）。
        _print_separator()
        meta = consume_turn(
            stream, user_input, verbose=bool(args.verbose),
            history=env.history, display_mode=display_state.DISPLAY_MODE,
            work_dir=env.work_dir)
    except KeyboardInterrupt:
        try:
            env.control.cancel()
        except Exception:                                      # noqa: BLE001
            pass
        if executing.get("force_exit"):
            _shutdown_session(env, force=True)
            return "exit"
        print(f"{YELLOW}  （本轮已打断——取消收尾中，可继续对话）{RESET}")
        return "continue"
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  （本轮异常终止："
              f"{type(exc).__name__}: {exc}——中间产物已保留；"
              f"可继续对话，或用 /sessions revert 回退）{RESET}")
        return "continue"
    finally:
        if sys.platform == "win32":
            _set_console_processed(False)
        executing["flag"] = False
        executing["cancel_sent"] = False
        for _line, _level in boundary_lines:
            _cli_emit(_line, _level)

    if executing.get("force_exit"):
        _shutdown_session(env, force=True)
        return "exit"
    if meta.get("cancelled"):
        if bool(getattr(stream, "retiring", False)):
            print(f"{DIM}  （本轮已取消——取消收尾中…可继续输入，"
                  f"收尾完成后新输入自动受理；思考与工具产物已保留，"
                  f"resume 后可见）{RESET}")
        else:
            print(f"{DIM}  （本轮已取消——思考与工具产物已保留，"
                  f"resume 后可见）{RESET}")
        return "continue"
    if meta.get("error"):
        print(f"{YELLOW}  （本轮因错误终止：{meta['error']}——中间产物已保留；"
              f"可直接继续对话，或用 /sessions revert 回退、"
              f"/sessions resume 重载）{RESET}")
        return "continue"

    # 2026-12-12 PLAN-000430：完成行由 consume_turn 的共享 footer 打印
    # （含 separator）——repl 不再重复打印，也不再显示无 durable 来源的
    # `| stream`。

    if getattr(env, "cost_display", True):
        print_cost_text(env.control.cost_summary(
            context_window=env.context_window))
    return "continue"


def _prompt_history_entries(api: Any) -> list[str]:
    """API 读取输入历史（失败可见 → 空历史；不静默迁移/修复）。"""
    if api is None:
        return []
    try:
        return list(api.input_history())
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 输入历史不可用（使用空历史）："
              f"{type(exc).__name__}: {exc}{RESET}")
        return []


def _build_prompt_history(api: Any) -> Any:
    """API 历史 → prompt_toolkit InMemoryHistory（唯一 CLI 适配点）。"""
    from prompt_toolkit.history import InMemoryHistory
    return InMemoryHistory(_prompt_history_entries(api))


def _replace_prompt_history(env: "_CliEnv", memory_history: Any) -> None:
    if not HAS_PROMPT_TOOLKIT:
        return
    session = getattr(env, "prompt_session", None)
    if session is None:
        return
    try:
        session.history = memory_history
        buffer = getattr(session, "default_buffer", None)
        if buffer is not None:
            buffer.history = memory_history
            buffer.reset()
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 输入历史切换失败："
              f"{type(exc).__name__}: {exc}{RESET}")


class _HarnessInputHistory:
    """Harness 输入历史 API 的 CLI 形状（prompt_toolkit 适配）。"""

    def __init__(self, control: Any) -> None:
        self._control = control

    def input_history(self) -> list[str]:
        return list(self._control.input_history_list().items)

    def record_input_history(self, text: str) -> None:
        self._control.input_history_record(text)


def _rebind_cli_input_history(env: "_CliEnv") -> None:
    """按当前活动句柄重建 CLI 输入历史（启动与命令切换共用）。

    E4（2026-12-09）：只走 `harness.input_history`（当前 runtime/work_dir）；
    不再有 `InputHistoryAPI(work_dir)` 旁路回退（无活动句柄 ⇒ 无历史）。
    """
    control = getattr(env, "control", None)
    env.input_history = _HarnessInputHistory(control) if control else None
    if HAS_PROMPT_TOOLKIT and getattr(env, "prompt_session", None) is not None:
        _replace_prompt_history(env, _build_prompt_history(env.input_history))


def _record_cli_input(env: "_CliEnv", text: str) -> None:
    api = getattr(env, "input_history", None)
    if api is None:
        return
    try:
        api.record_input_history(text)
    except Exception as exc:                                   # noqa: BLE001
        print(f"{YELLOW}  ⚠ 输入历史保存失败："
              f"{type(exc).__name__}: {exc}{RESET}")


def _setup_prompt_stack(env: _CliEnv):
    """输入栈准备（提示符会话/补全/历史；失败降级基础 input）。"""
    paste_attachments: list[dict] = []
    known_paste_paths: set[str] = set()
    prompt_session = None
    completer = None
    if HAS_PROMPT_TOOLKIT:
        try:
            prompt_history = _build_prompt_history(
                getattr(env, "input_history", None))

            def _agents_getter() -> list:
                return _agent_options_from_harness(
                    getattr(env, "control", None),
                    str(getattr(env, "work_dir", "") or ""),
                    getattr(env, "toml_config", {}))

            def _efforts_getter() -> tuple:
                caps = getattr(env, "caps", None)
                efforts = tuple(
                    getattr(getattr(caps, "model_efforts", None),
                            "efforts", ()) or ())
                return efforts or tuple(THINKING_EFFORTS)

            def _skill_getter() -> list:
                caps = getattr(env, "caps", None)
                return [(s.name, s.description)
                        for s in (getattr(caps, "skills", ()) or ())]

            def _approval_ids_getter() -> list:
                control = getattr(env, "control", None)
                if control is None:
                    return []
                try:
                    return [
                        {"id": row.get("request_id", ""),
                         "tool": row.get("tool_name", ""),
                         "requester": row.get("requester", "")}
                        for row in control.iter_approvals()]
                except Exception:                              # noqa: BLE001
                    return []

            def _feishu_target_choices_fallback() -> list:
                try:
                    tools = (env.toml_config or {}).get("tools") or {}
                    feishu = tools.get("feishu_notify") or {}
                    targets = feishu.get("targets") or {}
                except Exception:                              # noqa: BLE001
                    return []
                return [str(name) for name, table in targets.items()
                        if isinstance(table, dict)
                        and table.get("enabled", True) is not False]

            def _feishu_target_choices() -> list:
                return feishu_target_name_projection(
                    str(getattr(env, "work_dir", "") or ""),
                    _feishu_target_choices_fallback)()

            _work_dir = str(getattr(env, "work_dir", "") or "")
            completer = DeepArcheCompleter(
                _SessionListAdapter(getattr(env, "control", None)),
                getattr(env, "providers_map", {}) or {},
                lambda: str(getattr(getattr(env, "startup", None),
                                    "provider", "") or ""),
                checkpoint_getter=lambda: {},
                work_dir=_work_dir,
                efforts_getter=_efforts_getter,
                agents_getter=_agents_getter,
                approval_ids_getter=_approval_ids_getter,
                skill_names_getter=_skill_getter,
                transcript_getter=lambda: [
                    (str(e.entry_id), e.entry_type)
                    for e in ((env.history.get_all()
                               if getattr(env, "history", None) else [])
                              or [])],
                event_ids_getter=lambda: _event_ids_getter(env),
                config_getter=lambda kind="deeparche": _config_completion_data(
                    env, kind),
                registry_getter=lambda: getattr(env, "command_registry", None),
                # 方案 B：业务命令参数/子命令候选 = Harness 最终结果
                # （唯一 resolver）；命令名/本地命令/路径补全仍走本地。
                candidates_getter=lambda text, cursor: _runtime_candidates(
                    env, text, cursor),
            )
            kb = _build_prompt_keybindings(paste_attachments, known_paste_paths)
            prompt_session = PromptSession(
                history=prompt_history,
                multiline=True,
                key_bindings=kb,
            )
        except Exception as _pt_exc:                           # noqa: BLE001
            print(f"{YELLOW}  ⚠ 增强输入不可用（降级基础 input）："
                  f"prompt_toolkit 会话构造失败: {_pt_exc}{RESET}")
            completer = None

    env.prompt_session = prompt_session
    env.completer = completer
    return paste_attachments, known_paste_paths


def _setup_prompt_stack_attachments(env: _CliEnv):
    """粘贴容器桥接（_setup_prompt_stack 构建的容器供 repl 使用）。"""
    if not hasattr(env, "_paste_attachments"):
        att, known = _setup_prompt_stack(env)
        object.__setattr__(env, "_paste_attachments", att)
        object.__setattr__(env, "_known_paste_paths", known)
    return env._paste_attachments, env._known_paste_paths


_CONSOLE_HANDLER_REFS: list = []
_CONSOLE_CTRL_INSTALLED = False
_CONSOLE_MODE_WARNED = False


def _make_sigint_handler(executing: dict, get_control):
    """构造 SIGINT 处理器（执行中第一按取消 / 第二按强退）。"""

    def _sigint_handler(sig, frame):
        if executing["flag"]:
            control = get_control()
            if executing.get("cancel_sent"):
                import signal as _sig
                _sig.signal(_sig.SIGINT, _sig.default_int_handler)
                os.kill(os.getpid(), _sig.SIGINT)
            else:
                executing["cancel_sent"] = True
                try:
                    if control is not None:
                        control.cancel()
                except Exception:                              # noqa: BLE001
                    pass
                print(f"\n{YELLOW}  ⌛ 已取消（取消收尾中…可继续输入；"
                      f"再按 Ctrl+C 强制退出）{RESET}")
        else:
            import signal as _sig
            _sig.signal(_sig.SIGINT, _sig.default_int_handler)
            os.kill(os.getpid(), _sig.SIGINT)

    return _sigint_handler


def _install_interrupt_handlers(executing: dict, get_control) -> None:
    """SIGINT/console Ctrl 处理器安装（执行窗口内取消当前回合）。"""
    _sigint_handler = _make_sigint_handler(executing, get_control)
    if sys.stdin.isatty():
        if sys.platform == "win32":
            import ctypes
            _K32 = ctypes.windll.kernel32

            def _win_ctrl(ctrl_type: int) -> int:
                if ctrl_type == 0:
                    if executing["flag"]:
                        control = get_control()
                        if not executing.get("cancel_sent"):
                            executing["cancel_sent"] = True
                            try:
                                if control is not None:
                                    control.cancel()
                            except Exception:                  # noqa: BLE001
                                pass
                            sys.stdout.write(
                                f"\n{YELLOW}  ⌛ 已取消（取消收尾中…"
                                f"可继续输入；再按 Ctrl+C 强制退出）"
                                f"{RESET}\n")
                            sys.stdout.flush()
                            return True
                        try:
                            executing["force_exit"] = True
                            _reset_console_mode()
                            ctypes.pythonapi.PyErr_SetInterrupt()
                        except Exception:                      # noqa: BLE001
                            return False
                        return True
                    return False
                return False

            global _CONSOLE_CTRL_INSTALLED
            if _CONSOLE_CTRL_INSTALLED:
                return
            _CTRL_FUNC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulong)
            _win_ctrl_handler = _CTRL_FUNC(_win_ctrl)
            _CONSOLE_HANDLER_REFS.append(_win_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_ctrl_handler, True)
            _CONSOLE_CTRL_INSTALLED = True
        else:
            import signal as _sig
            _sig.signal(_sig.SIGINT, _sigint_handler)


def _cli_select_adapter(title: str, options) -> str | None:
    """api 选择器适配（(value, title, footer) → CLI 网格选择器）。"""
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


def _cli_render_history_adapter(env: _CliEnv) -> Callable[..., None]:
    def _render(messages: list[dict],
                cost_rows: list[str] | None = None) -> None:
        _render_history(
            messages,
            DisplayRenderer(verbose=env.args.verbose, history=env.history,
                            record_history=False,
                            display_mode=display_state.DISPLAY_MODE),
            cost_rows)

    return _render


_render_history_adapter = _cli_render_history_adapter


def _make_confirm(work_dir: str, control: Any = None) -> Any:
    """命令确认注入（命令 handler 的 confirm 实参只由本函数产出）。"""
    from deeparche.product.cli.approval_ui import _confirm_yn

    service = getattr(control, "service", None) if control is not None else None

    def _confirm(prompt: str, command: str = "", cmd_args: str = "") -> bool:
        return _confirm_yn(prompt, work_dir=work_dir, command=command,
                           args=cmd_args, service=service)

    return _confirm
