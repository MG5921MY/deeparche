"""
subagent 工具注册——模型可见的子代理调用接口（builtin 底座，不产品化 pack）。

语义（不得曲解）：**子代理 = 另一个完整的主代理实例**——与主代理**同一套装配与
实现**，**能力与主代理相同**；它与主代理的**唯一区别是驱动通道**：由另一个主代理
**经本工具**启动并操控 ⇒ 在本主代理侧**呈现为一次普通工具调用**。

分层边界（阶段 1）：
- 本模块只 import core 与同层 `builtin.limits`；不得 import orch/product；
- backend/manager duck-typed：11 个模型工具 + 原生 `/subagent` 命令
  （list/add/remove/cancel）由**同一注册函数**原子注册，委托 backend 控制协议；
- 名单状态经 `core.state.StateStore` 协议（注册 API 可注入 state_getter；
  缺省 per-scope/backend `InMemoryStateStore`，不共享全局 store）；
- 统一管理 id = `subagent_id`；管理参数只接受当前名单 id；命令面只有
  `/subagent list|add|remove|cancel`（无快捷/release/delete/rename 命令）。

结果回传（对齐 kilocode <task> / MiMo <actor_result> 结构化包共识）：
    <subagent_result status="ok" depth="1">
    子代理输出...
    </subagent_result>
"""

from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from deeparche.builtin.limits import ToolLimits
from deeparche.core.background import DependencyCycleError
from deeparche.core.command_grammar import (
    CommandResult,
    has_unclosed_quote,
    tokenize,
)
from deeparche.core.errors import (
    PERMISSION_DENIED,
    TOOL_CANCELLED,
    TOOL_CRASH,
    TOOL_TIMEOUT,
    ToolError,
)
from deeparche.core.inject_texts import inject_text
from deeparche.core.state import InMemoryStateStore
from deeparche.core.subagent_result import (
    format_subagent_result,
    normalize_subagent_label,
)
from deeparche.core.tools import CommandDef, ToolRegistry


_STATUS_TO_CODE = {
    "denied": PERMISSION_DENIED,
    "cancelled": TOOL_CANCELLED,
    "timeout": TOOL_TIMEOUT,
}

_DISPLAY_STATUSES = (
    "running", "background", "completed", "error", "denied",
    "cancelled", "timeout", "adopted", "interrupted", "unknown",
)

_DESC_BG_NOT_BLOCKING = (
    "后台任务不会自动阻塞当前回合结束；若最终答复需要结果，先调用 "
    "subagent_wait(subagent_id) 取回；不要轮询；未等待的后台子代理不要当作已完成；"
    "结果在后续回合边界或显式 wait 可取回；关闭/--task 会取消活动后台任务；"
    "重启后 stale interrupted/unknown 不会自动续跑。"
)


def _ensure_failure_code(text: str, status: str) -> str:
    """status != ok 的结果信封同步置结构化工具错误码（文案不变）。"""
    if status == "ok":
        return text
    raise ToolError(text, code=_STATUS_TO_CODE.get(status, TOOL_CRASH))


def _parse_int(raw: Any, *, name: str, default: int | None = None,
               allow_negative: bool = True) -> int | None:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{name} 参数须为整数")
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 参数须为整数")
    if not allow_negative and val < 0:
        raise ValueError(f"{name} 参数不能为负数")
    return val


def _fmt_entry_line(e: dict) -> str:
    label = e.get("label") or "-"
    summary = (e.get("result_summary") or e.get("error") or "").strip()
    return (
        f"[{e.get('display_status', e.get('status'))}] "
        f"{e.get('subagent_id')} | 标签: {label} | 类型: {e.get('type')} | "
        f"模式: {e.get('mode') or '-'} | 更新: {e.get('updated_at')} | "
        f"摘要: {summary[:80] or '-'}")


def _fmt_list(data: dict) -> str:
    rows = list(data.get("entries") or [])
    lines = [
        f"配额: {data.get('active', 0)}/"
        f"{data.get('max_concurrent') or '∞'} 并发——"
        f"{data.get('total_calls', 0)}/{data.get('max_total') or '∞'} 总数"
        f" | 名单: {data.get('total', 0)} 条"
        + (f"（全部名单 {data.get('roster_total')} 条）"
           if data.get("roster_total") is not None
           and data.get("roster_total") != data.get("total") else "")
    ]
    if not rows:
        lines.append("（当前名单为空）" if not data.get("total")
                     else f"（offset={data.get('offset', 0)} 超出名单范围）")
        return "\n".join(lines)
    for e in rows:
        lines.append(_fmt_entry_line(e))
    remaining = max(0, int(data.get("total", 0))
                    - int(data.get("offset", 0)) - len(rows))
    if remaining or data.get("offset"):
        lines.append(
            f"…（名单共 {data.get('total')}——本页 {len(rows)} 条"
            f"（offset={data.get('offset', 0)}）；剩余 {remaining}；"
            + (f"继续 offset={int(data.get('offset', 0)) + len(rows)}"
               if remaining else "已到末尾") + "）")
    return "\n".join(lines)


def _fmt_session(data: dict) -> str:
    meta = data.get("meta") or {}
    entry = data.get("entry") or {}
    scope_text = (
        f"尾页（compaction_index={meta.get('compaction_index')}；"
        f"旧页用 before/next_cursor）"
        if meta.get("scope") == "tail" else "完整（显式 UNBOUNDED）")
    head = (
        f"会话: {data.get('subagent_id')} | 类型: {entry.get('type', '?')} | "
        f"名称: {meta.get('name') or '（未命名）'} | "
        f"消息数: {meta.get('count', 0)} | 范围: {scope_text} | "
        f"状态: {entry.get('display_status', entry.get('status', '?'))}")
    usage = meta.get("usage") or {}
    if usage:
        head += (f" | 用量: {usage.get('input_tokens', 0):,} in / "
                 f"{usage.get('output_tokens', 0):,} out")
    lines = [head]
    if data.get("query") and not data.get("messages"):
        lines.append("（检索无命中——范围=当前返回页）")
    for m in (data.get("messages") or []):
        lines.append(f"[{m.get('role')}] {m.get('content')}")
    if data.get("next_cursor") is not None:
        lines.append(
            f"…（本页 {len(data.get('messages') or [])} 条；更旧消息用 before="
            f"{data.get('next_cursor')}）")
    return "\n".join(lines)


def register_subagent_tool(registry: ToolRegistry, manager: Any, *,
                           state_getter: Callable[[], Any] | None = None,
                           limits: ToolLimits | None = None,
                           snippet_fn: Callable[[str, Mapping[str, Any]], str] |
                           None = None,
                           inject_messages: dict | None = None) -> None:
    """注册 11 个 subagent 工具 + 原生 `/subagent` 命令（原子绑定）。

    Args:
        registry: 目标工具注册表（父/子 scoped registry 共用本注册函数）
        manager: backend/manager（duck-typing；实现 11 工具后端 + add_roster_entry）
        state_getter: 返回 `core.state.StateStore|None`；缺省使用 per-scope
            InMemoryStateStore（本注册调用私有，不共享全局 store）
        limits: 工具默认值单源（ToolLimits）
        snippet_fn: 统一配置片段生成器（可选注入）
        inject_messages: `[prompts].inject_messages` 生效表（模型可见文案）
    """
    _lim = limits or ToolLimits()
    if registry.has("subagent"):
        return  # 幂等：同注册表重复注册跳过

    # 每个注册 scope 私有 InMemoryStateStore（不共享全局 store）
    _scope_store = InMemoryStateStore()

    def _resolve_state() -> Any:
        if state_getter is not None:
            store = state_getter()
            if store is not None:
                return store
        return _scope_store

    def _bind_backend(backend: Any) -> None:
        binder = getattr(backend, "bind_state_getter", None)
        if callable(binder):
            binder(_resolve_state)

    def _backend_call(backend: Any, method: str, *args: Any,
                      **kwargs: Any) -> Any:
        _bind_backend(backend)
        fn = getattr(backend, method, None)
        if not callable(fn):
            raise RuntimeError(f"子代理 backend 缺少方法: {method}")
        return fn(*args, **kwargs)

    # 注册前快照：任一工具/命令注册失败 ⇒ 原子回滚（命令不残留/工具不半态）
    _snap = registry.snapshot() if hasattr(registry, "snapshot") else None
    try:
        _eager_bind = getattr(manager, "bind_state_getter", None)
    except Exception:                                       # noqa: BLE001
        _eager_bind = None  # late-bound manager ref 在调用时绑定
    if callable(_eager_bind):
        try:
            _eager_bind(_resolve_state)
        except Exception:                                   # noqa: BLE001
            pass

    try:
        # ============================================================
        # 1) subagent —— 创建/续接（sync/background）
        # ============================================================
        def _run(**kw: Any) -> str:
            task = str(kw.get("task", "") or "").strip()
            subagent_type = kw.get("subagent_type")
            subagent_id = str(kw.get("subagent_id", "") or "").strip() or None
            persistent = kw.get("persistent")
            if persistent is not None and not isinstance(persistent, bool):
                raise ToolError(format_subagent_result(
                    "error", 0, "错误: persistent 参数须为布尔值"))
            hooks = kw.get("hooks", True) is not False
            provider = str(kw.get("provider", "") or "").strip() or None
            model = str(kw.get("model", "") or "").strip() or None
            thinking_effort = str(kw.get("thinking_effort", "") or "").strip() or None
            max_turns = kw.get("max_turns")
            try:
                label = normalize_subagent_label(
                    kw.get("label"), allow_none=True) or None
            except ValueError as exc:
                raise ToolError(format_subagent_result(
                    "denied", 0, f"已拒绝：{exc}"))
            only_tools = kw.get("only_tools")
            exclude_tools = kw.get("exclude_tools")
            depends_on = str(kw.get("depends_on", "") or "").strip() or None
            if not task:
                raise ToolError(format_subagent_result(
                    "error", 0, "错误: task 参数为空"))
            _creation_denial = getattr(manager, "creation_denial", None)
            if callable(_creation_denial):
                _reason = _creation_denial()
                if _reason:
                    _depth = getattr(
                        getattr(manager, "_policy", None), "depth", 0)
                    raise ToolError(_ensure_failure_code(
                        format_subagent_result("denied", _depth, _reason),
                        "denied"))
            try:
                cfg = (manager.resolve(subagent_type)
                       if hasattr(manager, "resolve") else None)
                requested_bg = kw.get("background") is True
                background = (cfg.effective_background(requested_bg)
                              if cfg is not None else requested_bg)
                if depends_on is not None and not background:
                    raise ToolError(format_subagent_result(
                        "error", 0,
                        "错误: depends_on 仅对后台执行有效（本调用为同步）——"
                        "请加 background=true（或把该 subagent_type 的 "
                        "execution_mode 设为 async）后重试"))
                if background:
                    info = _backend_call(
                        manager, "subagent_background",
                        task, subagent_type,
                        subagent_id=subagent_id, persistent=persistent,
                        hooks=hooks, provider=provider, model=model,
                        thinking_effort=thinking_effort,
                        max_turns=max_turns, label=label,
                        only_tools=only_tools, exclude_tools=exclude_tools,
                        depends_on=depends_on)
                    sid = str((info or {}).get("subagent_id")
                              or subagent_id or "").strip()
                    if not sid:
                        raise RuntimeError("后台子代理未返回 subagent_id")
                    return (
                        f'<background_task subagent_id="{sid}">'
                        + inject_text(
                            inject_messages, "subagent_background_started",
                            "子代理后台执行中——完成后结果在后续边界可取回；"
                            "若最终答复需要结果先调用 subagent_wait(subagent_id)，"
                            "不要轮询或重复此任务",
                        ).format(task_id=sid, subagent_id=sid)
                        + "</background_task>"
                    )
                if subagent_id:
                    result = _backend_call(
                        manager, "subagent_resume", subagent_id, task,
                        subagent_type=subagent_type, persistent=persistent,
                        hooks=hooks, provider=provider, model=model,
                        thinking_effort=thinking_effort,
                        max_turns=max_turns, label=label,
                        only_tools=only_tools, exclude_tools=exclude_tools)
                else:
                    result = _backend_call(
                        manager, "subagent_create", task, subagent_type,
                        persistent=persistent, hooks=hooks,
                        provider=provider, model=model,
                        thinking_effort=thinking_effort,
                        max_turns=max_turns, label=label,
                        only_tools=only_tools, exclude_tools=exclude_tools)
                _format_result = getattr(manager, "format_result", None)
                if callable(_format_result):
                    return _ensure_failure_code(
                        _format_result(result),
                        getattr(result, "status", "ok"))
                _txt = format_subagent_result(
                    result.status, result.depth, result.output,
                    session_id=getattr(result, "session_id", None),
                    label=getattr(result, "label", None),
                    summary=getattr(result, "summary", None),
                    artifacts=getattr(result, "artifacts", None),
                    next_suggestions=getattr(result, "next_suggestions", None))
                return _ensure_failure_code(_txt, getattr(result, "status", "ok"))
            except ToolError:
                raise
            except DependencyCycleError as exc:
                raise ToolError(format_subagent_result(
                    "error", 0, f"错误: {exc}"))
            except Exception as exc:
                raise ToolError(format_subagent_result(
                    "error", 0, f"子代理调度异常: {exc}"))

        type_list = manager.list_types() if hasattr(manager, "list_types") else []
        base_description = (
            "将独立子任务委托给子代理执行（独立上下文与工具集，任务描述需自包含；"
            "结果以 <subagent_result> 返回；background=true 时后台执行并返回 "
            "<background_task subagent_id=\"...\"> 占位）。" + _DESC_BG_NOT_BLOCKING
            + " 可选参数：max_turns 轮次 / label 标签（1-128 字符，仅名单显示别名）/"
            "only_tools、exclude_tools 本次工具视图收窄（只收紧、不存储、不跨调用）/ "
            "subagent_id 续接既有名单持久子代理 / depends_on 依赖当前名单中的后台子代理 "
            "subagent_id（依赖成功完成才启动；失败/取消/超时 ⇒ 不启动并可见说明）"
            + ("；可用 subagent_type: " + "/".join(type_list) if type_list else ""))
        _allow_change = bool(getattr(manager, "allow_model_change", False))
        _switch_hint = ("" if snippet_fn is None
                        else "\n" + snippet_fn("subagent",
                                               {"allow_model_change": True}))
        if _allow_change:
            model_desc = (
                "子代理模型名（可选——当前供应商内换模型；跨供应商用 provider "
                "参数+本参数组合；兼容 \"provider/model\" 双段格式；不传 = 继承"
                "父当前模型；可用目录先查 model_info）")
            provider_desc = (
                "子代理供应商 id（可选——跨供应商切换——模型名用 model 参数；"
                "缺省 = 当前供应商；可用供应商见 model_info 查询）")
        else:
            model_desc = (
                "子代理模型名（可选——模型更换未开启——传此参数会被拒绝并提示"
                "需要配置 [subagent] allow_model_change=true——请向用户申请开启"
                f"{_switch_hint}）")
            provider_desc = (
                "子代理供应商 id（可选——模型更换未开启——传此参数会被拒绝并提示"
                "需要配置 [subagent] allow_model_change=true——请向用户申请开启"
                f"{_switch_hint}）")

        registry.add(
            name="subagent",
            description=base_description,
            parameters={
                "type": "object",
                "properties": {
                    "task": {"type": "string",
                             "description": "子任务描述（自包含——子代理看不到父上下文）"},
                    "subagent_type": {"type": "string",
                                      "description": "子代理类型名（缺省 = 第一个配置）"},
                    "background": {"type": "boolean",
                                   "description": "后台执行（默认 false；true = 立即返回 "
                                                  "subagent_id 占位，完成后在后续边界可取回）"},
                    "subagent_id": {"type": "string",
                                    "description": "续接当前名单内既有持久子代理（subagent 返回的 "
                                                   "session 属性/名单 id）；不填 = 新建"},
                    "persistent": {"type": "boolean",
                                   "description": "是否保留对话（默认 true——落盘并可续接；"
                                                  "显式 false = 一次性——不建会话、不入名单）"},
                    "hooks": {"type": "boolean",
                              "description": "是否加载 hooks 提醒机制（默认 true）"},
                    "model": {"type": "string", "description": model_desc},
                    "provider": {"type": "string", "description": provider_desc},
                    "thinking_effort": {
                        "type": "string",
                        "description": "子代理思考档位（可选——开启 "
                                       "[subagent] allow_model_change 后可用 model_info 查询；"
                                       "无效档位被拒绝并提示可用档位；需配置开启）"},
                    "max_turns": {"type": "integer",
                                  "description": "本次最大轮次（>=0，0=不限制；"
                                                 "优先级：本参数 > 类型 > 全局 > 不限）"},
                    "label": {"type": "string",
                              "description": "名单显示标签（可选——1-128 字符 Unicode、"
                                             "无控制字符；空/纯空白=无标签；不改会话名）"},
                    "only_tools": {"type": "array", "items": {"type": "string"},
                                   "description": "本次工具视图白名单（只收紧不新增；"
                                                  "[] = 空集；不存储、不跨调用/resume）"},
                    "exclude_tools": {"type": "array", "items": {"type": "string"},
                                      "description": "本次工具视图排除名单（exclude 胜出；"
                                                     "不存储、不跨调用/resume）"},
                    "depends_on": {"type": "string",
                                   "description": "依赖当前名单中的后台子代理 subagent_id"
                                                  "（仅后台有效；依赖成功才启动）"},
                },
                "required": ["task"],
            },
            fn=_run,
            risk_level="medium",
            path_args=(),
        )

        # ============================================================
        # 2) subagent_list
        # ============================================================
        def _list_tool(**kw: Any) -> str:
            status = str(kw.get("status", "") or "").strip() or None
            subagent_type = str(kw.get("subagent_type", "") or "").strip()
            try:
                limit = _parse_int(kw.get("limit"), name="limit",
                                   default=int(_lim.subagent_list_limit),
                                   allow_negative=False)
                offset = _parse_int(kw.get("offset"), name="offset",
                                    default=0, allow_negative=False)
                data = _backend_call(
                    manager, "subagent_list", status, subagent_type,
                    limit, offset)
            except Exception as exc:
                return f"错误: 列表查询失败（{exc}）"
            try:
                return _fmt_list(data)
            except Exception as exc:
                return f"错误: 列表结果格式异常（{exc}）"

        registry.add(
            name="subagent_list",
            description=(
                "列出当前名单的子代理（默认全部，含 adopted 中性条目）。"
                "status 可按 display_status 过滤（running/background/completed/error/"
                "denied/cancelled/timeout/adopted/interrupted/unknown）；subagent_type "
                "按类型过滤；limit/offset 分页；输出含配额占用与每条 id/标签/类型/状态/"
                "模式/更新时间/摘要；不提供树视图"),
            parameters={
                "type": "object",
                "properties": {
                    "status": {"type": "string",
                               "description": f"状态过滤（可选: {'/'.join(_DISPLAY_STATUSES)}）"},
                    "subagent_type": {"type": "string",
                                      "description": "类型过滤（空 = 全部）"},
                    "limit": {"type": "integer",
                              "description": "条数上限（缺省 ToolLimits.subagent_list_limit）"},
                    "offset": {"type": "integer",
                               "description": "起始偏移（0-based）"},
                },
                "required": [],
            },
            fn=_list_tool,
            read_only=True,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 3) subagent_status
        # ============================================================
        def _status_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            try:
                detail = _backend_call(manager, "subagent_status", sid)
            except Exception as exc:
                return f"错误: 状态查询失败（{exc}）"
            try:
                return json.dumps(detail, ensure_ascii=False)
            except Exception as exc:
                return f"错误: 状态序列化失败（{exc}）"

        registry.add(
            name="subagent_status",
            description=(
                "查询指定名单子代理的结构化详情（JSON：entry 全字段 + display_status"
                "——label/status/progress/usage/cost/result_summary/error/"
                "cancel_residual/steer_pending 等）。只读；不在当前名单或"
                "非法 id 可见失败"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id（subagent_list 返回）"},
                },
                "required": ["subagent_id"],
            },
            fn=_status_tool,
            read_only=True,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 4) subagent_session
        # ============================================================
        def _session_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            query = str(kw.get("query", "") or "").strip()
            try:
                limit = _parse_int(kw.get("limit"), name="limit",
                                   default=int(_lim.subagent_session_limit))
                offset = _parse_int(kw.get("offset"), name="offset", default=0)
                max_chars = _parse_int(kw.get("max_chars"), name="max_chars",
                                       default=300)
                before = kw.get("before")
                include_tool_outputs = kw.get("include_tool_outputs") is True
                data = _backend_call(
                    manager, "subagent_session", sid, query, limit, offset,
                    before=before, max_chars=max_chars,
                    include_tool_outputs=include_tool_outputs)
            except Exception as exc:
                return f"错误: 会话查询失败（{exc}）"
            try:
                return _fmt_session(data)
            except Exception as exc:
                return f"错误: 会话结果格式异常（{exc}）"

        registry.add(
            name="subagent_session",
            description=(
                "只读查询当前名单子代理的会话记录/历史（默认返回当前可见尾页；"
                "before=cursor 翻更旧页，next_cursor 由页脚给出；query 过滤当前返回页；"
                "max_chars 默认 300、上限 20000；include_tool_outputs 默认 false 时工具"
                "输出以占位省略）。不在当前名单/非法 cursor 可见失败；不修改会话"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id（subagent_list 返回）"},
                    "query": {"type": "string",
                              "description": "关键词过滤（仅当前返回页）"},
                    "limit": {"type": "integer",
                              "description": "本页消息条数上限（缺省 ToolLimits.subagent_session_limit）"},
                    "offset": {"type": "integer",
                               "description": "尾页向前偏移（0-based；默认 0）"},
                    "before": {"type": "string",
                               "description": "翻旧页 cursor（上一页 next_cursor）"},
                    "max_chars": {"type": "integer",
                                  "description": "每条消息字符上限（默认 300，最大 20000）"},
                    "include_tool_outputs": {
                        "type": "boolean",
                        "description": "true = 包含工具输出（受 max_chars 有界截断）；"
                                       "默认 false = 工具输出占位省略"},
                },
                "required": ["subagent_id"],
            },
            fn=_session_tool,
            read_only=True,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 5) subagent_wait
        # ============================================================
        def _wait_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            raw_timeout = kw.get("timeout_ms")
            timeout_ms = None
            if raw_timeout is not None and raw_timeout != "":
                try:
                    timeout_ms = int(raw_timeout)
                except (TypeError, ValueError):
                    return "错误: timeout_ms 参数须为整数"
            try:
                return _backend_call(manager, "subagent_wait", sid, timeout_ms)
            except Exception as exc:
                return f"错误: 等待失败（{exc}）"

        registry.add(
            name="subagent_wait",
            description=(
                "同步等待指定后台子代理完成并取回结果（subagent_id 来自 "
                "<background_task subagent_id=\"...\"> 或 subagent_list）。"
                + _DESC_BG_NOT_BLOCKING +
                " timeout_ms 缺省=配置 [subagent] wait_timeout_ms（默认 0=无限）；"
                "0=无限等待；超时是软结果（任务仍在运行，可再次 wait）；"
                "已终态/adopted 立即返回当前状态；仅确认卡死才 subagent_cancel"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id"},
                    "timeout_ms": {"type": "integer",
                                   "description": "等待超时毫秒（缺省=配置默认；0=无限；"
                                                  "正数=显式毫秒）"},
                },
                "required": ["subagent_id"],
            },
            fn=_wait_tool,
            read_only=True,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 6) subagent_steer
        # ============================================================
        def _steer_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            message = str(kw.get("message", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            if not message:
                return "错误: message 参数为空（转向指令不得为空）"
            try:
                return _backend_call(manager, "subagent_steer", sid, message)
            except Exception as exc:
                return f"错误: {exc}"

        registry.add(
            name="subagent_steer",
            description=(
                "向仍在运行的后台子代理注入补充指令（仅名单中运行中的后台条目；"
                "指令在下一次模型轮次生效）。adopted/空闲/终态/interrupted 会明确报错"
                "并提示用 subagent 以 subagent_id 续接"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id"},
                    "message": {"type": "string",
                                "description": "补充指令（自包含）"},
                },
                "required": ["subagent_id", "message"],
            },
            fn=_steer_tool,
            read_only=True,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 7) subagent_cancel
        # ============================================================
        def _cancel_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            flush = kw.get("flush") is True
            try:
                res = _backend_call(manager, "subagent_cancel", sid,
                                    flush=flush)
            except Exception as exc:
                return f"错误: 取消失败（{exc}）"
            entry = (res or {}).get("entry") or {}
            disp = entry.get("display_status") or entry.get("status") or "?"
            if (res or {}).get("cancelled"):
                residual = str((res or {}).get("residual") or "")
                if flush:
                    body = residual or "(无部分产出)"
                    return format_subagent_result(
                        "cancelled", 0,
                        f"[已取消——以下为部分产出]\n{body}")
                if (res or {}).get("mode") == "background":
                    return f"已取消后台子代理任务: {sid}（软取消——结果丢弃）"
                return f"已终止子代理（级联取消）: {sid}"
            if (res or {}).get("already"):
                return f"子代理 {sid} 当前状态: {disp}（无需取消——幂等）"
            return f"子代理 {sid} 当前状态: {disp}（未在运行）"

        registry.add(
            name="subagent_cancel",
            description=(
                "取消名单子代理（subagent_id 来自 subagent_list/后台回执）。"
                "后台条目可 flush=true 先取部分产出；活跃条目级联取消；终态/adopted "
                "幂等返回当前状态；不在名单可见错误"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id"},
                    "flush": {"type": "boolean",
                              "description": "true = 取消前先取回部分产出（残值回收）；"
                                             "默认 false = 软取消丢弃结果"},
                },
                "required": ["subagent_id"],
            },
            fn=_cancel_tool,
            read_only=False,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 8) subagent_cancel_all
        # ============================================================
        def _cancel_all_tool(**kw: Any) -> str:
            scope = str(kw.get("scope", "") or "background").strip().lower()
            if scope not in ("background", "active"):
                return "错误: scope 参数应为 background/active"
            try:
                res = _backend_call(manager, "subagent_cancel_all", scope)
            except Exception as exc:
                return f"错误: 批量终止失败（{exc}）"
            ids = list((res or {}).get("cancelled_ids") or [])
            count = int((res or {}).get("count", len(ids)))
            suffix = f"；取消 {count} 个" + (f": {', '.join(ids)}" if ids else "")
            if scope == "background":
                return f"已软取消全部后台子代理任务（结果丢弃）{suffix}"
            return f"已终止全部活跃子代理（级联取消——不空悬）{suffix}"

        registry.add(
            name="subagent_cancel_all",
            description=(
                "批量终止子代理（紧急场景）。scope=background（默认）软取消全部后台"
                "子代理任务；scope=active 级联终止全部活跃子代理（不空悬）；"
                "返回取消数量与 ids；谨慎使用——会丢弃结果"),
            parameters={
                "type": "object",
                "properties": {
                    "scope": {"type": "string",
                              "description": "background（默认）/active"},
                },
                "required": [],
            },
            fn=_cancel_all_tool,
            read_only=False,
            risk_level="medium",
            path_args=(),
        )

        # ============================================================
        # 9) subagent_update
        # ============================================================
        def _update_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            if "label" not in kw or kw.get("label") is None:
                return "错误: label 参数必填（可为空串清空）"
            try:
                label = normalize_subagent_label(
                    kw.get("label"), allow_none=False)
            except ValueError as exc:
                return f"错误: {exc}"
            try:
                entry = _backend_call(manager, "subagent_update", sid,
                                      label or "")
            except Exception as exc:
                return f"错误: 更新失败（{exc}）"
            shown = (entry or {}).get("label") or "（已清空）"
            return f"已更新子代理标签: {sid} → {shown}"

        registry.add(
            name="subagent_update",
            description=(
                "修改名单子代理的显示标签（label 必填 string；trim 后空串=清空；"
                "非空 1-128 Unicode 字符、无控制字符；只写名单 label，不改会话名/"
                "type/配置/事件/成本/其他名单；任意状态含 adopted 可改；不在名单"
                "可见失败）"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id"},
                    "label": {"type": "string",
                              "description": "新标签（空串=清空；1-128 字符、无控制字符）"},
                },
                "required": ["subagent_id", "label"],
            },
            fn=_update_tool,
            read_only=False,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 10) subagent_remove
        # ============================================================
        def _remove_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            try:
                _backend_call(manager, "subagent_remove", sid)
            except Exception as exc:
                return f"错误: 移除失败（{exc}）"
            return f"已从当前名单移除子代理: {sid}"

        registry.add(
            name="subagent_remove",
            description=(
                "仅从当前名单移出子代理（非破坏——不删会话文件）；运行中/后台任务/"
                "持写租约拒绝；终态/adopted 可移；重复/不在名单可见错误"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id"},
                },
                "required": ["subagent_id"],
            },
            fn=_remove_tool,
            read_only=False,
            risk_level="low",
            path_args=(),
        )

        # ============================================================
        # 11) subagent_delete
        # ============================================================
        def _delete_tool(**kw: Any) -> str:
            sid = str(kw.get("subagent_id", "") or "").strip()
            if not sid:
                return "错误: subagent_id 参数为空"
            force = kw.get("force") is True
            cascade = kw.get("cascade") is True
            try:
                res = _backend_call(manager, "subagent_delete", sid,
                                    force=force, cascade=cascade)
            except Exception as exc:
                return f"错误: 删除失败（{exc}）"
            if (res or {}).get("deleted"):
                desc = [str(x) for x in (res or {}).get("descendants") or []]
                suffix = (f"；级联删除后代: {', '.join(desc)}"
                          if desc else "")
                return f"已删除子代理会话并移出当前名单: {sid}{suffix}"
            return f"错误: 删除未完成: {sid}"

        registry.add(
            name="subagent_delete",
            description=(
                "删除名单子代理的会话（安全规则：运行中/后台/持写租约拒绝；"
                "共享引用/嵌套 cascade/悬空条目提示用 remove；物理删除经会话存储"
                "单一路线；force/cascade 按后端能力执行；成功后移出当前名单）"),
            parameters={
                "type": "object",
                "properties": {
                    "subagent_id": {"type": "string",
                                    "description": "名单子代理 id"},
                    "force": {"type": "boolean",
                              "description": "强制删除（后端共享/嵌套规则允许时）"},
                    "cascade": {"type": "boolean",
                                "description": "级联删除嵌套子代理会话"},
                },
                "required": ["subagent_id"],
            },
            fn=_delete_tool,
            read_only=False,
            risk_level="medium",
            path_args=(),
        )

        # ============================================================
        # 原生 /subagent 命令（list/add/remove/cancel）——与工具同函数绑定
        # ============================================================
        def _cmd_subagent(ctx: Any, arg: str) -> CommandResult:
            """/subagent list|add|remove|cancel —— 子代理名单用户入口。"""
            tokens = tokenize(arg or "")
            if has_unclosed_quote(tokens):
                ctx.emit("  引号未闭合——请补全引号后重试", "err")
                return CommandResult.user_error("unexpected_argument", "")
            parts = [t.value for t in tokens]
            sub = parts[0].lower() if parts else ""
            rest = parts[1:]
            # 只使用注册函数闭包注入的 backend（与模型工具同一链路）；
            # 不从命令上下文回落（产品 backend 包装/校验不可被绕过）
            mgr = manager
            if mgr is None:
                ctx.emit("  子代理未启用（无注入 backend）", "err")
                return CommandResult.user_error("unavailable", "")
            usage = ("  用法: /subagent list [--status <status>] [--type <type>] "
                     "[--limit N] [--offset N] | add <session_id> [--label <label>] "
                     "| remove <subagent_id> | cancel <subagent_id> [--flush]")
            if sub not in ("list", "add", "remove", "cancel"):
                ctx.emit(usage, "err")
                return CommandResult.user_error("unknown_subcommand", "")

            def _parse_flags(items: list[str], *, value_flags: set[str],
                             bool_flags: set[str]) -> tuple[list[str], dict]:
                pos: list[str] = []
                flags: dict[str, Any] = {}
                i = 0
                while i < len(items):
                    tok = items[i]
                    if tok in bool_flags:
                        flags[tok] = True
                        i += 1
                        continue
                    if tok in value_flags:
                        if i + 1 >= len(items):
                            raise ValueError(f"{tok} 缺少取值")
                        flags[tok] = items[i + 1]
                        i += 2
                        continue
                    if tok.startswith("--"):
                        raise ValueError(f"未知参数: {tok}")
                    pos.append(tok)
                    i += 1
                return pos, flags

            try:
                if sub == "list":
                    pos, flags = _parse_flags(
                        rest,
                        value_flags={"--status", "--type", "--limit", "--offset"},
                        bool_flags=set())
                    if pos:
                        raise ValueError("list 不接受位置参数")
                    status = flags.get("--status")
                    sub_type = str(flags.get("--type") or "")
                    limit = _parse_int(flags.get("--limit"), name="--limit",
                                       default=int(_lim.subagent_list_limit),
                                       allow_negative=False)
                    offset = _parse_int(flags.get("--offset"), name="--offset",
                                        default=0, allow_negative=False)
                    data = _backend_call(mgr, "subagent_list", status,
                                         sub_type, limit, offset)
                    for line in _fmt_list(data).splitlines():
                        ctx.emit("  " + line, "info")
                    return CommandResult.ok_result()
                if sub == "add":
                    pos, flags = _parse_flags(
                        rest, value_flags={"--label"}, bool_flags=set())
                    if len(pos) != 1:
                        raise ValueError("add 需要且仅接受一个 <session_id>")
                    session_id = pos[0]
                    label = None
                    if "--label" in flags:
                        label = normalize_subagent_label(
                            flags["--label"], allow_none=False)
                        if label == "":
                            raise ValueError("--label 不能为空（清空由模型 "
                                             "subagent_update 负责）")
                    entry = _backend_call(mgr, "add_roster_entry",
                                          session_id, label)
                    lbl = (entry or {}).get("label") or "（无标签）"
                    st = (entry or {}).get("display_status") or \
                        (entry or {}).get("status") or "adopted"
                    ctx.emit(f"  已加入当前子代理名单: {session_id}"
                             f"（状态: {st}；标签: {lbl}）", "ok")
                    return CommandResult.ok_result()
                if sub == "remove":
                    pos, _flags = _parse_flags(rest, value_flags=set(),
                                               bool_flags=set())
                    if len(pos) != 1:
                        raise ValueError("remove 需要且仅接受一个 <subagent_id>")
                    _backend_call(mgr, "subagent_remove", pos[0])
                    ctx.emit(f"  已从当前名单移除: {pos[0]}", "ok")
                    return CommandResult.ok_result()
                # cancel
                pos, flags = _parse_flags(rest, value_flags=set(),
                                          bool_flags={"--flush"})
                if len(pos) != 1:
                    raise ValueError("cancel 需要且仅接受一个 <subagent_id>")
                sid = pos[0]
                res = _backend_call(mgr, "subagent_cancel", sid,
                                    flush=bool(flags.get("--flush")))
                entry = (res or {}).get("entry") or {}
                disp = entry.get("display_status") or entry.get("status") or "?"
                if (res or {}).get("cancelled"):
                    if flags.get("--flush"):
                        _res = str((res or {}).get("residual") or "")
                        ctx.emit(f"  已取消（残值回收）: {sid}", "ok")
                        ctx.emit(
                            f"  [已取消——以下为部分产出]\n{_res}"
                            if _res else "  (无部分产出)", "dim")
                    elif (res or {}).get("mode") == "background":
                        ctx.emit(f"  已取消后台子代理任务: {sid}", "ok")
                    else:
                        ctx.emit(f"  已终止子代理（级联取消）: {sid}", "ok")
                else:
                    ctx.emit(f"  子代理 {sid} 当前状态: {disp}（无需取消）",
                             "warn")
                return CommandResult.ok_result()
            except Exception as exc:
                ctx.emit(f"  错误: {exc}", "err")
                ctx.emit(usage, "dim")
                return CommandResult.user_error("invalid", "")

        from deeparche.core.command_grammar import A, F, G
        registry.add_command(CommandDef(
            "/subagent",
            "子代理名单：/subagent list [--status <status>] [--type <type>] "
            "[--limit N] [--offset N] | add <session_id> [--label <label>] | "
            "remove <subagent_id> | cancel <subagent_id> [--flush]",
            _cmd_subagent,
            grammar=G(
                subs={
                    "list": G(flags=(
                        F("--status", takes_value=True, value_free_text=True),
                        F("--type", takes_value=True, value_free_text=True),
                        F("--limit", takes_value=True, value_free_text=True),
                        F("--offset", takes_value=True, value_free_text=True),
                    )),
                    "add": G(
                        positionals=(A("sessions", name="session_id",
                                       required=True),),
                        flags=(F("--label", takes_value=True,
                                 value_free_text=True),)),
                    "remove": G(positionals=(
                        A("subagent_roster", name="subagent_id",
                          required=True),)),
                    "cancel": G(
                        positionals=(A("subagent_roster", name="subagent_id",
                                       required=True),),
                        flags=(F("--flush"),)),
                },
                label_source="subagent_args",
            ),
        ))
    except Exception:
        if _snap is not None and hasattr(registry, "restore"):
            registry.restore(_snap)
        raise
