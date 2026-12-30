#!/usr/bin/env python3
"""非 TTY 工具审批走审批总线的测试（T3-P1 补测——2026-10-10）。

被测主体：`product/cli/approval_ui.py::resolve_confirm_interactive` 的**非 TTY
早返回分支**（`_bus_approve`）。该分支原先只有红绿端到端实测覆盖
（`.tmp/r0_t3p1c_redgreen.py`），无单测——本文件补上，使"实测发现的缺陷"
（见下）变成**可回归**的断言。

为什么必须有这些断言（三条教训）
------------------------------------
1. **决策必须投递**：早返回曾跳过 `(resolve or loop.resolve_confirm)(_dec)`
   ⇒ 审批 approve 了但工具仍 `PERMISSION_DENIED`。故断言钩子收到决策。
2. **默认永不超时**（T3-P2 用户裁定 2026-10-10——审批是"等人/等别的 agent 作答"，
   渠道能力矩阵单源：CLI 渠道"无限等（进程内——无超时语义）"）⇒ 断言缺省时
   发布出去的请求 `timeout_s is None` 且**迟到的作答仍被采信**。
   超时只在**显式配置**处存在（渠道侧：飞书 300s / webui toml；
   本路径 = `DACH_APPROVAL_TIMEOUT_S`>0）⇒ 单独断言显式超时落 `deny`。
3. **带 TTY 不接总线**：TTY 路径面板/弹窗/审计**逐字不变**（0 回归）⇒ 反向
   断言：TTY 下总线目录**从未被创建**。

覆盖
----
- 非 TTY ⇒ 请求发布到 `<work_dir>/.deeparche/approvals/requests/`（外部主体可发现）；
- 外部主体作答 `approve` ⇒ 返回 `approve` 且**经钩子单源投递**；
- `remember` 原样映射；**默认永不超时**（迟到的作答仍采信）；
  只有**显式配置** `DACH_APPROVAL_TIMEOUT_S` 才超时 ⇒ `deny`（渠道侧语义）；
- `resolve` 钩子优先于 `loop.resolve_confirm`（子代理路径）；
- 审计同源：决策落 `<work_dir>/.deeparche/audit.log`（`audited_decision` 单点）；
- 反向：TTY 下不触碰总线。

运行：python tests/test_approval_cli_bus.py
"""

import io
import json
import os
import sys
import threading
import time

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.orch.approval import audit_path                 # noqa: E402
from deeparche.product.orch.approval_api import (                      # noqa: E402
    APPROVE, CANCELLED, DENY, KIND_TOOL, REMEMBER, ApprovalDecision,
    ApprovalRequest, FileApprovalBus,
)


class _Stream(io.StringIO):
    """伪流：`tty` 决定 `isatty()`；同时吞掉审批提示打印（测试零噪音）。"""

    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:      # type: ignore[override]
        return self._tty


class _Ev:
    """最小 confirm 事件（duck typing——与 loop 产出的 StreamEvent 同字段面）。"""

    def __init__(self, tool_name: str = "shell_execute",
                 arguments: str = '{"command": "echo hi"}',
                 reason: str = "策略判定需要审批",
                 request_id: str = "") -> None:
        self.tool_name = tool_name
        self.tool_arguments = arguments
        self.reason = reason
        self.tool_call_id = "call-test"
        self.request_id = request_id or f"req-{time.time_ns()}"
        from deeparche.core.call_grant import canonical_args_hash
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
        self.args_hash = canonical_args_hash(tool_name, args or {})


class _Loop:
    """记录决策投递（`loop.resolve_confirm` = 主代理回合的投递单源）。

    `tools = None`：TTY 路径经 `_approval_from_event` 读 `loop.tools` 取工具定义
    格式化风险行——哑 loop 给 None 即"工具定义未知"（与真实 loop 缺该工具的语义
    一致：风险行留空，不编造）。
    """

    def __init__(self) -> None:
        self.decisions: list[str] = []
        self.tools = None

    def resolve_confirm(self, decision: str) -> None:
        self.decisions.append(decision)


def _ws() -> str:
    return scratch_path("t3aprcli_")


def _answer_when_published(wd: str, answer: tuple[str, str],
                           deadline_s: float = 10.0) -> None:
    """扮演**外部主体**（用户 / 主代理 / 其他 agent）：看到待批即作答。"""
    bus = FileApprovalBus(wd)
    end = time.time() + deadline_s
    while time.time() < end:
        pending = bus.list_pending()
        if pending:
            bus.decide(pending[0].request_id, answer[0], decider=answer[1])
            return
        time.sleep(0.02)


def _capture_then_answer(wd: str, sink: list, *, delay_s: float = 0.0,
                         answer: tuple[str, str] = (APPROVE, "agent:late-agent"),
                         deadline_s: float = 20.0) -> None:
    """记录已发布的请求（供断言契约字段），可**延迟**作答。

    `delay_s > 0` 用来证明"默认无限等"：迟到的作答仍被采信，
    没有被"提前 deny"截断（旧默认 120s 时该延迟区分不出来，故同时直接断言
    发布出去的 `timeout_s is None`）。
    """
    bus = FileApprovalBus(wd)
    end = time.time() + deadline_s
    while time.time() < end:
        pend = bus.list_pending()
        if pend:
            sink.append(pend[0])
            if delay_s:
                time.sleep(delay_s)
            bus.decide(pend[0].request_id, answer[0], decider=answer[1])
            return
        time.sleep(0.02)


def _drive(wd: str, ev: _Ev, *, tty: bool = False,
           answer: tuple[str, str] | None = None,
           timeout: float | None = None, source: str = "主代理",
           resolve=None, loop: _Loop | None = None,
           pass_work_dir: bool = True, capture: list | None = None
           ) -> tuple[str, _Loop]:
    """在受控 TTY 判定下调用审批单源，返回 (决策, loop)。

    `answer` 非空 ⇒ 另起线程扮演外部主体作答（跨进程语义在单进程内等价模拟：
    双方只经**文件总线**通信，不共享内存对象）。

    `pass_work_dir=False` ⇒ 按**真实 CLI 的调用形态**不传 `work_dir`（此时单源
    走解析单源 `resolve_work_dir()` = `os.getcwd()`）——该形态是回归的必经之路：
    早返回分支里多余的局部 import 会把模块级同名符号变成局部名，使 TTY 路径
    末尾的 `work_dir or resolve_work_dir()` 抛 `UnboundLocalError`。
    """
    from deeparche.product.cli import approval_ui as aui

    loop = loop if loop is not None else _Loop()
    stream = _Stream(tty)
    if capture is not None:
        capture.append(stream)   # 供断言"发布侧打印了什么"（同构回归用）
    orig_in, orig_out = sys.stdin, sys.stdout
    old_to = os.environ.get("DACH_APPROVAL_TIMEOUT_S")
    sys.stdin = sys.stdout = stream          # type: ignore[assignment]
    # 显式决定超时语义（`None` ⇒ 置空 = 无限等）——不依赖调用方 shell 的环境，
    # 否则"默认永不超时"的断言会被外部残留的 DACH_APPROVAL_TIMEOUT_S 破坏。
    os.environ["DACH_APPROVAL_TIMEOUT_S"] = "" if timeout is None else str(timeout)
    got: list[str] = []
    th: threading.Thread | None = None
    try:
        if answer is not None:
            th = threading.Thread(target=_answer_when_published,
                                  args=(wd, answer), daemon=True)
            th.start()
        got.append(aui.resolve_confirm_interactive(
            ev, loop, source=source, work_dir=(wd if pass_work_dir else None),
            resolve=resolve))
    finally:
        sys.stdin, sys.stdout = orig_in, orig_out
        if old_to is None:
            os.environ.pop("DACH_APPROVAL_TIMEOUT_S", None)
        else:
            os.environ["DACH_APPROVAL_TIMEOUT_S"] = old_to
        if th is not None:
            th.join(timeout=10)
    return got[0], loop


def test_non_tty_publishes_and_external_answer_is_delivered():
    """非 TTY：外部主体经总线作答 ⇒ 决策返回**且投递**（含审计同源）。"""
    wd = _ws()
    dec, loop = _drive(wd, _Ev(), answer=(APPROVE, "command:external-agent"),
                       timeout=10)
    assert dec == "approve", dec
    assert loop.decisions == ["approve"], \
        f"决策必须经投递单源回传（实测教训：漏投递 ⇒ 工具仍 PERMISSION_DENIED）：{loop.decisions}"
    log = audit_path(wd)
    assert log.is_file(), f"决策应落审计（audited_decision 单点）：{log}"
    text = log.read_text(encoding="utf-8", errors="replace")
    assert "approve" in text and "shell_execute" in text, text
    # 总线落点在 work_dir 下（路径单一）且请求/决策**确经文件总线**
    bus = FileApprovalBus(wd)
    assert bus.root.is_dir(), "总线目录应在 <work_dir>/.deeparche/approvals"
    dec_files = sorted(bus.decisions_dir.glob("*.json"))
    assert dec_files, "外部主体的决策应落在总线 decisions/（而非内存直传）"
    dec = ApprovalDecision.from_json(dec_files[0].read_bytes())
    assert dec.decision == "approve" and dec.decider == "command:external-agent", dec
    # 读侧语义：已决的 ask **不再是待批**（2026-10-10：此前会长期滞留在列表里）
    assert bus.list_pending() == [], "已决的 ask 不该仍算待批"
    print("✅ 非 TTY 总线（外部主体作答 → 决策返回 + 投递单源 + 审计同源）")


def test_non_tty_default_never_times_out():
    """**默认永不超时**（T3-P2 用户裁定 2026-10-10）——与渠道能力矩阵单源。

    CLI 渠道的既定语义是"无限等（进程内——无超时语义）"；P1 曾给非 TTY 路径加了
    120s 默认超时（与本设计相悖）。本用例钉住三件事：
    ① 未设 `DACH_APPROVAL_TIMEOUT_S` ⇒ 发布出去的请求 `timeout_s is None`（无限等）；
    ② 迟到的作答仍被采信（不被"提前 deny"截断）；
    ③ 安全默认字段仍在（`default_on_timeout=deny`——只在显式配置超时时用得上）。
    """
    wd = _ws()
    seen: list = []
    th = threading.Thread(target=_capture_then_answer, args=(wd, seen),
                          kwargs={"delay_s": 1.5}, daemon=True)
    th.start()
    dec, loop = _drive(wd, _Ev(), loop=_Loop())      # 不设 env ⇒ 无限等
    th.join(timeout=10)
    assert dec == "approve", f"迟到的作答应被采信（默认无限等）：{dec}"
    assert loop.decisions == ["approve"], loop.decisions
    assert seen, "应观察到已发布的请求"
    req = seen[0]
    assert req.timeout_s is None, \
        f"默认必须无限等（timeout_s=None）——渠道矩阵：CLI 无超时语义：{req.timeout_s!r}"
    assert req.default_on_timeout == "deny", \
        "安全默认字段仍在（只在显式配置超时时用得上）"
    # 审计里落的是**真实作答**（approve），不是超时决策
    from deeparche.product.orch.approval_api import ApprovalDecision as _D
    audit_file = FileApprovalBus(wd).audit_dir / f"{req.request_id}.jsonl"
    assert audit_file.is_file(), "决策应落总线审计（单源）"
    import json as _json
    payload = _json.loads(audit_file.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert payload["decision"]["decision"] == APPROVE, \
        f"未超时 ⇒ 审计决策必须是 approve（不得是 timeout）：{payload['decision']}"
    assert _D.from_json(_json.dumps(payload["decision"])).decider == "agent:late-agent"
    print("✅ 默认永不超时（发布即 timeout_s=None；迟到作答仍采信；审计非 timeout）")


def test_non_tty_explicit_timeout_keeps_status_and_never_hangs():
    """**显式配置**才有超时（渠道侧语义）：timeout 保真，不降级 deny。"""
    wd = _ws()
    t0 = time.time()
    dec, loop = _drive(wd, _Ev(), timeout=0.4)
    elapsed = time.time() - t0
    assert dec == "timeout", f"显式超时必须保留 timeout 状态：{dec}"
    assert loop.decisions == ["timeout"], loop.decisions
    assert elapsed < 20.0, f"超时不得退化成永久挂起（实测 {elapsed:.1f}s）"
    assert "timeout" in audit_path(wd).read_text(encoding="utf-8",
                                                 errors="replace")
    print(f"✅ 显式超时（0.4s → timeout + 投递 + 审计；实测 {elapsed:.2f}s）")


def test_non_tty_remember_maps_verbatim():
    """`remember` 语义原样回传（会话内同类放行——三值枚举不丢）。"""
    wd = _ws()
    dec, loop = _drive(wd, _Ev(), answer=(REMEMBER, "command:other"), timeout=10)
    assert dec == "remember", dec
    assert loop.decisions == ["remember"], loop.decisions
    print("✅ 非 TTY remember（原样映射回传，三值语义不漂移）")


def test_resolve_hook_takes_precedence_over_loop():
    """子代理路径：`resolve` 钩子优先（决策投给所属 manager，不走 loop）。"""
    wd = _ws()
    seen: list[str] = []
    loop = _Loop()
    dec, _ = _drive(wd, _Ev(), answer=(APPROVE, "command:external-agent"),
                    timeout=10, resolve=lambda d: seen.append(d), loop=loop)
    assert dec == "approve" and seen == ["approve"], (dec, seen)
    assert loop.decisions == [], \
        f"给了 resolve 钩子就不应再投给 loop.resolve_confirm：{loop.decisions}"
    print("✅ 投递单源（resolve 钩子优先于 loop.resolve_confirm——子代理路径）")


def test_tty_path_does_not_touch_bus():
    """反向保证：带 TTY ⇒ **不进入总线分支**（既有面板/弹窗/审计路径逐字不变）。

    本用例**不传 `work_dir`**（= 真实 CLI 的调用形态；此前仅传 `work_dir` 会让
    `work_dir or resolve_work_dir()` 短路求值，从而**掩盖**下面这个已实测的回归：
    早返回分支里多余的局部 `from … import resolve_work_dir` 把模块级同名符号
    变成**局部名** ⇒ TTY 路径末尾求值 `resolve_work_dir()` 抛
    `UnboundLocalError`（S2 交互闸门实测命中，`error: cannot access local
    variable 'resolve_work_dir'`）。
    """
    from deeparche.product.cli import approval_ui as aui

    wd = _ws()
    cwd0 = os.getcwd()
    orig = aui._approval_dialog
    aui._approval_dialog = lambda *a, **k: "deny"      # 不真弹窗（替代按键盘）
    try:
        os.chdir(wd)          # work_dir 缺省 ⇒ 解析单源落 cwd（隔离在 scratch 内）
        dec, loop = _drive(wd, _Ev(), tty=True, pass_work_dir=False)
    finally:
        os.chdir(cwd0)
        aui._approval_dialog = orig
    assert dec == "deny" and loop.decisions == ["deny"], (dec, loop.decisions)
    assert not FileApprovalBus(wd).root.exists(), \
        "TTY 路径不得触碰审批总线（0 回归的机械保证）"
    assert "deny" in audit_path(wd).read_text(encoding="utf-8",
                                              errors="replace"), \
        "TTY 路径仍须写审计（与改前一致）"
    print("✅ TTY 反向保证（不触碰总线；审计照旧——面板/弹窗路径逐字未变）")


def test_published_request_matches_panel_and_pending_projection():
    """**发布侧与 TTY 面板同源** + 命令面投影同构（实测反馈缺口的回归锁）。

    实测缺口（用户贴出的面板对照）：TTY 面板有 申请方/工具/**参数**/风险/**原因**，
    而 agent 面 `风险=-`、无参数、**无原因** ⇒ 决策方看不到"批什么 / 为什么批"。
    本用例钉三件事（值级断言，不耦合文案）：
    ① 发布出去的请求 `risk` 来自**工具定义**（`tool_risk.risk_line` 单源——面板的同一条）；
    ② `args_display` 走**同一格式化**（`command: echo hi`，而不是 dict repr）；
    ③ `system_reason` 落进请求，且 `/pending` / 发布侧提示**都投影出来**。
    """
    from types import SimpleNamespace

    from deeparche.product.orch.approval_command import (cmd_pending,
                                                         render_request_lines)
    from deeparche.product.orch.tool_risk import risk_line

    wd = _ws()
    tool_def = SimpleNamespace(risk_level="medium", executes_code=True,
                               read_only=False, writes_local=False,
                               network_access=False)
    loop = _Loop()
    loop.tools = SimpleNamespace(get=lambda name: tool_def)     # 面板取值同源
    sink: list = []
    cap: list = []
    th = threading.Thread(target=_capture_then_answer, args=(wd, sink),
                          kwargs={"answer": (APPROVE, "agent:panel-parity")},
                          daemon=True)
    th.start()
    dec, _ = _drive(wd, _Ev(), loop=loop, capture=cap)
    th.join(timeout=10)
    assert dec == "approve", dec
    req = sink[0]
    assert req.risk == risk_line(tool_def) and req.risk, \
        f"风险行必须与面板同源（来自工具定义）：{req.risk!r}"
    assert req.args_display == "command: echo hi", \
        f"参数须走面板同一格式化：{req.args_display!r}"
    assert req.system_reason, "系统判定原因不得丢（面板有『原因』行）"
    hint = cap[0].getvalue() if cap else ""
    for value in (req.args_display, req.risk, req.system_reason):
        assert value in hint, f"发布侧提示须展示该字段：{value!r} 不在 {hint[-200:]!r}"

    # 命令面投影（同一渲染函数）：`/pending` 必须把参数/风险/原因都打出来
    renders = "\n".join(render_request_lines(req))
    for value in (req.args_display, req.risk, req.system_reason, req.requester):
        assert value in renders, f"`/pending` 投影缺字段：{value!r}\n{renders}"
    lines: list = []
    ctx = SimpleNamespace(work_dir=wd, lines=lines,
                          emit=lambda t, level="info": lines.append(t))
    # `/pending` 投影检查用**新发布**的请求：上面那条已被判终态（已决）⇒ 按新语义
    # 不再是待批（这正是本批修复的语义，不能再用它验证投影）。
    rid2 = "apr-projection-2"
    bus = FileApprovalBus(wd)
    bus.publish(ApprovalRequest(request_id=rid2, kind=KIND_TOOL,
                                tool_name=req.tool_name,
                                created_at=time.time(),
                                args_display=req.args_display, risk=req.risk,
                                system_reason=req.system_reason,
                                model_reason=req.model_reason,
                                requester=req.requester, work_dir=wd,
                                timeout_s=None))
    cmd_pending(ctx, "")
    text = "\n".join(lines)
    for value in (req.args_display, req.risk, req.system_reason, rid2):
        assert value in text, f"/pending 输出缺 {value!r}\n{text}"
    print("✅ 发布侧/命令面与 TTY 面板同构（风险行·参数格式化·原因——单源投影）")


def test_decided_request_leaves_pending_immediately():
    """**已批的 ask 立刻从 `/pending` 消失**（用户实测缺口的热更新回归锁）。

    现象（2026-10-10）：`/decide … allow` 返回"已受理"后，`/pending` 仍显示同一条
    （`215s前`）且此后永不消失——因为归档只在"发布新 ask"时顺带做，读侧不判终态。
    本用例走**命令面**（`/decide` → `/pending`）钉住：读侧每次都反映当前状态。
    """
    from types import SimpleNamespace

    from deeparche.product.orch.approval_command import cmd_decide, cmd_pending

    wd = _ws()
    bus = FileApprovalBus(wd)
    rid = "apr-settled-1"
    bus._ensure()                                                # noqa: SLF001
    bus.publish(ApprovalRequest(request_id=rid, kind=KIND_TOOL,
                                tool_name="shell_execute",
                                created_at=time.time(), args_display="command: echo hi",
                                risk="medium | 执行代码", system_reason="需要审批",
                                requester="主代理", work_dir=wd, timeout_s=None))
    lines: list = []
    ctx = SimpleNamespace(work_dir=wd, lines=lines,
                          emit=lambda t, level="info": lines.append(t))

    cmd_pending(ctx, "")
    assert rid in "\n".join(lines), f"未决时应列出：{lines}"

    lines.clear()
    cmd_decide(ctx, f"{rid} allow --as reviewer-agent")
    assert any("已受理" in ln for ln in lines), lines

    lines.clear()
    cmd_pending(ctx, "")
    text = "\n".join(lines)
    assert rid not in text, f"已批后不得再列在待批（用户实测缺口）：{text}"
    assert "无待批审批" in text, text
    print("✅ 已批的 ask 立刻离开 `/pending`（读侧判终态 + 归档；无需重启）")


def test_presenter_local_in_non_tty_refuses_visibly():
    """显式 `local` + 非 TTY ⇒ **可见拒绝**（不静默降级到 bus，也不触碰总线）。

    这是"显式档位"的核心价值：用户声明了 local，环境却不支持 ⇒ 报错并给出正确用法，
    而不是按环境悄悄改用另一种交互（那正是被禁止的隐含双路）。
    """
    from deeparche.product.orch import approval_presenters as pres

    wd = _ws()
    pres.set_presenter(wd, pres.PRESENTER_LOCAL)
    cap: list = []
    try:
        dec, loop = _drive(wd, _Ev(), capture=cap)
    finally:
        pres.clear_presenter(wd)
    text = cap[0].getvalue() if cap else ""
    assert dec == "deny", f"显式 local 在非 TTY 下应按安全默认拒绝：{dec}"
    assert loop.decisions == ["deny"], loop.decisions
    assert "[approval].presenter" in text and "/approval presenter bus" in text, \
        f"拒绝必须给出正确用法（可见）：{text[-200:]!r}"
    assert not FileApprovalBus(wd).root.exists(), \
        "显式 local 被拒时**不得**偷偷走总线（那就成了静默降级）"
    print("✅ 显式 local + 非 TTY ⇒ 可见拒绝（给正确用法；不静默降级、不触碰总线）")


def test_presenter_bus_routes_in_tty_session():
    """显式 `bus` ⇒ **TTY 会话也走总线**（"执行过程中交给另一个 agent 批"的入口）。

    这是本批新增的能力：交互会话里把审批交给外部主体（另一终端/agent）——
    ask 发布到总线、由外部作答；本会话不弹窗（`_approval_dialog` 不应被调用）。
    """
    from deeparche.product.orch import approval_presenters as pres
    from deeparche.product.cli import approval_ui as aui

    wd = _ws()
    pres.set_presenter(wd, pres.PRESENTER_BUS)
    called: list = []
    orig = aui._approval_dialog
    aui._approval_dialog = lambda *a, **k: called.append(1) or "deny"
    try:
        dec, loop = _drive(wd, _Ev(), tty=True,
                           answer=(APPROVE, "agent:tty-parity"))
    finally:
        pres.clear_presenter(wd)
        aui._approval_dialog = orig
    assert dec == "approve", f"TTY + bus 档应取总线决策：{dec}"
    assert loop.decisions == ["approve"], loop.decisions
    assert not called, "bus 档下不得弹本地面板/弹窗（否则还是隐含双路）"
    print("✅ 显式 bus + TTY ⇒ 走总线（不弹窗；外部主体作答后本会话继续）")


def _run_real_approval_case(wd: str, answer: tuple[str, str] | None,
                            timeout: float | None) -> tuple:
    """真实 loop + scope service + 真 bus 的审批一轮（M1.2c 同场）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tool_host import ToolHost
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.product.cli import approval_ui as aui
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    state = {"runs": 0, "call": 0}

    class _LLM:
        def stream(self, messages, tools=None, capabilities=None):
            state["call"] += 1
            if state["call"] == 1:
                yield _SE(type="tool_call", tool_call={
                    "id": "call-real", "name": "probe",
                    "arguments": {"x": 7}})
                yield _SE(type="done")
            else:
                yield _SE(type="text", delta="done")
                yield _SE(type="done", content="done")

    def _probe(x):
        state["runs"] += 1
        return "ran"

    registry = ToolRegistry()
    registry.add(name="probe", description="probe",
                 parameters={"type": "object",
                             "properties": {"x": {"type": "integer"}}},
                 fn=_probe)
    from deeparche.core.context import SystemPromptSpec
    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    svc = ScopedApprovalPending(session_id="s-real", work_dir=wd, context=ctx)
    loop = AgentLoop(llm=None, context=ctx, tools=registry,
                     safety_checker=lambda name, resources: ("ask", "需审批"),
                     approval=svc, max_turns=4)
    loop.llm = _LLM()

    confirms = []
    tool_results = []
    old_timeout = os.environ.get("DACH_APPROVAL_TIMEOUT_S")
    os.environ["DACH_APPROVAL_TIMEOUT_S"] = (
        "" if timeout is None else str(timeout))
    try:
        for ev in loop.run_stream("go"):
            if ev.type == "confirm_request":
                confirms.append(ev)
                th = None
                if answer is not None:
                    th = threading.Thread(target=_answer_when_published,
                                          args=(wd, answer), daemon=True)
                    th.start()
                stream = _Stream(False)
                orig_in, orig_out = sys.stdin, sys.stdout
                sys.stdin = sys.stdout = stream
                try:
                    aui.resolve_confirm_interactive(
                        ev, loop, work_dir=wd)
                finally:
                    sys.stdin, sys.stdout = orig_in, orig_out
                    if th is not None:
                        th.join(timeout=10)
                # CLI bus 发布的 request 必须复用 service/loop 的同一 id/hash
                req = FileApprovalBus(wd).get(ev.request_id)
                assert req is not None, "CLI bus 必须发布同一 request_id"
                assert req.request_id == ev.request_id
                assert req.args_hash == ev.args_hash
            elif ev.type == "tool_result":
                tool_results.append(ev)
    finally:
        if old_timeout is None:
            os.environ.pop("DACH_APPROVAL_TIMEOUT_S", None)
        else:
            os.environ["DACH_APPROVAL_TIMEOUT_S"] = old_timeout

    apr = [e for e in ctx.events if e.kind == "sys_approval"]
    assert len(apr) == 2, [e.payload for e in apr]
    assert apr[0].payload["status"] == "requested"
    assert apr[1].payload["status"] in {
        "approved", "denied", "timeout", "cancelled"}
    assert apr[0].payload["request_id"] == apr[1].payload["request_id"]
    assert apr[0].payload["args_hash"] == apr[1].payload["args_hash"]
    assert svc.list_pending() == []
    assert FileApprovalBus(wd).list_pending() == []
    audit_text = audit_path(wd).read_text(encoding="utf-8", errors="replace")
    _rid = apr[0].payload["request_id"]
    assert _rid in audit_text
    # C1 OUT-000158：同一 request_id 的业务审计必须恰好 1 条
    assert sum(_rid in ln for ln in audit_text.splitlines()) == 1, \
        f"同一 request_id 业务 audit 应恰好 1 条：{audit_text}"
    return confirms[0], tool_results, state["runs"], apr[1].payload["status"]





def test_scope_close_wakes_waiting_bus_approval():
    """M1.3b：等待中的审批在 scope close 时被唤醒为 cancelled（不挂死）。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.orch.scope import SessionScope
    from deeparche.product.cli import approval_ui as aui
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    from deeparche.core.context import SystemPromptSpec
    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    runs = {"n": 0}
    registry = ToolRegistry()

    def _probe():
        runs["n"] += 1
        return "ran"

    registry.add(name="probe", description="probe",
                 parameters={"type": "object", "properties": {}}, fn=_probe)
    svc = ScopedApprovalPending(session_id="wake", work_dir=wd, context=ctx)
    scope = SessionScope(session_id="wake")
    scope.own("approval_pending", svc, closer=lambda s: s.close())
    scope.own("context", ctx)
    loop = AgentLoop(llm=None, context=ctx, tools=registry,
                     safety_checker=lambda n, r: ("ask", "需审批"),
                     approval=svc, max_turns=2)

    class _Ask:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield _SE(type="tool_call", tool_call={
                    "id": "wake-call", "name": "probe", "arguments": {}})
                yield _SE(type="done")
            else:
                yield _SE(type="text", delta="done")
                yield _SE(type="done", content="done")

    loop.llm = _Ask()
    confirms = []
    result = {}
    for ev in loop.run_stream("go"):
        if ev.type != "confirm_request":
            continue
        confirms.append(ev)

        def _ui():
            stream = _Stream(False)
            orig_in, orig_out = sys.stdin, sys.stdout
            sys.stdin = sys.stdout = stream
            try:
                result["d"] = aui.resolve_confirm_interactive(
                    ev, loop, work_dir=wd)
            finally:
                sys.stdin, sys.stdout = orig_in, orig_out

        th = threading.Thread(target=_ui, daemon=True)
        th.start()
        # 等 CLI bus 发布同一 request，再 scope.close 唤醒
        deadline = time.time() + 3
        while time.time() < deadline:
            if FileApprovalBus(wd).get(ev.request_id) is not None:
                break
            time.sleep(0.02)
        assert FileApprovalBus(wd).get(ev.request_id) is not None
        scope.close()
        th.join(timeout=3)
        assert not th.is_alive(), "scope.close 未唤醒审批等待"
        assert result.get("d") == "cancelled", result

    assert confirms
    assert runs["n"] == 0
    apr = [e for e in ctx.events if e.kind == "sys_approval"]
    assert [e.payload["status"] for e in apr] == ["requested", "cancelled"], apr
    assert svc.list_pending() == []
    print("✅ scope.close 唤醒审批等待：cancelled 终态、不派发、无残留")


def test_cancel_pending_wakes_waiting_bus_approval():
    """T3：取消（cancel_pending/turn_cancel）唤醒根审批等待：cancelled 终态。"""
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.orch.scope import SessionScope
    from deeparche.product.cli import approval_ui as aui
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    runs = {"n": 0}
    registry = ToolRegistry()

    def _probe():
        runs["n"] += 1
        return "ran"

    registry.add(name="probe", description="probe",
                 parameters={"type": "object", "properties": {}}, fn=_probe)
    svc = ScopedApprovalPending(session_id="cancel-wake", work_dir=wd,
                                context=ctx)
    scope = SessionScope(session_id="cancel-wake")
    scope.own("approval_pending", svc, closer=lambda s: s.close())
    scope.own("context", ctx)
    loop = AgentLoop(llm=None, context=ctx, tools=registry,
                     safety_checker=lambda n, r: ("ask", "需审批"),
                     approval=svc, max_turns=2)

    class _Ask:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield _SE(type="tool_call", tool_call={
                    "id": "wake-cancel-call", "name": "probe",
                    "arguments": {}})
                yield _SE(type="done")
            else:
                yield _SE(type="text", delta="done")
                yield _SE(type="done", content="done")

    loop.llm = _Ask()
    confirms = []
    result = {}
    for ev in loop.run_stream("go"):
        if ev.type != "confirm_request":
            continue
        confirms.append(ev)

        def _ui(e=ev):
            stream = _Stream(False)
            orig_in, orig_out = sys.stdin, sys.stdout
            sys.stdin, sys.stdout = stream, stream
            try:
                result["d"] = aui.resolve_confirm_interactive(
                    e, loop, work_dir=wd)
            finally:
                sys.stdin, sys.stdout = orig_in, orig_out

        th = threading.Thread(target=_ui, daemon=True)
        th.start()
        deadline = time.time() + 3
        while time.time() < deadline:
            if FileApprovalBus(wd).get(ev.request_id) is not None:
                break
            time.sleep(0.02)
        assert FileApprovalBus(wd).get(ev.request_id) is not None
        t0 = time.perf_counter()
        cancelled_n = svc.cancel_pending(decider="turn_cancel")
        th.join(timeout=3)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert not th.is_alive(), "cancel_pending 未唤醒审批等待"
        assert result.get("d") == "cancelled", result
        assert cancelled_n == 1, cancelled_n
        assert elapsed_ms < 500.0, elapsed_ms
        dec = FileApprovalBus(wd).get_decision(ev.request_id)
        assert dec is not None and dec.decider == "turn_cancel", dec

    assert confirms
    assert runs["n"] == 0
    apr = [e for e in ctx.events if e.kind == "sys_approval"]
    assert [e.payload["status"] for e in apr] == ["requested", "cancelled"], apr
    assert svc.list_pending() == []
    print("✅ T3 cancel_pending 唤醒根审批等待（turn_cancel、cancelled、无残留）")


def _make_switch_ctx(wd: str, *, with_journal: bool = False):
    """构造真实 CommandContext + 旧 scope/service，供 /new /sessions fork handler 使用。"""
    from pathlib import Path

    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tool_host import ToolHost
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.scope import SessionScope
    from deeparche.product.api.commands import CommandContext
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    from deeparche.core.context import SystemPromptSpec
    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    tools = ToolRegistry()
    runs = {"n": 0}

    def _probe():
        runs["n"] += 1
        return "ran"

    tools.add(name="probe", description="probe",
              parameters={"type": "object", "properties": {}}, fn=_probe)
    tools.add(name="proc_echo", description="process echo",
              parameters={"type": "object", "properties": {}},
              process_entry="deeparche.tests.tool_host_fixture:echo")
    old_host = ToolHost(cwd=wd)
    tools.process_host = old_host
    ctx.tool_host = old_host
    old_scope = SessionScope(session_id="old")
    old_scope.own("tool_host", old_host, closer=lambda h: h.close())
    old_service = ScopedApprovalPending(
        session_id="old", work_dir=wd, context=ctx)
    old_scope.own("approval_pending", old_service,
                  closer=lambda s: s.close())
    old_loop = AgentLoop(
        llm=None, context=ctx, tools=tools,
        safety_checker=lambda name, resources: ("ask", "需审批"),
        approval=old_service, max_turns=2)
    ctx.approval_port = old_service
    session_mgr = None
    if with_journal:
        from deeparche.core.types import Part, Turn
        from deeparche.orch.event_journal import EventJournal
        from deeparche.orch.session import FileSessionStore
        store = FileSessionStore(Path(wd) / "sessions")
        old_journal = EventJournal(store.sessions_dir, "old")
        ctx.attach_event_journal(old_journal)
        ctx.add_user("历史问题")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="历史回答1")]))
        ctx.add_user("窗口起点")
        tail_id = str(ctx.turns[-1].event_id)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="窗口回答")]))
        # Phase 5b：真实 durable 窗口 + 热事件 evict（/sessions fork 必须复制 journal
        # 全量历史，而不是只复制当前窗口）。
        ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": tail_id, "pinned_ids": [], "prefix_ids": []})
        old_journal.flush()
        from deeparche.tests.support.context_fixture import prompt_spec_dict
        store.save_index("old", system_prompt="SYS",
                         system_spec=prompt_spec_dict("SYS"),
                         message_count=4, count_is_estimate=False)
        session_mgr = store
    session = type("S", (), {"system_message": "SYS", "checkpoint": {}})()
    command_ctx = CommandContext(
        loop=old_loop, context=ctx, scope=old_scope, session=session,
        tools=tools, master_tools=tools, current_session_id="old",
        messages_log=[], work_dir=wd, session_mgr=session_mgr,
        writer_owner="test-root-owner",
        emit=lambda text, level="info": None,
        _confirm_impl=lambda prompt, command, args: False)
    return command_ctx, ctx, old_scope, old_service, tools, runs


def _run_switch_ask(loop, tools, runs, decision: str):
    from deeparche.core.types import StreamEvent as _SE

    class _AskOnce:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield _SE(type="tool_call", tool_call={
                    "id": "switch-call", "name": "probe", "arguments": {}})
                yield _SE(type="done")
            else:
                yield _SE(type="text", delta="done")
                yield _SE(type="done", content="done")

    loop.llm = _AskOnce()
    confirms = []
    for ev in loop.run_stream("go"):
        if ev.type == "confirm_request":
            confirms.append(ev)
            loop.resolve_confirm(decision)
    return confirms


def test_new_rebinds_new_approval_port():
    """M1.2e：真实 /new → 新 scope/service；后续 ask approve/deny。"""
    from deeparche.product.orch.actions import cmd_new

    for decision, want, want_runs in (("approve", "approved", 1),
                                      ("deny", "denied", 0)):
        wd = _ws()
        command_ctx, old_ctx, old_scope, old_service, tools, runs = (
            _make_switch_ctx(wd))
        old_host = old_scope.get("tool_host")
        old_events = len(old_ctx.events)
        cmd_new(command_ctx, "")
        new_sid = command_ctx.current_session_id
        assert new_sid != "old"
        assert command_ctx.scope is not old_scope
        assert command_ctx.context is not old_ctx
        assert command_ctx.scope.session_id == new_sid
        service = command_ctx.scope.get("approval_pending")
        assert service is command_ctx.loop.approval
        assert service is command_ctx.context.approval_port
        assert service is not old_service
        new_host = command_ctx.loop.tools.process_host
        assert new_host is command_ctx.tools.process_host
        assert new_host is command_ctx.context.tool_host
        assert new_host is not old_host and old_host.closed
        _pres = command_ctx.tools.execute("proc_echo", {"value": "new"})
        assert _pres["text"] == "echo:new"
        assert len(old_ctx.events) == old_events, "旧 context 不得被 /new 写入"

        confirms = _run_switch_bus_ask(
            command_ctx.loop, wd,
            (APPROVE if decision == "approve" else DENY, "user"))
        assert confirms and runs["n"] == want_runs
        apr = [e for e in command_ctx.context.events
               if e.kind == "sys_approval"]
        assert [e.payload["status"] for e in apr] == ["requested", want], apr
        assert {e.payload["session_id"] for e in apr} == {new_sid}
        assert apr[0].payload["request_id"] == apr[1].payload["request_id"]
        assert confirms[0].request_id == apr[0].payload["request_id"]
        assert confirms[0].args_hash == apr[0].payload["args_hash"]
        _req = FileApprovalBus(wd).get(confirms[0].request_id)
        assert _req is not None and _req.session_id == new_sid
        _audit = audit_path(wd).read_text(encoding="utf-8", errors="replace")
        assert new_sid in _audit and confirms[0].request_id in _audit
        command_ctx.scope.close()
        assert not old_scope.closed
        assert len(old_ctx.events) == old_events
        print(f"✅ /new {decision}：新 scope/service/session；旧 context 不变")


def test_fork_rebinds_new_session_approval_identity():
    """M1.2e：真实 /sessions fork → 新 session id 的新 service；旧 events 前缀不变。"""
    from deeparche.product.orch.actions import cmd_sessions_fork

    wd = _ws()
    command_ctx, old_ctx, old_scope, old_service, tools, runs = (
        _make_switch_ctx(wd, with_journal=True))
    from deeparche.orch.event_journal import load_events
    store = command_ctx.session_mgr
    old_events = list(old_ctx.events)
    old_journal = old_ctx.event_journal
    old_host = old_scope.get("tool_host")
    old_file_events = load_events(store.sessions_dir, "old")[0]
    assert len(old_file_events) > len(old_events), \
        "fixture 必须已产生 durable 窗口 + 热事件 evict"
    cmd_sessions_fork(command_ctx, [])
    new_sid = command_ctx.current_session_id
    assert new_sid != "old"
    assert command_ctx.scope is not old_scope
    assert command_ctx.scope.session_id == new_sid
    assert command_ctx.context.event_journal is not old_journal
    assert command_ctx.context.event_journal.session_id == new_sid
    service = command_ctx.scope.get("approval_pending")
    assert service is command_ctx.loop.approval
    assert service is command_ctx.context.approval_port
    assert service is not old_service
    assert service.session_id == new_sid
    new_host = command_ctx.loop.tools.process_host
    assert new_host is command_ctx.tools.process_host
    assert new_host is command_ctx.context.tool_host
    assert new_host is not old_host and old_host.closed
    _pres = command_ctx.tools.execute("proc_echo", {"value": "fork"})
    assert _pres["text"] == "echo:fork"
    assert list(old_ctx.events[:len(old_events)]) == old_events
    new_prefix = load_events(store.sessions_dir, new_sid)[0]
    assert [(e["event_id"], e["seq"], e.get("kind")) for e in new_prefix] == [
        (e["event_id"], e["seq"], e.get("kind"))
        for e in old_file_events], new_prefix

    confirms = _run_switch_bus_ask(
        command_ctx.loop, wd, (APPROVE, "user"))
    assert confirms and runs["n"] == 1
    apr = [e for e in command_ctx.context.events
           if e.kind == "sys_approval"]
    assert [e.payload["status"] for e in apr] == ["requested", "approved"], apr
    assert {e.payload["session_id"] for e in apr} == {new_sid}
    assert apr[0].payload["request_id"] == apr[1].payload["request_id"]
    assert confirms[0].request_id == apr[0].payload["request_id"]
    assert confirms[0].args_hash == apr[0].payload["args_hash"]
    _req = FileApprovalBus(wd).get(confirms[0].request_id)
    assert _req is not None and _req.session_id == new_sid
    _audit = audit_path(wd).read_text(encoding="utf-8", errors="replace")
    assert new_sid in _audit and confirms[0].request_id in _audit
    assert list(old_ctx.events[:len(old_events)]) == old_events
    assert load_events(store.sessions_dir, "old")[0] == old_file_events
    new_events = load_events(store.sessions_dir, new_sid)[0]
    assert [e["payload"].get("status") for e in new_events
            if e.get("kind") == "sys_approval"] == ["requested", "approved"]
    assert {e["payload"].get("session_id") for e in new_events
            if e.get("kind") == "sys_approval"} == {new_sid}
    loaded = store.load_window(new_sid)
    assert loaded is not None
    assert [e["payload"].get("status") for e in loaded["events"]
            if e.get("kind") == "sys_approval"] == ["requested", "approved"]
    ids = {m.session_id for m in store.list_sessions()}
    assert {"old", new_sid} <= ids, ids
    # 真实 /sessions resume 新 session：只从新 journal 重建，仍能看到 requested/terminal。
    from deeparche.product.orch.actions import cmd_resume
    cmd_resume(command_ctx, new_sid)
    resumed = [e for e in command_ctx.context.events
               if e.kind == "sys_approval"]
    assert [e.payload["status"] for e in resumed] == ["requested", "approved"]
    assert {e.payload["session_id"] for e in resumed} == {new_sid}
    command_ctx.scope.close()
    assert not old_scope.closed
    print("✅ /sessions fork：新 journal/approval/session；旧 journal 不变；新会话可恢复")

def _run_switch_bus_ask(loop, wd: str, answer: tuple[str, str]):
    """真实 CLI bus 路径（/new /fork 后的 ask）——不直连 resolve_confirm。"""
    from deeparche.product.cli import approval_ui as aui
    from deeparche.core.types import StreamEvent as _SE

    class _AskOnce:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield _SE(type="tool_call", tool_call={
                    "id": "switch-call", "name": "probe", "arguments": {}})
                yield _SE(type="done")
            else:
                yield _SE(type="text", delta="done")
                yield _SE(type="done", content="done")

    loop.llm = _AskOnce()
    confirms = []
    for ev in loop.run_stream("go"):
        if ev.type != "confirm_request":
            continue
        confirms.append(ev)
        th = threading.Thread(target=_answer_when_published,
                              args=(wd, answer), daemon=True)
        th.start()
        stream = _Stream(False)
        orig_in, orig_out = sys.stdin, sys.stdout
        sys.stdin = sys.stdout = stream
        try:
            aui.resolve_confirm_interactive(ev, loop, work_dir=wd)
        finally:
            sys.stdin, sys.stdout = orig_in, orig_out
            th.join(timeout=10)
    return confirms
def _run_resume_ask_case(decision: str, *, use_child_scope: bool = False):
    """M1.2d：真实 rebuild → 新 context/loop → 新 service → ask。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.orch.scope import SessionScope
    from deeparche.product.orch.actions import rebuild_context_for_resume
    from deeparche.product.orch.approval_pending import ScopedApprovalPending

    wd = _ws()
    from deeparche.core.context import SystemPromptSpec
    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    tools = ToolRegistry()
    runs = {"n": 0}

    def _probe():
        runs["n"] += 1
        return "ran"

    tools.add(name="probe", description="probe",
              parameters={"type": "object", "properties": {}}, fn=_probe)
    old_scope = SessionScope(session_id="old")
    old_service = ScopedApprovalPending(
        session_id="old", work_dir=wd, context=ctx)
    old_scope.own("approval_pending", old_service,
                  closer=lambda s: s.close())
    class _AskOnce:
        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield _SE(type="tool_call", tool_call={
                    "id": "resume-call", "name": "probe", "arguments": {}})
                yield _SE(type="done")
            else:
                yield _SE(type="text", delta="done")
                yield _SE(type="done", content="done")

    old_loop = AgentLoop(
        llm=_AskOnce(), context=ctx, tools=tools,
        safety_checker=lambda name, resources: ("ask", "需审批"),
        approval=old_service, max_turns=2)
    ctx.approval_port = old_service
    old_confirm = []
    for old_ev in old_loop.run_stream("old"):
        if old_ev.type == "confirm_request":
            old_confirm.append(old_ev)
            old_loop.resolve_confirm("approve")
    assert old_confirm, "旧会话必须先完成一次真实 ask"
    old_events_before = len(ctx.events)
    assert old_events_before >= 2

    new_scope = (old_scope.child(session_id="new")
                 if use_child_scope else SessionScope(session_id="new"))
    from deeparche.tests.support.context_fixture import prompt_spec_dict
    loaded = {"system_prompt": "SYS",
              "system_spec": prompt_spec_dict("SYS"),
              "events": [e.to_dict() for e in ctx.events]}
    new_ctx, new_loop = rebuild_context_for_resume(
        loaded, [], 0, loop=old_loop, components=None, tools=tools,
        background_runner=None, subagent_mgr=None,
        agent_prompt_text="", scope=new_scope,
        session_id="new", work_dir=wd)
    assert new_loop.approval is not old_service
    assert new_ctx.approval_port is new_loop.approval
    assert old_loop.approval is None
    assert getattr(old_ctx := old_loop.context, "approval_port", None) is None

    new_loop.llm = _AskOnce()
    confirm = []
    for ev in new_loop.run_stream("go"):
        if ev.type == "confirm_request":
            confirm.append(ev)
            new_loop.resolve_confirm(decision)
    assert confirm, "resume 后必须仍产生 confirm_request（不是 fail-closed）"
    assert len(old_ctx.events) == old_events_before, "旧 service 不得写旧/新 context"
    want_status = {"approve": "approved", "remember": "approved",
                   "deny": "denied", "timeout": "timeout",
                   "cancelled": "cancelled"}[decision]
    new_id = confirm[0].request_id
    apr = [e for e in new_ctx.events
           if e.kind == "sys_approval"
           and e.payload.get("request_id") == new_id]
    assert [e.payload["status"] for e in apr] == ["requested", want_status], apr
    assert apr[0].payload["args_hash"] == apr[1].payload["args_hash"]
    assert confirm[0].args_hash == apr[0].payload["args_hash"]
    old_ids = {e.payload.get("request_id") for e in old_ctx.events
               if e.kind == "sys_approval"}
    assert new_id not in old_ids
    assert new_scope.get("approval_pending") is new_loop.approval
    assert new_loop.approval.list_pending() == []
    # 新 scope close 不得触碰旧 context/旧 service 的日志
    new_scope.close()
    assert len(old_ctx.events) == old_events_before
    old_scope.close()
    return runs["n"], apr[1].payload["status"], confirm[0]



def test_resume_without_scope_fails_closed():
    """M1.2d：resume 无 scope/port 时 ask 仍 fail-closed（不静默放行）。"""
    from deeparche.core.context import ContextManager
    from deeparche.tests.support.context_fixture import prompt_spec_dict
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.product.orch.actions import rebuild_context_for_resume
    from deeparche.core.errors import PERMISSION_DENIED

    wd = _ws()
    from deeparche.core.context import SystemPromptSpec
    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    runs = {"n": 0}
    tools = ToolRegistry()

    def _probe():
        runs["n"] += 1
        return "ran"

    tools.add(name="probe", description="probe",
              parameters={"type": "object", "properties": {}}, fn=_probe)
    old_loop = AgentLoop(llm=None, context=ctx, tools=tools,
                         safety_checker=lambda n, r: ("ask", "需审批"),
                         max_turns=1)
    new_ctx, new_loop = rebuild_context_for_resume(
        {"system_prompt": "SYS",
         "system_spec": prompt_spec_dict("SYS"), "events": []},
        [], 0, loop=old_loop,
        components=None, tools=tools, background_runner=None,
        subagent_mgr=None, agent_prompt_text="", scope=None,
        session_id="new", work_dir=wd)
    assert new_loop.approval is None
    assert getattr(new_ctx, "approval_port", None) is None

    class _One:
        def stream(self, messages, tools=None, capabilities=None):
            yield _SE(type="tool_call", tool_call={
                "id": "c1", "name": "probe", "arguments": {}})
            yield _SE(type="done")

    new_loop.llm = _One()
    evs = list(new_loop.run_stream("go"))
    assert not [e for e in evs if e.type == "confirm_request"]
    results = [e for e in evs if e.type == "tool_result"]
    assert results and results[0].error_code == PERMISSION_DENIED, results
    assert runs["n"] == 0
    assert not [e for e in new_ctx.events if e.kind == "sys_approval"]
    print("✅ resume 无 scope/port ⇒ ask fail-closed")

def test_resume_rebinds_new_approval_port_and_status():
    """M1.2d：resume 新 scope/service；ask approve/deny/timeout 均可用。"""
    for decision, want, runs in (("approve", "approved", 2),
                                 ("deny", "denied", 1),
                                 ("timeout", "timeout", 1)):
        actual_runs, actual_status, ev = _run_resume_ask_case(decision)
        assert actual_status == want, (decision, actual_status)
        assert actual_runs == runs, (decision, actual_runs)
    print("✅ resume 后新 approval port：approve/deny/timeout 保真")
def test_real_loop_service_bus_identity_and_terminal_status():
    """真实 loop + scope service + bus：同 id/同 hash，一次 requested/terminal。"""
    from deeparche.core.call_grant import canonical_args_hash

    expected_hash = canonical_args_hash("probe", {"x": 7})
    for decision, answer, timeout, status, runs in (
        (APPROVE, (APPROVE, "user"), None, "approved", 1),
        (DENY, (DENY, "user"), None, "denied", 0),
        ("timeout", None, 0.25, "timeout", 0),
        (CANCELLED, (CANCELLED, "scope"), None, "cancelled", 0),
    ):
        wd = _ws()
        ev, results, actual_runs, actual_status = _run_real_approval_case(
            wd, answer, timeout)
        assert ev.args_hash == expected_hash, ev.args_hash
        assert actual_status == status, (decision, actual_status)
        assert actual_runs == runs, (decision, actual_runs, results)
    print("✅ 真实 loop+service+bus：同 id/hash、单一 requested/terminal、四状态保真")


def test_cli_owner_is_host_wiring_not_business_audit():
    """C2：CLI owner 仅决定本地是否落审；业务审计走 service。"""
    from types import SimpleNamespace
    from unittest import mock
    from deeparche.product.orch.approval_presenters import PresenterPlan
    from deeparche.product.cli import approval_ui as aui

    wd = _ws()
    ev = SimpleNamespace(tool_name="probe", tool_arguments={"x": 1},
                         reason="需审批", model_reason="", risk="")
    plan = PresenterPlan("local", "test", "local", True)

    class _Loop:
        def __init__(self, owner):
            self.approval = owner
            self.context = None
            self.tools = None
            self.decisions = []

        def resolve_confirm(self, decision):
            self.decisions.append(decision)

    with mock.patch.object(aui, "_approval_dialog", return_value="approve"), \
            mock.patch("deeparche.product.orch.approval_presenters.resolve",
                       return_value=plan):
        owned = _Loop(object())
        assert aui.resolve_confirm_interactive(ev, owned, work_dir=wd) == "approve"
        assert owned.decisions == ["approve"]
        assert not audit_path(wd).exists(), \
            "owner 存在时 CLI 不得本地 audit（应由 port terminal 落审）"

        unowned = _Loop(None)
        assert aui.resolve_confirm_interactive(ev, unowned, work_dir=wd) == "approve"
        assert unowned.decisions == ["approve"]
        text = audit_path(wd).read_text(encoding="utf-8", errors="replace")
        assert "probe" in text and "approve" in text, text
    print("✅ C2 CLI owner=宿主接线（owner 存在不本地 audit；无 owner 走 service audit）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_non_tty_publishes_and_external_answer_is_delivered,
        test_non_tty_default_never_times_out,
        test_non_tty_explicit_timeout_keeps_status_and_never_hangs,
        test_non_tty_remember_maps_verbatim,
        test_resolve_hook_takes_precedence_over_loop,
        test_tty_path_does_not_touch_bus,
        test_published_request_matches_panel_and_pending_projection,
        test_decided_request_leaves_pending_immediately,
        test_presenter_local_in_non_tty_refuses_visibly,
        test_presenter_bus_routes_in_tty_session,
        test_real_loop_service_bus_identity_and_terminal_status,
        test_resume_rebinds_new_approval_port_and_status,
        test_resume_without_scope_fails_closed,
        test_new_rebinds_new_approval_port,
        test_fork_rebinds_new_session_approval_identity,
        test_scope_close_wakes_waiting_bus_approval,
        test_cancel_pending_wakes_waiting_bus_approval,
        test_cli_owner_is_host_wiring_not_business_audit,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"approval_cli_bus 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_cli_bus 测试全部通过 ✅（{len(tests)} 项）")
