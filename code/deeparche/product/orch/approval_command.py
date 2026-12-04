"""approval_command —— 审批的**命令式展示面**与总线同步桥（T3-P1 第 2 批）。

为什么需要它（用户裁定的缺口）：deeparche 被 **CLI 当任务子代理拉起**时没有 TTY，
既有 CLI 弹窗会判"非交互环境 → 拒绝" ⇒ **无人能批、只能自动 deny**（已实测）。
本模块给出两种**不依赖 TTY** 的作答方式，二者共用同一总线（路径单一）：

- `BusPresenter`：**同步桥**——`present(req)` = 发布到总线 + 等待；
  把它注册进 `ApprovalRegistry` 后，任何 ask 都能被**外部主体**（用户 / 主代理 /
  其他 agent）经命令作答。返回的决策即总线的决策（语义一致，不二次解释）。
- `cmd_pending` / `cmd_decide`：**异步决策侧**——`/pending` 列出待批，
  `/decide <id> allow|deny|remember` 作答（`O_EXCL` ⇒ **首答生效**）；
  `/decide … --as <agent_id>`（T3-P2）= 以**另一个 agent 的身份**作答——
  落审 `agent:<id>`，让"跨 agent 审批"在审计里可归属（同源禁止照旧）。

职责分离：本模块**不实现**审批策略（那是 `orch/approval`）、**不实现**总线
（那是 `product/orch/approval_api`）、**不进 messages**（旁路 ⇒ 缓存稳定）。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

from deeparche.core.command_grammar import CommandResult

from deeparche.product.orch.approval_api import (
    DECISIONS, KIND_COMMAND, REMEMBER, ApprovalDecision, ApprovalRequest,
    FileApprovalBus, allows_remember,
)
from deeparche.product.orch.approval_relay import answer_word, decide_as_agent


def _emit(ctx: Any, text: str, level: Any = None) -> None:
    """输出（duck-typing）：优先 `ctx.emit`（展示层注入），无则 print。

    不 import 展示层（分层：builtin/产品动作只以 duck typing 用 ctx——
    与 `CommandDef` 的既有约定一致）。
    """
    fn = getattr(ctx, "emit", None)
    if fn is None:
        print(text)
        return
    try:
        fn(text) if level is None else fn(text, level)
    except TypeError:
        fn(text)


def _work_dir_for(ctx: Any) -> str:
    """工作目录的唯一解析入口（来自 ctx——不发明目录、不读全局配置）。"""
    return getattr(ctx, "work_dir", "") or os.getcwd()


def _bus_for(ctx: Any) -> FileApprovalBus:
    """总线的唯一解析入口。"""
    return FileApprovalBus(_work_dir_for(ctx))


@dataclass
class BusPresenter:
    """同步桥：`present(req)` = 发布 + 等待总线决策（跨主体作答）。

    - `timeout_s` 缺省取 `req.timeout_s`（契约字段）；超时 → `timeout` 决策（枚举内），
      由调用方按安全默认（`default_on_timeout`，缺省 deny）处理；
    - `gc()` 在发布前顺手清理已决项（目录只留"进行中"）。
    """

    name: str = "bus"

    def present(self, req: ApprovalRequest) -> ApprovalDecision | None:
        bus = FileApprovalBus(req.work_dir or os.getcwd())
        bus.publish(req)
        try:
            bus.gc()
        except Exception:                                       # noqa: BLE001
            pass
        return bus.wait(req)


def _reason_lines(req: ApprovalRequest, indent: str) -> list[str]:
    """原因/简述两行（**与 TTY 面板逐字同措辞**——面板：`原因: …（系统判定）`、
    `简述: …（模型提供——仅供参考）`；空则不展示，不编造）。

    为什么必须是两行而不是合并：面板对"系统判定（可靠）"与"模型提供（仅供参考）"
    做了**来源区分**，合并会把这个区分抹掉——决策方就分不清哪句是系统说的。
    """
    out: list[str] = []
    if req.system_reason:
        out.append(f"{indent}原因：{req.system_reason}（系统判定）")
    if req.model_reason:
        out.append(f"{indent}简述：{req.model_reason}（模型提供——仅供参考）")
    return out


def render_request_lines(req: ApprovalRequest, *, indent: str = "  ",
                         extra_suffix: str = "",
                         include_identity: bool = True) -> list[str]:
    """待批请求的**展示行单源**（agent 面的"读侧"投影；与 TTY 面板同构）。

    为什么必须有它：TTY 弹窗面板（`cli/approval_ui._approval_dialog`）展示
    申请方/工具/参数/**风险**/**原因**/**简述**，而命令面此前只投影 id+工具+风险+请求方
    ⇒ 决策方看不到参数与原因（实测反馈："少了原因"、`风险=-`）。两侧同构不能靠
    "两边各写一遍"保证，只能靠**同一份渲染**——本函数即那一份。

    字段呈现规则与面板**逐条一致**（含"哪些行总打、哪些行只在有值时才打"）：
    - **按 `kind` 分流**（2026-10-17）：工具审批打"工具/参数/风险/原因/简述"；
      命令确认只打一行"确认：<那句问句>"——它没有工具维度（见下方分支注释）；
    - 工具/参数：总打（面板如此）；
    - 风险/原因/简述：仅在有值时打（空 = 未知，不编造）；
    - 申请方 + id + 等待上限：命令面必需（跨主体审批要能认出"谁的 ask"）。

    `include_identity`（C4 2026-10-16）：是否输出末行"申请方 + id + 等待上限"
    ——命令面（`/pending`）**需要**；**本地面板**（`cli/approval_ui` 的 TTY
    面板）**不需要**（就是当前进程在问，id/等待上限无意义）。加此开关后，
    面板与命令面**共用同一份渲染**（此前面板手拼 ⇒ 半角冒号 + 缺"原因"，
    而本函数 docstring 早已声称"与 TTY 面板同构"——声明与实现不符）。
    """
    lines = []
    if req.kind == KIND_COMMAND:
        # 命令确认（2026-10-17 工具/命令对齐）：与工具审批**同构**——工具是
        # "工具 + 参数"，命令是"**命令 + 参数**"（两者都由**分发点单源**提供，
        # 见 `CommandContext.command_name/command_arg`）；末行是那句问句。
        # 缺的维度**留空不伪造**（写 `工具：-` 会让决策方误以为在批一个工具）；
        # 也**不**走 `_reason_lines`：那句问句不是"系统判定原因"，加"（系统判定）"
        # 标签等于把命令自己写的确认语冒充成系统判定。
        if req.tool_name:
            lines.append(f"{indent}命令：{req.tool_name}")
        if req.args_display:
            lines.append(f"{indent}参数：{req.args_display}")
        lines.append(f"{indent}确认：{req.system_reason or '-'}")
    else:
        lines += [f"{indent}工具：{req.tool_name or '-'}",
                  f"{indent}参数：{req.args_display or '-'}"]
        if req.risk:
            lines.append(f"{indent}风险：{req.risk}")
        lines += _reason_lines(req, indent)
    wait = "无限等" if req.timeout_s is None else f"超时={int(req.timeout_s)}s"
    tail = f"{indent}申请方：{req.requester}   id={req.request_id}   {wait}"
    if extra_suffix:
        tail += f"   {extra_suffix}"
    if include_identity:
        lines.append(tail)
    return lines


def _pending_detail(ctx: Any, bus: FileApprovalBus, request_id: str) -> CommandResult:
    """`/pending <id>` —— 单条待批详情（工具 / 申请方 / 参数 / 等待时长）。

    数据面 = 总线 `get()`（**`cmd_decide` 判"该 id 是否存在"用的同一方法**——
    不另建查询，路径单一）。已决/已归档的 id ⇒ `get()` 返回 None ⇒ 可见提示
    （不静默，也不假装它还在待批）。
    """
    req = bus.get(request_id)
    if req is None:
        _emit(ctx, f"未找到待批 {request_id}——用 /pending 查看全部"
                   "（可能已决或已超时归档）", "err")
        return CommandResult.user_error("not_found", "")
    age = max(0.0, time.time() - float(req.created_at or 0))
    _emit(ctx, f"待批审批 {req.request_id}"
               f"（作答：/decide {req.request_id} allow|deny|remember）：")
    # 字段投影**复用列表的同一渲染**（`render_request_lines` + 同款等待时长措辞）
    for line in render_request_lines(req, indent="  ", extra_suffix=f"{age:.0f}s前"):
        _emit(ctx, line)
    return CommandResult.ok_result()


def cmd_pending(ctx: Any, arg: str) -> CommandResult:
    """/pending [<id>] —— 待批审批的命令式展示面（无参=列表；带 id=单条详情）。

    展示字段与 TTY 面板**同构**（`render_request_lines` 单源）：工具/参数/风险/原因/
    申请方 + id + 等待上限。缺字段留空——`风险=-` 只在发布侧确实没给风险行时出现
    （非 TTY 发布侧已从工具定义取风险行，见 `cli/approval_ui`）。

    子菜单补齐（2026-10-17）：加 `<id>` 位（详情，见 `_pending_detail`）；**无参
    路径逐字未变**（列表）。id 未找到 ⇒ 可见提示。
    """
    bus = _bus_for(ctx)
    # 读侧**先归档**（2026-10-10 实测）：此前只在"发布新 ask"时顺带 gc ⇒ 已批过的
    # 请求长期停留在待批列表（用户实测："已受理"之后 `/pending` 仍显示同一条）。
    # `/pending` 每次读盘（天然热更新，不需要重启）——归档 + `list_pending` 的
    # 终态过滤双管：前者让目录干净，后者保证**即使并发窗口内也已正确**。
    try:
        bus.gc()
    except Exception:                                            # noqa: BLE001
        pass
    parts = (arg or "").split()
    if parts == ["--ids"]:
        for r in bus.list_pending():
            _emit(ctx, r.request_id)
        return CommandResult.ok_result()
    if parts:
        return _pending_detail(ctx, bus, parts[0])
    pend = bus.list_pending()
    if not pend:
        _emit(ctx, "（无待批审批）")
        return CommandResult.ok_result()
    now = time.time()
    _emit(ctx, f"待批审批 {len(pend)} 条（作答：/decide <id> allow|deny|remember）：")
    for r in pend:
        age = now - float(r.created_at or now)
        for line in render_request_lines(r, indent="  ",
                                         extra_suffix=f"{age:.0f}s前"):
            _emit(ctx, line)
    return CommandResult.ok_result()


def cmd_decide(ctx: Any, arg: str) -> CommandResult:
    """/decide <id> allow|deny|remember [--as <agent_id>] —— 对某条待批作答（首答生效）。

    `--as <agent_id>`（T3-P2）：以**另一个 agent 的身份**作答——落审 `agent:<id>`，
    同源禁止（不得审自己的 ask）照旧生效。这是"跨 agent 审批"的**命令面入口**：
    deeparche 被 CLI 当任务子代理拉起时，用户 / 主代理 / 其他 agent 用本命令接住
    上浮的 ask，且"谁批的"在 audit.log 里可辨。
    缺省（不带 `--as`）= 人经命令作答，`decider="command"`——与改前逐字一致。
    """
    usage = "用法：/decide <request_id> allow|deny|remember [--as <agent_id>]"
    parts = (arg or "").split()
    as_id = ""
    if "--as" in parts:
        i = parts.index("--as")
        if i + 1 >= len(parts):
            _emit(ctx, usage, "err")
            return CommandResult.user_error("missing_value", "")
        as_id = parts[i + 1]
        parts = parts[:i] + parts[i + 2:]
    if len(parts) != 2:
        _emit(ctx, usage, "err")
        return CommandResult.user_error("missing_value", "")
    rid = parts[0]
    decision = answer_word(parts[1])
    if decision not in DECISIONS:
        _emit(ctx, f"未知作答 {parts[1]!r}——可选：allow / deny / remember"
                   "（或 允许 / 拒绝 / 记住）", "err")
        return CommandResult.user_error("invalid_choice", "")
    bus = _bus_for(ctx)
    req = bus.get(rid)
    if req is None:
        _emit(ctx, f"未找到待批 {rid}——用 /pending 查看（可能已决或已超时归档）",
              "err")
        return CommandResult.user_error("not_found", "")
    if decision == REMEMBER and not allows_remember(req):
        # 判据单源（`allows_remember`）：命令确认无"记住并允许"语义——**不写**
        # 决策文件（请求保持待批），并给出可见原因（**不静默当作 allow**）。
        _emit(ctx, f"未受理：{rid} 是命令确认——无「记住」语义"
                   f"（请用 allow 或 deny；「记住」只对工具审批有意义）", "err")
        return CommandResult.user_error("not_applicable", "")
    if as_id:
        # 跨 agent 作答：身份入决策（可归属）+ 同源可见拒绝（单源判据在 relay）
        _ok, msg = decide_as_agent(
            _work_dir_for(ctx), rid, parts[1], agent_id=as_id,
            note=f"via /decide --as by {getattr(ctx, 'actor', 'user')}")
        _emit(ctx, msg, None if _ok else "err")
        return (CommandResult.ok_result() if _ok
                else CommandResult.user_error("not_accepted", msg))
    ok = bus.decide(rid, decision, decider="command", note=f"via /decide by {getattr(ctx, 'actor', 'user')}")
    if ok:
        _emit(ctx, f"已受理：{rid} → {decision}（首答生效，后续作答将被忽略）")
        return CommandResult.ok_result()
    _emit(ctx, f"未受理：{rid} 已被更早的作答决定——用 /pending 复核", "err")
    return CommandResult.user_error("not_accepted", "")
