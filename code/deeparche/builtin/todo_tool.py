"""
todo 工具——任务清单跟踪（对齐 kilo todo.ts：任务分解/状态跟踪）。

设计（2026-10-12 会话化改造）
-----------------------------
- **状态经 `core.state.StateStore` 读写**（内核协议）——不再持有进程内 dict；
- **默认内存**（`InMemoryStateStore`，**不落盘**）——承载"底座默认不持久化"的语义；
- **落盘由装配注入**：`state_getter`（延迟绑定闭包——会话可中途 `/new`、`/sessions fork` 换 id）
  由产品层提供（`product/tools/_state.py` 的会话级策略）；未注入 ⇒ 内存。
- 数据结构：`{"seq": n, "tasks": {id: {description, status, order, created_at}}}`
  ——`seq` **一并落盘**（否则重启后新任务 id 与旧任务撞名）。

五操作：add（添加）/ update（更新状态）/ edit（改描述）/ delete（删除）/ list（列出）
文本返回（工具结果——缓存零影响）。

职责：builtin 薄封装（schema + store 读写）；core 零改动。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from deeparche.core.command_grammar import CommandResult
from deeparche.core.state import InMemoryStateStore, StateStore
from deeparche.core.tools import CommandDef, ToolRegistry

# 任务状态机（对齐 kilo todo：pending/in_progress/completed/cancelled）
TODO_STATUSES = ("pending", "in_progress", "completed", "cancelled")

#: 状态 key（本工具在会话状态目录里的文件名 `todo.json`）
TODO_STATE_KEY = "todo"

# W-UI10（2026-09-29）**只读投影登记**：registry 身份 → 该会话的任务**读取函数**。
# 计划面板（`/api/plan`）据此投影**同一份**状态——不新造第二套任务存储。
_READERS: dict[int, Callable[[], dict]] = {}
_LAST_READER: Callable[[], dict] | None = None


def todo_snapshot(registry: Any = None) -> list[dict[str, Any]]:
    """当前任务清单的**只读投影**（[{id, description, status}]，按 order 序）。

    W-UI10：WebUI 计划面板的唯一数据源——不是新能力，而是 todo 状态的
    结构化信封（命令/模型面仍是 `todo` 工具本身；一个能力一条实现）。

    参数：
        registry: 目标工具注册表（通常 = 主工具表）；None = 最近一次注册的表
                  （WebUI 单运行时正确；子代理注册表为独立实例——按 id 区分）

    返回：
        任务条目列表（无任务 → 空列表）
    """
    reader = _READERS.get(id(registry)) if registry is not None else None
    if reader is None:
        reader = _LAST_READER
    if reader is None:
        return []
    data = reader()
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, dict):
        return []
    items = sorted(tasks.items(), key=lambda kv: (kv[1] or {}).get("order", 0))
    return [{"id": str(tid), "description": str((t or {}).get("description") or ""),
             "status": str((t or {}).get("status") or "pending")}
            for tid, t in items]


def register_todo_tool(registry: ToolRegistry, *,
                       state_getter: Callable[[], StateStore | None] | None = None,
                       limits: Any = None) -> None:
    """注册 todo 工具（模型可见——任务清单跟踪）。

    Args:
        registry: 目标工具注册表
        state_getter: **状态存储取值器**（`() -> StateStore | None`）——延迟绑定闭包：
            装配期注入、运行期取（会话可中途 `/new`、`/sessions fork` 换 id）。
            `None` 或返回 `None` ⇒ 用进程内内存（**默认不落盘**）。
        limits: ToolLimits（None = 出厂默认；`todo_list_limit` 为 list 默认页大小）

    工具操作（action 参数）：
        add: 添加任务（description 必填）→ 返回任务 id
        update: 更新状态（id + status）→ 返回更新结果
        list: 列出全部任务（status 可选过滤；limit/offset 分页）→ 返回清单文本
    """
    from deeparche.builtin.limits import ToolLimits, resolve_limit
    _lim = limits or ToolLimits()
    _mem = InMemoryStateStore()
    _lock = threading.Lock()

    def _store() -> StateStore:
        """当前应使用的存储（注入优先；未就绪 ⇒ 内存——**默认不落盘**）。"""
        if state_getter is not None:
            try:
                got = state_getter()
            except Exception:                                    # noqa: BLE001
                got = None
            if got is not None:
                return got
        return _mem

    def _load() -> dict:
        """读整份任务状态（缺 ⇒ 空；损坏 ⇒ 空——工具面不因状态坏而不可用）。"""
        try:
            data = _store().read(TODO_STATE_KEY)
        except Exception:                                        # noqa: BLE001
            data = None
        if not isinstance(data, dict):
            return {"seq": 0, "tasks": {}}
        tasks = data.get("tasks")
        return {"seq": int(data.get("seq") or 0),
                "tasks": tasks if isinstance(tasks, dict) else {}}

    def _save(data: dict) -> None:
        _store().write(TODO_STATE_KEY, data)

    # W-UI10：登记本注册表的**读取函数**（只读投影入口——todo_snapshot）
    global _LAST_READER
    _READERS[id(registry)] = _load
    _LAST_READER = _load

    def _fmt_tasks(items: list[tuple[str, dict]]) -> str:
        """格式化任务清单（编号/状态/描述——模型可读）。"""
        if not items:
            return "（无任务）"
        lines = []
        for i, (tid, t) in enumerate(items, 1):
            lines.append(f"{i}. [{t['status']}] {t['description']} (id: {tid})")
        return "\n".join(lines)

    def _todo(action: str = "list", description: str = "", id: str = "",
              status: str = "", limit: int | None = None,
              offset: int = 0, typed: bool = False):
        action = (action or "list").strip().lower()

        def _done(text: str, ok: bool = True):
            return (ok, text) if typed else text
        if action == "add":
            desc = (description or "").strip()
            if not desc:
                return _done("错误: add 需要 description 参数", False)
            with _lock:
                data = _load()
                seq = int(data["seq"]) + 1
                tid = f"todo-{seq}"
                data["seq"] = seq
                data["tasks"][tid] = {"description": desc, "status": "pending",
                                      "order": seq, "created_at": time.time()}
                _save(data)
            return _done(f"已添加任务: {tid} （{desc}）")
        if action == "update":
            with _lock:
                data = _load()
                t = data["tasks"].get(id)
                if t is None:
                    return _done(f"错误: 任务不存在: {id}", False)
                st = (status or "").strip().lower()
                if st not in TODO_STATUSES:
                    return _done(f"错误: 非法状态 {st!r}（可用: {'/'.join(TODO_STATUSES)}）", False)
                t["status"] = st
                _save(data)
            return _done(f"任务 {id} 状态已更新: {st}")
        if action == "edit":
            desc = (description or "").strip()
            if not desc:
                return _done("错误: edit 需要 description 参数", False)
            with _lock:
                data = _load()
                t = data["tasks"].get(id)
                if t is None:
                    return _done(f"错误: 任务不存在: {id}", False)
                t["description"] = desc
                _save(data)
            return _done(f"任务 {id} 描述已更新: {desc}")
        if action == "delete":
            with _lock:
                data = _load()
                if id not in data["tasks"]:
                    return _done(f"错误: 任务不存在: {id}", False)
                data["tasks"].pop(id, None)
                _save(data)
            return _done(f"任务已删除: {id}")
        if action == "list":
            data = _load()
            items = sorted(data["tasks"].items(),
                           key=lambda kv: (kv[1] or {}).get("order", 0))
            if status:
                st = status.strip().lower()
                items = [(tid, t) for tid, t in items if t["status"] == st]
            # 2026-11-13（OUT-000233）：状态过滤后分页；默认页大小经
            # ToolLimits（[tools.todo].list_limit）；total/page/remaining 可见。
            total = len(items)
            page_offset = max(0, int(offset or 0))
            page_limit = int(resolve_limit(limit, _lim.todo_list_limit))
            page = (items[page_offset:page_offset + page_limit]
                    if page_limit else items[page_offset:])
            if not page:
                return _done("（无任务）" if not total else
                             f"（offset={page_offset} 超出——共 {total} 个任务）")
            text = _fmt_tasks(page)
            remaining = max(0, total - page_offset - len(page))
            if remaining or page_offset:
                text += (f"\n[共 {total} 个任务——本页 {len(page)} 个"
                         f"（offset={page_offset}）；剩余 {remaining}；"
                         + (f"继续 offset={page_offset + len(page)}"
                            if remaining else "已到末尾") + "]")
            return _done(text)
        return _done(f"错误: 非法操作 {action!r}（可用: add/update/edit/delete/list）", False)

    def _cmd_todo(ctx: Any, arg: str) -> CommandResult:
        """/todo [list|add|set|edit|remove]——与模型工具共用状态/锁。"""
        from deeparche.core.command_grammar import has_unclosed_quote, tokenize
        _tokens = tokenize(arg or "")
        if has_unclosed_quote(_tokens):
            ctx.emit("  引号未闭合——请补全引号后重试", "err")
            return CommandResult.user_error("unexpected_argument", "")
        parts = [t.value for t in _tokens]
        sub = parts[0].lower() if parts else "list"
        rest = parts[1:]
        if sub == "list":
            status = next((v.lower() for v in rest
                           if not v.startswith("-")), "")
            if status and status not in TODO_STATUSES:
                ctx.emit(f"  错误: 非法状态 {status!r}（可用: "
                         f"{'/'.join(TODO_STATUSES)}）", "err")
                return CommandResult.user_error("invalid_choice", "")
            if "--ids" in rest:
                data = _load()
                items = sorted(data["tasks"].items(),
                               key=lambda kv: (kv[1] or {}).get("order", 0))
                for tid, task in items:
                    if status and task["status"] != status:
                        continue
                    ctx.emit(tid, "info")
                return CommandResult.ok_result()
            _ok, result = _todo("list", status=status, typed=True)
            for line in result.splitlines() or ["（无任务）"]:
                ctx.emit(f"  {line}", "info" if _ok else "err")
            return (CommandResult.ok_result() if _ok
                    else CommandResult.user_error("operation_failed", result))
        if sub == "add":
            text = " ".join(rest).strip()
            if not text:
                ctx.emit("  用法: /todo add <描述>", "err")
                return CommandResult.user_error("missing_value", "")
            _ok, result = _todo("add", description=text, typed=True)
        elif sub == "set":
            if len(rest) < 2:
                ctx.emit("  用法: /todo set <id> <状态>", "err")
                return CommandResult.user_error("missing_value", "")
            _ok, result = _todo("update", id=rest[0], status=rest[1],
                                typed=True)
        elif sub == "edit":
            if len(rest) < 2:
                ctx.emit("  用法: /todo edit <id> <新描述>", "err")
                return CommandResult.user_error("missing_value", "")
            _ok, result = _todo("edit", id=rest[0],
                                description=" ".join(rest[1:]).strip(),
                                typed=True)
        elif sub == "remove":
            if not rest:
                ctx.emit("  用法: /todo remove <id>", "err")
                return CommandResult.user_error("missing_value", "")
            _ok, result = _todo("delete", id=rest[0], typed=True)
        else:
            ctx.emit("  用法: /todo list [status] [--ids] | add <描述> | "
                     "set <id> <状态> | edit <id> <新描述> | remove <id>", "err")
            return CommandResult.user_error("unknown_subcommand", "")
        ctx.emit(f"  {result}", "ok" if _ok else "err")
        return (CommandResult.ok_result() if _ok
                else CommandResult.user_error("operation_failed", result))

    registry.add(
        name="todo",
        description=(
            "任务清单跟踪：add 添加 / update 更新状态 / edit 改描述 / "
            "delete 删除 / list 列出（可过滤）——状态 pending/in_progress/"
            "completed/cancelled；用于多步骤任务分解与进度跟踪"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "操作: add/update/edit/delete/list（缺省 list）"},
                "description": {"type": "string", "description": "任务描述（add/edit 必填）"},
                "id": {"type": "string", "description": "任务 id（update/edit/delete 必填）"},
                "status": {"type": "string", "description": "新状态（update 必填；list 可选过滤）"},
                "limit": {"type": "integer",
                          "description": "list 本页任务数（缺省 = [tools.todo].list_limit；0=不限）"},
                "offset": {"type": "integer",
                           "description": "list 起始序号（0-based；默认 0；满页时用页脚 offset 继续）"},
            },
            "required": [],
        },
        fn=_todo,
        read_only=False,
        writes_local=False,
        risk_level="low",
        path_args=(),
    )

    # 0.43：用户命令与模型工具共用同一状态、锁、会话绑定。
    from deeparche.core.command_grammar import A, F, G
    registry.add_command(CommandDef(
        "/todo",
        "管理当前会话任务（list/add/set/edit/remove；"
        "状态 pending/in_progress/completed/cancelled）",
        _cmd_todo,
        grammar=G(subs={
            "list": G(positionals=(A(
                "todo_statuses", name="status",
                choices=("pending", "in_progress", "completed", "cancelled")),),
                      flags=(F("--ids",
                               exclusive_with_positionals=True),)),
            "add": G(positionals=(A("none", name="text", free_text=True,
                                     required=True),)),
            "set": G(positionals=(A("todo_ids", name="id", required=True),
                                  A("todo_statuses", name="status",
                                    required=True,
                                    choices=("pending", "in_progress",
                                             "completed", "cancelled")))),
            "edit": G(positionals=(A("todo_ids", name="id", required=True),
                                    A("none", name="text", free_text=True,
                                      required=True))),
            "remove": G(positionals=(A("todo_ids", name="id",
                                        required=True),)),
        }, label_source="todo_args"),
    ))
