"""
persistent 管理工具族（2026-08-24——模型侧——agent 级——权限链审批）

设计（用户定稿）：
- **agent 级**：模型经本工具管理 persistent（增/删）——user/system 级只读
  （模型不可删——防智能体误删用户状态）
- **权限链审批**：工具调用走现有审批链（工具参数含注入文本——审批弹窗
  显示内容——用户确认——非隐蔽——与工具审批一致）
- **阈值锚点化**：persistent_add 校验内容 ≤ persistent_max_tokens（默认
  2048 可配置）——超限拒绝并提示锚点化（注入引用路径——完整内容放文档）
- **摘要语义**：注入内容应为摘要/锚点（具体信息放文档——模型 file_read
  按需查看——防每轮膨胀）

context_getter 经装配注入（duck-typing——不 import orch/core 具体类）。
"""

from __future__ import annotations

from typing import Any, Callable

from deeparche.core.command_grammar import CommandResult
from deeparche.core.tools import CommandDef, ToolRegistry

# 默认值单源（A2② 2026-10-16）：注入阈值的唯一声明点是
# `builtin/limits.py` 的 `ToolLimits.persistent_max_tokens`（可由
# `[tools.persistent] max_tokens` 配置）——本文件不再自带字面量副本。
from deeparche.builtin.limits import ToolLimits

# 模型可操作的级别（agent——user/system 只读）
_MANAGEABLE_LEVELS = ("agent",)

# 反馈级别（与 api/commands.py 常量同值——builtin 不 import api——字面量）
_L_OK = "ok"
_L_WARN = "warn"
_L_ERR = "err"
_L_DIM = "dim"
_L_INFO = "info"


def _approx_tokens(text: str) -> int:
    """粗略 token 估算（中文约 1.5 字符/token——英文 4——取 2 保守）。"""
    return max(1, len(text) // 2)


def register_persistent_tools(
    registry: ToolRegistry,
    context_getter: Callable[[], Any],
    max_tokens: int | None = None,
    total_max_tokens: int | None = None,
    emit: Callable[[str], None] | None = None,
) -> None:
    """注册 persistent 管理工具族（list/add/remove——agent 级）。

    Args:
        registry: 目标工具注册表
        context_getter: 上下文获取器（装配注入——返回 ContextManager）
        max_tokens: 单条注入阈值（[tools.persistent] max_tokens）；
            None = 用单源默认（`ToolLimits.persistent_max_tokens`）
        total_max_tokens: 聚合预算（0.45.8 / R3——全部注入合计）；
            None = 用单源默认（`ToolLimits.persistent_total_max_tokens`）
        emit: 变更反馈（可选——审计可见性——CLI 打印）
    """
    # 默认值单源（A2②）：None = 未注入 ⇒ 回退 ToolLimits 出厂默认。
    if max_tokens is None:
        max_tokens = ToolLimits().persistent_max_tokens
    if total_max_tokens is None:
        total_max_tokens = ToolLimits().persistent_total_max_tokens

    def _ctx() -> Any:
        c = context_getter()
        if c is None:
            raise RuntimeError("context 不可用")
        return c

    def _render(entries: list[dict]) -> str:
        if not entries:
            return "当前无持久化注入。"
        lines = []
        for e in entries:
            lv = e.get("level", "user")
            txt = e["text"].replace("\n", " ")[:80]
            owner = f" managed_by={e['managed_by']}" if e.get("managed_by") else ""
            lines.append(f"- [{lv}] {txt}… (id: {e['id']}{owner})")
        return "\n".join(lines)

    registry.add(
        name="persistent_list",
        description=(
            "查看当前全部持久化注入（级别 + 摘要 + id + managed_by）。"
            "持久化注入 = 每条新 user 消息前缀的会话级状态（可见非隐含）。"
            "用途：确认当前生效的注入（如计划锚点/智能体倾向）。"
        ),
        parameters={"type": "object", "properties": {}},
        fn=lambda: _render(_ctx().list_persistent()),
        scope="builtin",
        read_only=True,
    )

    registry.add(
        name="persistent_add",
        description=(
            "注入持久化内容（agent 级——每条新 user 消息前缀——经权限审批）。"
            "约束：内容应为**摘要/锚点**（具体信息放文档——模型 file_read "
            f"按需查看）——单条 ≤ {max_tokens} tokens（超限拒绝——请改为"
            "注入文档路径引用）。用途：计划执行锚点/会话级状态（如"
            "\"计划执行中——文件: <计划文件路径>\"）。审批：调用时"
            "展示注入内容——用户确认后生效。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": f"注入内容（摘要/锚点——≤{max_tokens} tokens——"
                                   "超限请改注入文档路径引用）",
                },
            },
            "required": ["text"],
        },
        fn=lambda text: _do_add(_ctx(), text, max_tokens, total_max_tokens,
                                emit),
        scope="builtin",
        # 审批：内容注入影响每轮上下文——走权限链（确认级——参数含文本——
        # 审批弹窗显示内容——用户知情）
        risk_level="medium",
    )

    registry.add(
        name="persistent_remove",
        description=(
            "移除持久化注入（agent 级——仅模型自己注入的级别——user/system "
            "级只读；managed_by 托管项不可删——经权限审批）。"
            "按 id 移除（persistent_list 查看 id）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "注入 id（persistent_list 返回）",
                },
            },
            "required": ["id"],
        },
        fn=lambda id: _do_remove(_ctx(), id, emit),
        scope="builtin",
        risk_level="medium",
    )

    # /persistent 命令（2026-08-25 分离注册重建——handler 从 api 迁入）：
    # 用户入口——会话级 CRUD（list/show/add/set/remove——0.45.8）。
    # 模型侧管理经 persistent 工具（agent 级——权限链审批）——两条通道
    # 共享底层（ctx.context 状态）——命令直接经 ctx（不依赖 context_getter）。
    def _budget_error(entries: list, text: str, *,
                      exclude_id: str | None = None) -> str:
        single = _approx_tokens(text)
        if single > max_tokens:
            return (f"错误: 内容超限（约 {single} tokens > 单条上限 "
                    f"{max_tokens}）——persistent 应为摘要/锚点——请将完整内容"
                    "写入文档并注入路径引用")
        total = sum(_approx_tokens(e["text"]) for e in entries
                    if e["id"] != exclude_id) + single
        if total > total_max_tokens:
            return (f"错误: 注入总量超限（约 {total} tokens > 聚合上限 "
                    f"{total_max_tokens}）——请先 /persistent remove 旧条目或锚点化")
        return ""

    def _cmd_persistent(ctx: Any, arg: str) -> CommandResult:
        """/persistent [list|show|add|set|remove]——会话级 CRUD。"""
        from deeparche.core.command_grammar import has_unclosed_quote, tokenize
        _tokens = tokenize(arg or "")
        if has_unclosed_quote(_tokens):
            ctx.emit("  引号未闭合——请补全引号后重试", _L_ERR)
            return CommandResult.user_error("unexpected_argument", "")
        parts = [t.value for t in _tokens]
        sub = parts[0].lower() if parts else ""
        rest = parts[1:]
        entries = ctx.context.list_persistent()

        if sub in ("", "list"):
            if "--ids" in rest:
                for e in entries:
                    ctx.emit(str(e["id"]), _L_INFO)
                return CommandResult.ok_result()
            if not entries:
                ctx.emit("  当前无持久化注入", _L_DIM)
                return CommandResult.ok_result()
            ctx.emit(f"  持久化注入（{len(entries)} 条）:", _L_DIM)
            for e in entries:
                lv = e.get("level", "user")
                txt = e["text"].replace(chr(10), " ")[:60]
                owner = (f" managed_by={e['managed_by']}"
                         if e.get("managed_by") else "")
                ctx.emit(f"  [Ⓟ {lv}] {txt}… ({e['id']}{owner})", _L_INFO)
            return CommandResult.ok_result()

        if sub == "show":
            eid = rest[0] if rest else ""
            if not eid:
                ctx.emit("  用法: /persistent show <id>", _L_DIM)
                return CommandResult.user_error("missing_value", "")
            target = next((e for e in entries if e["id"] == eid), None)
            if target is None:
                ctx.emit(f"  未找到注入: {eid}", _L_ERR)
                return CommandResult.user_error("not_found", "")
            owner = (f"  managed_by={target['managed_by']}"
                     if target.get("managed_by") else "")
            ctx.emit(f"  [Ⓟ {target.get('level', 'user')}] {eid}{owner}:",
                     _L_INFO)
            ctx.emit(str(target["text"]), _L_INFO)
            return CommandResult.ok_result()

        if sub == "add":
            text = " ".join(rest).strip()
            if not text:
                ctx.emit("  用法: /persistent add <文本>（user 级）", _L_DIM)
                return CommandResult.user_error("missing_value", "")
            err = _budget_error(entries, text)
            if err:
                ctx.emit(f"  {err}", _L_ERR)
                return CommandResult.user_error("budget_exceeded", "")
            eid = ctx.context.inject_persistent(text, level="user")
            ctx.emit(f"  已添加 [user] ({eid})——每条新 user 消息前缀；"
                     "随 session checkpoint 保存，`/save` 后 "
                     "`/sessions resume` 恢复",
                     _L_OK)
            return CommandResult.ok_result()

        if sub == "set":
            eid = rest[0] if rest else ""
            text = " ".join(rest[1:]).strip() if len(rest) > 1 else ""
            if not eid or not text:
                ctx.emit("  用法: /persistent set <id> <文本>", _L_DIM)
                return CommandResult.user_error("missing_value", "")
            target = next((e for e in entries if e["id"] == eid), None)
            if target is None:
                ctx.emit(f"  未找到注入: {eid}", _L_ERR)
                return CommandResult.user_error("not_found", "")
            if target.get("level") == "system":
                ctx.emit("  system 级注入只读——不可更新", _L_ERR)
                return CommandResult.user_error("read_only", "")
            if target.get("level") == "agent":
                ctx.emit("  agent 级注入由模型工具管理——命令不更新", _L_ERR)
                return CommandResult.user_error("read_only", "")
            err = _budget_error(entries, text, exclude_id=eid)
            if err:
                ctx.emit(f"  {err}", _L_ERR)
                return CommandResult.user_error("budget_exceeded", "")
            if ctx.context.update_persistent(eid, text):
                ctx.emit(f"  已更新 [user] ({eid})——保 id/顺序", _L_OK)
                return CommandResult.ok_result()
            return CommandResult.user_error("write_failed", "")

        if sub == "remove":
            force = "--force" in rest
            ids = [p for p in rest if p != "--force"]
            eid = ids[0] if ids else ""
            if not eid:
                ctx.emit("  用法: /persistent remove <id> [--force]", _L_DIM)
                return CommandResult.user_error("missing_value", "")
            target = next((e for e in entries if e["id"] == eid), None)
            if target is None:
                ctx.emit(f"  未找到注入: {eid}", _L_ERR)
                return CommandResult.user_error("not_found", "")
            if target.get("level") == "system":
                ctx.emit("  system 级注入只读——不可删除", _L_ERR)
                return CommandResult.user_error("read_only", "")
            owner = str(target.get("managed_by") or "")
            if owner and not force:
                ctx.emit(f"  注入 {eid} 由 {owner} 管理（managed_by={owner}）"
                         "——默认拒绝删除；确需删除请加 --force"
                         "（可能不可逆，后续可能被重新投影）", _L_ERR)
                return CommandResult.user_error("managed_by", "")
            if owner:
                ctx.emit(f"  ⚠ 强制删除托管注入 {owner}——该操作可能不可逆，"
                         "后续 reconcile 可能重新投影", _L_WARN)
            if ctx.context.remove_persistent_id(eid):
                ctx.emit(f"  已删除 [{target.get('level')}] "
                         f"{target['text'][:50]}", _L_OK)
                return CommandResult.ok_result()
            return CommandResult.user_error("write_failed", "")

        ctx.emit("  用法: /persistent list [--ids] | show <id> | "
                 "add <文本> | set <id> <文本> | remove <id> [--force]",
                 _L_ERR)
        return CommandResult.user_error("unknown_subcommand", "")

    from deeparche.core.command_grammar import A, F, G
    registry.add_command(CommandDef(
        "/persistent",
        "会话级注入 CRUD（list/show/add/set/remove；id 跨 resume 稳定）",
        _cmd_persistent,
        grammar=G(subs={
            "list": G(flags=(F("--ids",
                               exclusive_with_positionals=True),)),
            "show": G(positionals=(A("persistent_ids", name="id",
                                      required=True),)),
            "add": G(positionals=(A("none", name="text", free_text=True,
                                     required=True),)),
            "set": G(positionals=(A("persistent_ids", name="id",
                                     required=True),
                                   A("none", name="text", free_text=True,
                                     required=True))),
            "remove": G(positionals=(A("persistent_ids", name="id",
                                        required=True),),
                        flags=(F("--force"),)),
        }, label_source="persistent_args"),
    ))


def _do_add(ctx: Any, text: str, max_tokens: int, total_max_tokens: int,
            emit: Callable[[str], None] | None) -> str:
    """执行注入（单条/聚合预算校验 + agent 级 + 审计反馈）。"""
    text = (text or "").strip()
    if not text:
        return "错误: 注入内容为空"
    if _approx_tokens(text) > max_tokens:
        return (
            f"错误: 内容超限（约 {_approx_tokens(text)} tokens > 上限 "
            f"{max_tokens}）——persistent 应为摘要/锚点——请将完整内容写入"
            "文档（例如计划文件）并注入路径引用"
        )
    total = sum(_approx_tokens(e["text"]) for e in ctx.list_persistent())
    if total + _approx_tokens(text) > total_max_tokens:
        return (
            f"错误: 注入总量超限（约 {total + _approx_tokens(text)} tokens > "
            f"聚合上限 {total_max_tokens}）——请先移除旧条目或锚点化"
        )
    eid = ctx.inject_persistent(text, level="agent")
    if emit:
        emit(f"persistent_add: [{eid}] {text[:50]}")
    # 作用域口径（B5）：持久注入覆盖每条新 user 前缀；
    # 随 session checkpoint 落盘，/save 后 /sessions resume 恢复（不是重启即空）。
    return (f"已注入（id: {eid}——级别 agent）：每条新 user 消息前缀；"
            "随 session checkpoint 保存，`/save` 后 `/sessions resume` 恢复")


def _do_remove(ctx: Any, entry_id: str,
               emit: Callable[[str], None] | None) -> str:
    """执行移除（仅 agent 级——user/system 只读保护）。"""
    entry_id = (entry_id or "").strip()
    entries = ctx.list_persistent()
    target = next((e for e in entries if e["id"] == entry_id), None)
    if target is None:
        return (f"错误: 未找到注入 id: {entry_id}"
                f"（注入随 session checkpoint 保存；`/save` 后 `/sessions resume` 恢复）")
    owner = str(target.get("managed_by") or "")
    if owner:
        return (f"错误: 注入由 {owner} 管理——模型不可删除"
                "（用户可经 `/persistent remove <id> --force` 强制处理）")
    if target.get("level") not in _MANAGEABLE_LEVELS:
        return (f"错误: [{target.get('level')}] 级注入只读——模型不可删除"
                "（用户可经 /persistent remove 管理）")
    if ctx.remove_persistent_id(entry_id):
        if emit:
            emit(f"persistent_remove: [{entry_id}] {target['text'][:50]}")
        return f"已移除（id: {entry_id}）"
    return f"错误: 移除失败（id: {entry_id}）"
