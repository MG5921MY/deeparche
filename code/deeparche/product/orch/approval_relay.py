"""approval_relay —— 跨 agent / 跨会话的审批转交与作答（T3-P2，产品层）。

为什么需要它（用户裁定的缺口，T3-c）
------------------------------------
deeparche 被**另一个 agent 用 CLI 拉起当任务子代理**时没有 TTY：ask 必须
**上浮**给"别人"接——用户、主代理（父 agent）、或**其他 agent**。T3-P1 已把
这条路打通到"文件总线 + 命令面"（`approval_api` + `approval_command`）；本模块
补的是**跨 agent 语义**，即三件在 P1 里尚缺的东西：

1. `AgentRelayPresenter`：把 ask **转交另一个 agent/会话**作答的展示方实现
   （注册进 `ApprovalRegistry` 即生效——"新增一种审批展示方式"不必改产品代码）；
2. **作答身份**：agent 作答必须**可归属**（`decider="agent:<id>"`），否则
   audit.log 里看不出"这件事是谁批的"——"跨 agent 审批"就不可观测；
3. **作答词表单源**：`ANSWER_WORDS` 一处定义，命令面 `/decide` 与程序化入口
   共用（此前词表只活在命令面内部，第二个入口必然抄一份 ⇒ 漂移）。

同源禁止不变（用户裁定 2026-10-10）
----------------------------------
**同一个 agent 不得审自己的 ask**——判据单源 `approval_api.same_source_forbidden`。
本模块**不重写判据**，只在两处调用它：
- 展示侧：`AgentRelayPresenter.present()` 若发现"要转交的正是自己"⇒ `None`
  （本次不接 ⇒ 注册表链式回退 ⇒ 全不接则安全默认 deny，**绝不静默放行**）；
- 作答侧：`decide_as_agent()` 拒绝同源并给出**可见原因**（不静默失败）。

职责分离：本模块不做审批策略（`orch/approval`）、不实现总线
（`product/orch/approval_api`）、**不进 messages**（旁路 ⇒ system 前缀零变化）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from deeparche.product.orch.approval_api import (
    AGENT_PREFIX, APPROVE, DECISIONS, DENY, REMEMBER, REGISTRY, TIMEOUT,
    ApprovalDecision, ApprovalRequest, FileApprovalBus, agent_identity,
    allows_remember, same_source_forbidden,
)

#: 作答词表（**单源**）：命令面 `/decide` 与 agent 程序化作答共用。
#: 含中文简写——与飞书入站 `parse_decision` 同词表（跨展示面语义一致）。
ANSWER_WORDS = {
    "allow": APPROVE, "approve": APPROVE, "允许": APPROVE, "同意": APPROVE,
    "deny": DENY, "reject": DENY, "拒绝": DENY,
    "remember": REMEMBER, "记住": REMEMBER,
}

#: 非 agent 决策方的审计 approver 映射（**单源**）：总线 `decider` → audit.log `who`。
#: 未列出的写法**原样落审**（不编造——与 `normalize_decision` 同纪律）。
_AUDIT_APPROVER = {
    "command": "user", "host": "user", "cli": "user", "user": "user",
    "api": "api", "policy": "policy", "feishu": "feishu",
    "reviewer": "reviewer", "model_calls.reviewer": "reviewer",
}


def answer_word(word: str) -> str | None:
    """作答词 → 契约枚举（未知词 ⇒ `None`——调用方给**可见**错误，不猜）。"""
    w = str(word or "").strip()
    return ANSWER_WORDS.get(w.lower()) or ANSWER_WORDS.get(w)


def agent_decider(agent_id: str) -> str:
    """agent 身份的决策方写法（**单源**）：`<id>` ⇒ `agent:<id>`（已带前缀则原样）。

    为什么身份必须落到决策上：`same_source_forbidden` 认的是 agent 身份，
    审计要能回答"是谁批的"——两处都依赖这个写法唯一。
    """
    aid = str(agent_id or "").strip()
    if not aid:
        return ""
    return aid if aid.startswith(AGENT_PREFIX) else f"{AGENT_PREFIX}{aid}"


def audit_approver_for(dec: ApprovalDecision) -> str:
    """总线决策 → 审计 `approver`（跨 agent 作答**可辨**）。

    此前非 TTY 路径恒写 `approver="user"`：人工经 `/decide` 与**另一个 agent**
    作答在 audit.log 里长得一样 ⇒ "谁批的"不可查（T3-P2 修）。

    取值：agent 身份**原样**（`agent:<id>`）；超时/无人接手 ⇒ `system`
    （与子代理侧既有约定一致）；其余按 `_AUDIT_APPROVER` 归一。
    """
    who = str(dec.decider or "").strip()
    if dec.decision == TIMEOUT or who in ("", "none"):
        return "system"
    if agent_identity(who) is not None:
        return who
    return _AUDIT_APPROVER.get(who, who)


@dataclass
class AgentRelayPresenter:
    """把 ask **转交另一个 agent / 会话**作答的展示方（`ApprovalPresenter` 实现）。

    - `agent_id`：预期决策方的 agent 身份（`decider` 记为 `agent:<id>`）。
      缺省空 = 不限定是谁（等价于"任意主体可答"的总线桥）。
    - `notify`：**通知旁路**（只通知、不决策）——例如 CLI 打印一行
      `[approval] pending <id> <tool>`、或向父 agent 会话投一条消息。
      异常被吞（通知失败不得阻断审批链）。
    - 决策读取仍走 `FileApprovalBus`（**单一决策路径**）——本类不解释决策，
      只搬运（语义一致：契约枚举即结论）。

    `present()` 返回 `None` = 本次不接（同源自审 / 委托方缺席）⇒ 注册表链式
    回退；全部不接 ⇒ 安全默认 `deny`。**绝不**因为"没有展示方"而放行。
    """

    agent_id: str = ""
    name: str = "agent-relay"
    notify: Callable[[ApprovalRequest], Any] | None = None
    work_dir: str = ""

    def present(self, req: ApprovalRequest) -> ApprovalDecision | None:
        who = agent_decider(self.agent_id)
        if who and same_source_forbidden(req.requester, who):
            return None            # 同源自审：本次不接（链式回退，不静默放行）
        wd = self.work_dir or req.work_dir or os.getcwd()
        bus = FileApprovalBus(wd)
        bus.publish(req)
        try:
            bus.gc()
        except Exception:                                       # noqa: BLE001
            pass
        if self.notify is not None:
            try:
                self.notify(req)
            except Exception:                                   # noqa: BLE001
                pass
        dec = bus.wait(req)
        if who and dec.decider and same_source_forbidden(req.requester, dec.decider):
            return None            # 兜底（总线层已拦；此处保持"呈现方不越权"）
        return dec


def resolve_decision(req: ApprovalRequest, *,
                     agent_id: str = "") -> ApprovalDecision:
    """取决策：**注册点优先**，无人注册则回退总线同步桥（T3-P1 缺省行为）。

    为什么要有回退：`ApprovalRegistry` 是**插件点**（第三方/渠道注册更高优先级的
    展示方）；一个展示方都没注册时，缺省语义必须是"发布 + 等外部主体作答"，
    而不是注册表的"全不接 ⇒ deny"——否则 CLI 非 TTY 路径会从"等人答"退化成
    "立即拒绝"（这是语义回归，不是安全默认）。
    """
    if agent_id:
        REGISTRY.register("agent-relay",
                          AgentRelayPresenter(agent_id=agent_id), priority=0)
    if REGISTRY.list():
        return REGISTRY.resolve(req)
    bus = FileApprovalBus(req.work_dir or os.getcwd())
    bus.publish(req)
    try:
        bus.gc()
    except Exception:                                           # noqa: BLE001
        pass
    return bus.wait(req)


def pending_for_agent(work_dir: str | os.PathLike[str],
                      agent_id: str) -> list[ApprovalRequest]:
    """该 agent **可批**的待批列表（**剔除自己的 ask**——自审在读侧不可达）。"""
    who = agent_decider(agent_id)
    out: list[ApprovalRequest] = []
    for r in FileApprovalBus(work_dir).list_pending():
        if who and same_source_forbidden(r.requester, who):
            continue
        out.append(r)
    return out


def decide_as_agent(work_dir: str | os.PathLike[str], request_id: str,
                    word: str, *, agent_id: str,
                    note: str = "") -> tuple[bool, str]:
    """agent 作答入口（程序化面）：返回 `(是否受理, 可见原因)`。

    链路：词表归一 → **同源可见拒绝** → `FileApprovalBus.decide`（单一决策
    路径、首答生效）。为什么返回原因而不是 `bool`：agent 是**程序化调用方**，
    "你没资格批这条" 必须可读（否则 agent 只会看到静默失败）。
    """
    who = agent_decider(agent_id)
    if not who:
        return False, "缺少 agent 身份：跨 agent 审批必须可归属（agent_id）"
    decision = answer_word(word)
    if decision not in DECISIONS:
        return False, (f"未知作答 {word!r}——可选：allow / deny / remember"
                       "（或 允许 / 拒绝 / 记住）")
    bus = FileApprovalBus(work_dir)
    req = bus.get(request_id)
    if req is None:
        return False, f"未找到待批 {request_id}（可能已决或已超时归档）"
    if decision == REMEMBER and not allows_remember(req):
        # 判据单源（`allows_remember`）：命令确认无"记住并允许"语义——**不写**
        # 决策文件（请求保持待批），并给出**可见原因**（agent 是程序化调用方，
        # 静默失败会让它反复重试同一个错）。
        return False, (f"未受理：{request_id} 是命令确认——无「记住」语义"
                       f"（请用 allow 或 deny）")
    if same_source_forbidden(req.requester, who):
        return False, (f"同源禁止：{who} 不得审批自己发起的请求"
                       f"（请求方 {req.requester}）")
    if bus.decide(request_id, decision, decider=who, note=note):
        return True, f"已受理：{request_id} → {decision}（{who}，首答生效）"
    return False, f"未受理：{request_id} 已被更早的作答决定（首答生效）"


__all__ = [
    "ANSWER_WORDS", "AgentRelayPresenter", "agent_decider", "answer_word",
    "audit_approver_for", "decide_as_agent", "pending_for_agent",
    "resolve_decision",
]
