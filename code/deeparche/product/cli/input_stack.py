"""
CLI 输入栈（B3 2026-09-12——自 cli/main.py 拆出）。

职责：命令补全器、多行输入键绑定（Shift/Ctrl+Enter、粘贴）、终端模式卫生
（raw 模式复位/ENABLE_PROCESSED_INPUT/CSI-u 序列注册）。纯展示输入侧。
"""

from __future__ import annotations

import os
import time
from dataclasses import replace
from typing import Any

from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from deeparche.core.command_grammar import quote_token, tokenize
from deeparche.llm.adapter import THINKING_EFFORTS
from deeparche.product.cli import display_state
from deeparche.product.cli.colors import DIM, RESET
from deeparche.product.cli.commands import LOCAL_COMMANDS, LOCAL_SPECS
from deeparche.product.cli.display_state import DISPLAY_MODES
from deeparche.product.cli.media import _detect_clipboard_image
from deeparche.product.orch.command_completion import (
    COMPLETION_EXTENSION_KEY, config_completion_kind, resolve_completion,
)
from deeparche.product.orch.completion_view import (
    CompletionView,
    visible_event_rows,
)


def _all_command_names(registry: Any) -> list[str]:
    """全部命令清单（单源：运行时命令目录投影 + LOCAL_COMMANDS）。

    2026-09-14（banner 与 /help 同源）：取传入的运行时命令目录
    （harness `CapabilitiesInfo.commands` 的 `CommandDirectory` 投影）与
    LOCAL 的并集——启动横幅清单与 /help 完全一致。

    2026-12-09 E4：`registry=None` 时**不再自建 ToolRegistry/
    register_commands**（删旁路注册表）；None 只表示"当前无运行时命令目录"，
    清单仅含 LOCAL，不复制业务命令源。
    """
    names = registry.command_names() if registry is not None else ()
    return sorted(set(LOCAL_COMMANDS) | set(names))


class CommandDirectory:
    """运行时命令目录的**只读投影**（启动台/补全单源）。

    数据来自 harness `CapabilitiesInfo.commands`（`CommandInfo.name/help/
    grammar`），即 `ProductRuntime.tools`（scoped registry）的命令面投影。
    本类**只有读**：`command_names` / `list_commands` / `find_command`；
    没有注册、没有执行、没有 parser——执行仍只走 Harness CommandService。
    """

    __slots__ = ("_rows", "_by_name")

    def __init__(self, rows: Any = ()) -> None:
        items = []
        by_name = {}
        for row in (rows or ()):
            name = str(getattr(row, "name", "") or "")
            if not name:
                continue
            spec = _DirectoryCommand(
                name=name,
                help=str(getattr(row, "help", "") or ""),
                grammar=getattr(row, "grammar", None))
            items.append(spec)
            by_name[name] = spec
        self._rows = tuple(sorted(items, key=lambda c: c.name))
        self._by_name = by_name

    @classmethod
    def from_capabilities(cls, caps: Any) -> "CommandDirectory":
        """从 harness 能力投影取命令目录（`caps.commands` 缺失 = 空目录）。"""
        return cls(getattr(caps, "commands", ()) or ())

    def command_names(self) -> list[str]:
        return [spec.name for spec in self._rows]

    def list_commands(self) -> list:
        return list(self._rows)

    def find_command(self, text: str) -> Any:
        name = text.split()[0].lower() if text.split() else text
        return self._by_name.get(name)

    def empty(self) -> bool:
        return not self._rows


class _DirectoryCommand:
    """命令目录视图的单条记录（name/help/grammar——无 handler）。"""

    __slots__ = ("name", "help", "grammar")

    def __init__(self, *, name: str, help: str, grammar: Any) -> None:
        self.name = name
        self.help = help
        self.grammar = grammar

def _feishu_subcommand(text: str) -> str:
    """从 `/feishu <sub> ...` 提取首个子命令（候选只读数据）。"""
    tokens = str(text or "").lstrip().split()
    if len(tokens) >= 2 and tokens[0].lower() == "/feishu":
        return tokens[1].lower()
    return ""


def _display_mode_active(context: Any, command: str, source: str,
                         text: str = "") -> tuple[str, ...]:
    """CLI 本地 `/display` 的 active provider（命令自有；只读展示层状态）。

    当前值必须按 `display_state` 模块属性读取——`set_display_mode` 改的是
    模块全局，导入期副本会过期。只认 `display_modes` 源：其他命令没有本
    扩展 ⇒ 不会误标（`display_modes` 源可能被别的命令复用）。
    """
    if str(source or "") != "display_modes":
        return ()
    value = str(getattr(display_state, "DISPLAY_MODE", "") or "")
    return (value,) if value else ()


def _local_specs_with_active() -> tuple:
    """LOCAL_SPECS + 本地命令自有 extensions（`/display` 当前模式）。

    extensions 与业务命令同一契约（固定产品命名空间）；本地命令是 CLI
    展示层持有，故在展示层装配（core 不解释）。
    """
    specs = []
    for spec in LOCAL_SPECS.values():
        if spec.name == "/display" and spec.extensions is None:
            spec = replace(spec, extensions={
                COMPLETION_EXTENSION_KEY: {"active": _display_mode_active}})
        specs.append(spec)
    return tuple(specs)


class DeepArcheCompleter(Completer):
    """组合补全器：命令名 + **grammar resolver** 的统一入口。

    命令名/子命令/flag/位置参数/free_text 均由 `core.command_grammar` 描述，
    产品层 `resolve_completion` 解析；本类只注入只读数据并转换 Completion，
    不再按命令名写 `elif text.startswith("/xxx ")` 分支。
    """

    # 会话列表缓存有效期（秒——2026-09-14 P5）：complete_while_typing 下
    # 每次按键都触发 get_completions——1s 内复用最近一次 list_sessions
    # （磁盘扫描）结果，过期后重新读取
    _SESSION_CACHE_TTL = 1.0

    #: 路径补全候选上限（只列目录；2026-12-14 由 50 提升到 500）。
    _PATH_ROW_LIMIT = 500

    def __init__(self, session_mgr, providers, get_current_id, *,
                 checkpoint_getter=None, work_dir=".", efforts=None, efforts_getter=None,
                 agents_getter=None,
                 subagent_getter=None,
                 mcp_servers_getter=None,
                 workspaces_getter=None,
                 approval_ids_getter=None,
                 skill_names_getter=None,
                 transcript_getter=None,
                 todo_getter=None,
                 feishu_targets_getter=None,
                 persistent_ids_getter=None,
                 config_getter=None,
                 cleanup_ops_getter=None,
                 event_ids_getter=None,
                 registry_getter=None,
                 candidates_getter=None) -> None:
        self._session_mgr = session_mgr
        self._providers = providers  # 注册表 dict 引用（切换后自动最新）
        self._get_current_id = get_current_id
        self._checkpoint_getter = checkpoint_getter or (lambda: {})
        self._work_dir = work_dir
        self._efforts = tuple(efforts or THINKING_EFFORTS)
        # 动态档位获取（当前模型的模型级列表；切换模型后自动更新）
        self._efforts_getter = efforts_getter
        # 智能体预设名（/agent 参数补全；动态获取——命令边界刷新后生效）
        self._agents_getter = agents_getter or (lambda: [])
        # 活跃后台任务（/subagent-cancel 参数补全；动态获取）
        self._subagent_getter = subagent_getter or (lambda: [])
        # MCP 服务器名（`/mcp restart <名称>` 的**第二位**候选；动态获取）
        self._mcp_servers_getter = mcp_servers_getter or (lambda: [])
        # 已登记工作区（`/workspace` 的**第二位**候选；装配方注入
        # `workspaces.entries_for(work_dir)`——展示层不自行发现工作区路径）
        self._workspaces_getter = workspaces_getter or (lambda: [])
        # 待批审批 id（`/decide <id>` 与 `/pending <id>` 位 0；动态获取）
        self._approval_ids_getter = approval_ids_getter or (lambda: [])
        # 已发现技能名（`/skills show <名称>` 位 1；动态获取）
        self._skill_names_getter = skill_names_getter or (lambda: [])
        # 输出转录条目（`/t <N>` 位 0；动态获取——数据来自 OutputHistory）
        self._transcript_getter = transcript_getter or (lambda: [])
        # /todo 任务 id 候选（只读投影——不读写业务状态）
        self._todo_getter = todo_getter or self._todo_items
        # /feishu 已有 target 名称候选（只读配置投影——不写业务状态）
        self._feishu_targets_getter = feishu_targets_getter or (lambda: [])
        # /persistent show/set/remove 的 id（只读当前 context 投影）
        self._persistent_ids_getter = persistent_ids_getter or (lambda: [])
        # /config keys/sections/backups（调用方读只读配置投影；CLI 不扫盘）
        self._config_getter = config_getter or (lambda _kind="deeparche": {})
        # /cleanup restore 的 op-id（只读清理计划投影）
        self._cleanup_ops_getter = cleanup_ops_getter or (lambda: [])
        # /sessions fork|revert event 的 event_id（只读当前 loop/context 投影）
        self._event_ids_getter = event_ids_getter or (lambda: [])
        # 命令注册表（**语法/源声明的唯一处**）——装配期经可变容器延迟取
        self._registry_getter = registry_getter
        # 业务命令参数/子命令候选的 Harness 最终结果（方案 B——唯一数据面；
        # None = 离线/测试/无活动句柄 ⇒ 回退本地 resolver）
        self._candidates_getter = candidates_getter
        # /sessions resume 会话列表 TTL 缓存（2026-09-14 P5）：(时戳, 结果列表)
        self._sessions_cache: tuple[float, list] | None = None

    def rebind(self, *, session_mgr=None, providers=None,
               work_dir: str | None = None) -> None:
        """重装配后刷新有状态捕获（不替换 completer 对象本身）。

        `_repl_loop` 持有本实例；`/cd` `/workspace use` 后 env 换新，但
        completer 的 session_mgr/providers/work_dir 是捕获字段 ⇒ 必须显式
        rebind。数据 getter 多为 live lambda，这里不重建它们；只清会话 TTL
        缓存与命令名缓存。feishu 投影在 repl 中按 live work_dir 构造。
        """
        if session_mgr is not None:
            self._session_mgr = session_mgr
        if providers is not None:
            self._providers = providers
        if work_dir is not None:
            self._work_dir = work_dir
        self._sessions_cache = None

    # ------------------------------------------------------------------
    # 注册表 / 候选源
    # ------------------------------------------------------------------

    def _registry(self):
        return self._registry_getter() if self._registry_getter else None

    def _todo_items(self) -> list:
        """从当前注册表的 todo 只读投影取 ID 候选（不在 CLI 读写业务）。"""
        from deeparche.builtin.todo_tool import todo_snapshot
        try:
            reg = self._registry()
        except Exception:  # noqa: BLE001
            return []
        return todo_snapshot(reg) if reg is not None else []

    def _path_rows(self, text: str) -> list[tuple[str, str, str]]:
        """路径候选（只读；`/cd`、`/workspace add` 共用）。

        同时接受 `/` 与 `\\`；按光标前最后一个 token 的路径前缀列**目录**。
        不改命令命名空间，不把路径候选混入非路径参数。
        """
        from deeparche.core.command_grammar import tokenize

        tokens = tokenize(text)
        raw = tokens[-1].value if tokens else ""
        if raw in ("", ".", "./", ".\\"):
            base, disp, leaf = self._work_dir or ".", "", ""
        else:
            # 驱动器根（E: / E:\ / E:/）单独处理
            if len(raw) == 2 and raw[1] == ":":
                sep = "\\" if "\\" in raw else "/"
                base, disp, leaf = raw + sep, raw + sep, ""
            else:
                cut = max(raw.rfind("/"), raw.rfind("\\"))
                if cut >= 0:
                    sep = raw[cut]
                    base, disp = raw[:cut + 1], raw[:cut + 1]
                    leaf = raw[cut + 1:]
                else:
                    base, disp, leaf = self._work_dir or ".", "", raw
        if not base:
            base, disp = os.sep, os.sep
        sep = "\\" if "\\" in raw and "/" not in raw else "/"
        try:
            entries = sorted(os.scandir(base), key=lambda e: e.name.lower())
        except OSError:
            return []
        rows: list[tuple[str, str, str]] = []
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            name = entry.name
            if leaf and not name.lower().startswith(leaf.lower()):
                continue
            value = f"{disp}{name}{sep}"
            rows.append((value, f"{name}{sep}", "目录"))
            if len(rows) >= self._PATH_ROW_LIMIT:
                break
        return rows

    def _arg_data(self, source: str, text: str = "") -> dict:
        """按源注入**仅需的**数据（避免每键触发无关 getter / 扫盘）。"""
        if source == "paths":
            return {"path_rows": self._path_rows(text)}
        if source == "sessions":
            return {"sessions": self._list_sessions_cached()}
        if source in ("models", "providers"):
            return {"providers": self._providers,
                    "active_provider": self._get_current_id()}
        if source == "agents":
            return {"agents": list(self._agents_getter() or [])}
        if source == "thinking_args":
            return {"efforts": list(self._efforts_getter()
                                    if self._efforts_getter else self._efforts)}
        if source in ("checkpoints", "checkpoint_labels", "revert_undo"):
            return {"checkpoint": self._checkpoint_getter() or {}}
        if source == "event_ids":
            return {"event_ids": self._safe(self._event_ids_getter)}
        if source == "subagent_tasks":
            return {"subagent_tasks": list(self._subagent_getter() or [])}
        if source == "display_modes":
            return {"display_modes": list(DISPLAY_MODES)}
        if source == "mcp_servers":
            return {"mcp_servers": self._safe(self._mcp_servers_getter)}
        if source == "workspaces":
            return {"workspaces": self._safe(self._workspaces_getter)}
        # ── 子菜单补齐（2026-10-17）────────────────────────────────────────
        if source == "command_names":
            # `/help <命令>`：注册表 + CLI 本地命令（与 /help 展示同一清单）。
            reg = self._registry()
            rows = [
                (n, str(getattr(reg.find_command(n), "help", "") or ""))
                for n in sorted(reg.command_names())
            ]
            rows += [(n, LOCAL_COMMANDS[n]) for n in sorted(LOCAL_COMMANDS)
                     if n not in reg.command_names()]
            return {"command_names": rows}
        if source == "approval_ids":
            return {"approval_ids": self._safe(self._approval_ids_getter)}
        if source == "skill_names":
            return {"skill_names": self._safe(self._skill_names_getter)}
        if source == "transcript_args":
            return {"transcript_entries": self._safe(self._transcript_getter)}
        if source == "todo_ids":
            return {"todo_items": self._safe(self._todo_getter)}
        if source in ("feishu_arg1", "feishu_arg2"):
            return {"feishu_subcommand": _feishu_subcommand(text),
                    "feishu_target_names": self._safe(
                        self._feishu_targets_getter)}
        if source == "feishu_targets":
            return {"feishu_target_names": self._safe(
                self._feishu_targets_getter)}
        if source == "feishu_kinds":
            return {}                       # 固定词表
        if source == "persistent_ids":
            return {"persistent_ids": self._safe(self._persistent_ids_getter)}
        if source == "cleanup_ops":
            return {"cleanup_ops": self._safe(self._cleanup_ops_getter)}
        if source in ("config_keys", "config_sections", "config_backups"):
            # `--file` 目标按 token/grammar 解析（不是子串）。
            kind = config_completion_kind(text, self._registry())
            data = self._config_getter(kind) or {}
            return {source: data.get(source, [])}
        if source == "package_refs":
            reg = self._registry()
            catalog = getattr(reg, "_dach_package_catalog", None)
            try:
                rows = catalog.snapshot() if catalog is not None else []
            except Exception:  # noqa: BLE001
                rows = []
            return {"package_refs": [
                str(r.get("package_ref")) for r in rows
                if isinstance(r, dict) and r.get("package_ref")]}
        return {}                            # 固定词表源（approval/sandbox/…）

    @staticmethod
    def _safe(getter) -> list:
        """候选面数据获取（异常 ⇒ 空列表——**候选不阻断输入**，与 `sessions` 源同语义）。"""
        try:
            return list(getter() or [])
        except Exception:                                            # noqa: BLE001
            return []

    def _list_sessions_cached(self) -> list:
        """会话列表读取（带 1.0s TTL 缓存——2026-09-14 P5）。

        为什么：/sessions resume 补全在 complete_while_typing 下按键级高频触发，
        此前每次直调 list_sessions() 重扫会话目录（磁盘 IO + 逐文件
        meta）——输入即时性受会话数量影响。TTL 内复用缓存；读取异常
        直接上抛且**不缓存**——下次调用回退实时读取重试，不掩盖错误。
        CLI 真实装配下 `_session_mgr` 为分页适配器（`session.list` cursor
        显式逐页读取，默认 50 有界），本缓存只缓存其完整结果。
        """
        now = time.monotonic()
        try:
            cached = self._sessions_cache
            if cached is not None and now - cached[0] < self._SESSION_CACHE_TTL:
                return cached[1]
        except Exception:
            # 缓存状态异常（理论不可达）——丢弃，回退实时读取
            self._sessions_cache = None
        sessions = self._session_mgr.list_sessions()  # 异常不缓存
        self._sessions_cache = (now, sessions)
        return sessions

    def _yield(self, prefix: str, value: str, display: str = "", meta: str = ""):
        """统一的补全项产出（过滤 + 光标回退）。"""
        if prefix and prefix.lower() not in value.lower():
            return
        yield Completion(
            value,
            start_position=-len(prefix),
            display=display or value,
            display_meta=meta,
        )

    #: CLI 本地解析保持的候选源（Harness 候选面不含这些展示层数据）：
    #: - paths：目录扫描由 CLI `_path_rows` 提供；
    #: - command_names：`/help <命令>` 需包含 CLI 本地命令（LOCAL_SPECS）。
    _LOCAL_ONLY_SOURCES = frozenset({"paths", "command_names"})

    def _uses_local_only_source(self, text: str, cursor: int) -> bool:
        """当前补全位是否落在 CLI 本地数据源（`paths`/`command_names`）。

        这些位不路由到 Harness：路径扫描与 CLI 本地命令清单只在展示层
        维护（Harness 候选面不含它们）。这里只跑 resolver 的**源判定**
        （数据为空），不产出候选；异常按非本地源处理（交给 Harness 或本地回退）。
        """
        seen: set[str] = set()

        def _record(source: str, _text: str) -> dict:
            seen.add(str(source or ""))
            return {}

        try:
            resolve_completion(
                text, cursor, self._registry(),
                CompletionView(data_for=_record),
                extra_commands=_local_specs_with_active())
        except Exception:  # noqa: BLE001
            return False
        return bool(seen & self._LOCAL_ONLY_SOURCES)

    def _harness_candidates(self, text: str, cursor: int) -> dict | None:
        """业务命令参数/子命令的 Harness 最终候选（方案 B）。

        - 命令名补全（单 token）、CLI 本地命令、CLI 路径/命令名补全仍走
          本地 resolver；
        - 其余 `/命令 <args>` 统一消费 `CliControl.candidates`（唯一 resolver
          在 Harness）；
        - getter 缺失/异常/无活动句柄 ⇒ None（调用方回退本地 resolver）。
        """
        getter = self._candidates_getter
        if getter is None:
            return None
        raw = str(text or "")
        if not raw.lstrip().startswith("/"):
            return None
        try:
            tokens = tokenize(raw, cursor=cursor)
        except Exception:  # noqa: BLE001
            return None
        if len(tokens) < 2 or tokens[0].value in LOCAL_COMMANDS:
            return None
        if self._uses_local_only_source(raw, cursor):
            return None
        try:
            payload = getter(raw, cursor)
        except Exception:  # noqa: BLE001
            return None
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _harness_completions(payload: dict, text: str, cursor: int):
        """API 候选行 → prompt_toolkit Completion（值已由 API 加引号）。"""
        mode = str(payload.get("mode") or "")
        prefix = str(payload.get("prefix") or "")
        try:
            token_start = int(payload.get("token_start") or 0)
            token_end = int(payload.get("token_end") or 0)
        except (TypeError, ValueError):
            token_start = token_end = 0
        raw_prefix = str(payload.get("raw_prefix") or "")
        if mode == "args":
            # API span 已覆盖完整 raw token（含中间光标/引号）；直接使用。
            if token_end > token_start:
                start_position = -(token_end - token_start)
            else:
                start_position = -len(raw_prefix)
        else:
            start_position = -len(prefix)
        for row in (payload.get("candidates") or []):
            if not isinstance(row, dict):
                continue
            value = str(row.get("value") or "")
            if not value:
                continue
            label = str(row.get("label") or "")
            detail = str(row.get("detail") or "")
            meta = detail
            if row.get("active") is True:
                meta = f"* {detail}" if detail else "*"
            yield Completion(
                value,
                start_position=start_position,
                display=label or value,
                display_meta=meta,
            )

    def get_completions(self, document: Document, complete_event):
        """**唯一 resolver**：grammar → 当前节点 → view 数据 → Completion。

        业务命令参数/子命令经 Harness `candidates` 取最终结果（方案 B）；
        命令名/本地命令/路径与命令名清单补全仍走本地 `resolve_completion`。
        Harness getter 缺失/不可用（None）时回退本地 resolver——不静默换
        第二数据源。
        """
        harness = self._harness_candidates(
            document.text, document.cursor_position)
        if harness is not None:
            yield from self._harness_completions(
                harness, document.text, document.cursor_position)
            _ = complete_event
            return
        view = CompletionView(data_for=self._arg_data)
        result = resolve_completion(
            document.text, document.cursor_position, self._registry(), view,
            extra_commands=_local_specs_with_active())
        active_values = set(result.active)
        for value, label, footer in result.rows:
            # 替换**整个 raw token**（含已输入的 opening quote）——否则
            # `/workspace use "C:` 会插成 `""C:\A B"`。空 token 时为 0。
            if result.mode == "args":
                if result.token_end > result.token_start:
                    start_position = -(result.token_end - result.token_start)
                else:
                    start_position = -len(result.raw_prefix)
            else:
                start_position = -len(result.prefix)
            # active 只进 display_meta："* detail"/"*"；值/标签/插入文本不变。
            meta = footer
            if value in active_values:
                meta = f"* {footer}" if footer else "*"
            yield Completion(quote_token(value), start_position=start_position,
                             display=label or value, display_meta=meta)
        _ = complete_event


def _ensure_csi_u_sequences() -> None:
    """注册 WT 修饰键序列（2026-08-17——Shift+Enter 换行修复）。

    背景（版本定位 760acb8 + 机制核实）：prompt_toolkit 3.0.53 **不识别**
    Windows Terminal 的 CSI-u 修饰键序列——Shift+Enter（ESC[13;2u）/
    Ctrl+Enter（ESC[13;5u）被逐字解析为 escape+[1 3 ; 2 u 七个键——
    escape 挂起等待后续键（KeyProcessor 层）造成**死锁/乱码**（用户实测：
    "回答一次后 Shift+Enter 终端死锁、输入变成 ^J"——^J 即被缓冲的 LF
    最终字面处理）。修复：注册到 ANSI_SEQUENCES（prompt_toolkit 官方
    支持的自定义序列机制——值限单字符/Keys 成员——KeyPress 断言）→
    单字符哨兵键（'\x0e'=Shift+Enter、'\x0f'=Ctrl+Enter——单字节直通
    不经 ANSI_SEQUENCES 查表，与 c-n/c-o 等控制键不冲突——已实测）。
    幂等：重复调用不覆盖（解析器字典全局共享）。
    """
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES

    if "\x1b[13;2u" not in ANSI_SEQUENCES:
        ANSI_SEQUENCES["\x1b[13;2u"] = "\x0e"  # Shift+Enter
    if "\x1b[13;5u" not in ANSI_SEQUENCES:
        ANSI_SEQUENCES["\x1b[13;5u"] = "\x0f"

def _build_prompt_keybindings(paste_attachments, known_paste_paths) -> "KeyBindings":
    """多行输入键绑定（2026-08-17 提取为可测函数——Shift+Enter 换行修复）。

    绑定（prompt_toolkit 键空间——实测核实）：
    - enter（c-m/CR）→ 提交（validate_and_handle）
    - c-j（LF）→ **提交**（2026-08-17 第二轮修正：WSL/VS Code 终端 Enter
      发送 LF——默认 basic bindings 归一 c-j→enter 提交——自定义 kb 替换
      默认后必须显式补回——否则 LF 终端回车无绑定被吞（用户实测"所有
      输入都被吞没"）；第一轮曾把 c-j 绑成换行（破坏提交）——已纠正）
    - shift-enter（WT CSI-u ESC[13;2u → 哨兵 '\x0e'）→ 插入换行
      （prompt_toolkit 无 shift-enter 键、默认不识别 CSI-u——注册
      ANSI_SEQUENCES + 哨兵键绑定——覆盖死锁/乱码）
    - ctrl-enter（WT CSI-u ESC[13;5u → 哨兵 '\x0f'）→ 插入换行（顺带
      注册——不注册则同样乱码；两键统一换行语义可预期）
    - escape+enter → 插入换行（跨终端原生可靠组合——保留历史习惯）
    - BracketedPaste / c-v → 粘贴处理（剪贴板图片检测/文本归一）

    Returns:
        KeyBindings 实例
    """
    from prompt_toolkit.key_binding import KeyBindings

    _ensure_csi_u_sequences()
    kb = KeyBindings()

    @kb.add("enter")
    def _accept(_event):
        _event.current_buffer.validate_and_handle()

    # LF 终端的 Enter 提交（2026-08-17 第二轮修正——"所有输入被吞"修复）：
    # WSL/VS Code 集成终端等 Enter 发送 LF（\n = c-j）而非 CR——prompt_toolkit
    # 默认 basic bindings 把 c-j 归一为 enter（提交）——但自定义 kb **替换**
    # 默认（不 merge）——第一轮把 c-j 绑成换行（破坏提交）、第二轮移除
    # c-j（LF 终端 Enter 无绑定——按键被吞——用户实测"所有输入都被吞没"）。
    # 最终：c-j = 提交（显式补回默认归一行为——与 c-m 同效——LF/CR 终端
    # 都正常；Shift+Enter 走 CSI-u 哨兵换行——键空间不冲突）
    @kb.add("c-j")
    def _accept_lf(_event):
        _event.current_buffer.validate_and_handle()

    # WT Shift+Enter / Ctrl+Enter（哨兵键——见 _ensure_csi_u_sequences）
    @kb.add("\x0e")
    def _newline_shift(event):
        event.current_buffer.insert_text("\n")

    @kb.add("\x0f")
    def _newline_ctrl(event):
        event.current_buffer.insert_text("\n")

    @kb.add("escape", "enter")
    def _newline(event):
        event.current_buffer.insert_text("\n")

    # 剪贴板粘贴事件驱动（真实方案——参考 MiMo-Code onPaste / codex
    # TuiEvent::Paste）：Windows 终端（WT/conhost）拦截 Ctrl+V，应用收不到
    # 键事件；终端把粘贴文本以 bracketed paste 序列送达（\x1b[200~...~
    # \x1b[201~），prompt_toolkit 解析为 Keys.BracketedPaste 事件——覆盖
    # 默认处理器即拿到真实"粘贴动作"信号：
    #   位图（图片-only 剪贴板，终端无文本可送）→ 保存 PNG + 输入框插入
    #     [Image N] 标记（对齐 MiMo-Code pasteAttachment 虚拟文本；
    #     Backspace 删除标记即取消）
    #   文本 → 复刻默认行为（插入粘贴文本，对齐 basic.py:234 _paste）
    # Ctrl+V 键绑定保留：WSL/SSH 等应用层收键的终端生效（非拦截终端）

    def _handle_paste(event, attachments):
        try:
            clip = _detect_clipboard_image()
            if clip:
                known_paste_paths.add(clip)  # 已处理（兜底检测去重）
                marker = f"[Image {len(attachments) + 1}]"
                attachments.append({"marker": marker, "path": clip})
                event.current_buffer.insert_text(marker)
                print(f"{DIM}  已粘贴剪贴板图片: {marker}"
                      f"（输入框内 Backspace 可删除）{RESET}")
                return
        except Exception:
            pass
        try:
            data = event.data or ""
            if not data:
                data = event.app.clipboard.get_data().text or ""
            event.current_buffer.insert_text(
                data.replace("\r\n", "\n").replace("\r", "\n"))
        except Exception:
            pass

    @kb.add(Keys.BracketedPaste)
    def _paste(event):
        _handle_paste(event, paste_attachments)

    @kb.add("c-v")
    def _paste_key(event):
        _handle_paste(event, paste_attachments)

    # Ctrl+C 双击退出（2026-09-15——空闲/排队按键语义统一）：
    # 背景：执行窗口内的 Ctrl+C 走控制台处理器（取消当前轮）；但**空闲**
    # 与**命令输出期排队**的 Ctrl+C 是按键事件——此前默认绑定直接退出
    # （"打断直接退出"实测）。现：首次只提示（不退出）；2 秒内二次 → 退出
    # （复用顶层 KeyboardInterrupt 保存路径）。
    _cc_state = {"last": 0.0}

    @kb.add("c-c")
    def _ctrl_c_double_press(event) -> None:
        now = time.monotonic()
        if now - _cc_state["last"] <= 2.0:
            event.app.exit(exception=KeyboardInterrupt, style="class:aborting")
            return
        _cc_state["last"] = now

        def _hint() -> None:
            print(f"{DIM}  （再按一次 Ctrl+C 退出；或输入 /quit）{RESET}")

        try:
            from prompt_toolkit.application import run_in_terminal
            run_in_terminal(_hint)
        except Exception:
            # 无运行中应用（单测/降级路径）——直接打印（不静默）
            _hint()

    return kb
