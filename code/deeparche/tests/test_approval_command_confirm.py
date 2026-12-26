#!/usr/bin/env python3
"""命令确认（原语二）接入审批总线的测试（2026-10-17）。

被测主体：`product/cli/approval_ui.py::_confirm_yn` —— **命令确认**的展示实现
（`CommandContext.confirm` 的 CLI 侧注入点，7 个调用点共用）。

改前行为与缺口（本轮修的就是它）
--------------------------------
`_confirm_yn` **硬判 `isatty()`**：非 TTY ⇒ 打印"非交互环境：已默认拒绝" ⇒ 返回
False，**既无替代指引、也不落审计**。⇒ deeparche 被 CLI 当任务子代理拉起
（用户 T3-c 裁定的核心场景）时，`/revert`、`/sessions delete`、`/new` 一类命令
**无人能批**——与工具审批在 T3-P1 收口前的状态同形。

改后：与**工具审批同一套展示方选档**（`approval_presenters`）——
`auto`：TTY⇒本地面板 / 非 TTY⇒总线；`local`：非 TTY⇒**可见拒绝**（不静默降级）；
`bus`：即使 TTY 也走总线。载荷经**同一契约**（`ApprovalRequest`，`kind=command`）、
**同一总线**、**同一审计单点**（`audited_decision`）。

断言覆盖（对应路线与九条质量铁律）
---------------------------------
- **路径单一**：`/pending` 是"任何挂起等待主体决策的请求"的作答面——命令确认与
  工具审批共用它（不新造第二条总线）；
- **语义一致**：`kind` 判别位让契约层可辨；`remember` 可用性判据**单源**
  （`allows_remember`）——命令确认**可见拒绝**（它是一次性的，没有"下次不再问"的规则）；
- **生产级别**：非 TTY 下命令确认可被外部主体作答（端到端断言：发布 → 命令面
  可见 → 作答 → 命令继续）；
- **缓存稳定**：审批走旁路（不进 messages）——本文件不触碰 system/tools。

运行：python tests/test_approval_command_confirm.py
"""

import contextlib
import inspect
import io
import os
import sys
import threading
import time
from types import SimpleNamespace

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.cli import approval_ui as aui                        # noqa: E402
from deeparche.product.orch import approval_presenters                      # noqa: E402
from deeparche.product.orch.approval import audit_path                      # noqa: E402
from deeparche.product.orch.approval_api import (                           # noqa: E402
    APPROVE, KIND_COMMAND, KIND_TOOL, ApprovalRequest, FileApprovalBus,
    allows_remember,
)
from deeparche.product.orch.approval_command import (                       # noqa: E402
    cmd_decide, cmd_pending,
)
from deeparche.product.orch.approval_relay import decide_as_agent           # noqa: E402


class _Stream(io.StringIO):
    """伪流：`tty` 决定 `isatty()`；同时吞掉提示打印（供断言）。"""

    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:      # type: ignore[override]
        return self._tty


@contextlib.contextmanager
def _stdio(*, tty: bool):
    """把 stdin/stdout 换成伪流（`approval_presenters.is_tty()` 读它们）。"""
    old_in, old_out = sys.stdin, sys.stdout
    out = _Stream(tty)
    sys.stdin, sys.stdout = _Stream(tty), out
    try:
        yield out
    finally:
        sys.stdin, sys.stdout = old_in, old_out


def _ws() -> str:
    return scratch_path("t3aprcc_")


def _log(wd: str) -> str:
    p = audit_path(wd)
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def _ctx(wd: str, sink: list) -> SimpleNamespace:
    return SimpleNamespace(work_dir=wd, sink=sink,
                           emit=lambda t, level="info": sink.append(t))


def _cmd_req(rid: str, *, prompt: str = "回退到 1 轮？",
             wd: str = "") -> ApprovalRequest:
    return ApprovalRequest(request_id=rid, kind=KIND_COMMAND, tool_name="",
                           created_at=time.time(), system_reason=prompt,
                           requester="main（主代理）", work_dir=wd)


def _answer_when_published(wd: str, *, answer: str = APPROVE,
                           decider: str = "agent:driver",
                           deadline_s: float = 20.0) -> None:
    """扮演**外部主体**（驱动者 / 用户）：看到待批即作答。"""
    bus = FileApprovalBus(wd)
    end = time.time() + deadline_s
    while time.time() < end:
        pend = bus.list_pending()
        if pend:
            bus.decide(pend[0].request_id, answer, decider=decider)
            return
        time.sleep(0.02)


# ---------------------------------------------------------------- 契约层判据

def test_kind_is_required_and_validated():
    """`kind` **必填**且非法即拒（开发期无兼容负担——不给默认值兜底）。"""
    try:
        ApprovalRequest(request_id="x", tool_name="t", created_at=0.0)
    except TypeError:
        pass
    else:
        raise AssertionError("`kind` 必须必填（不做默认——ROADMAP §零 3）")
    try:
        ApprovalRequest(request_id="x", kind="bogus", tool_name="t",
                        created_at=0.0)
    except ValueError:
        pass
    else:
        raise AssertionError("非法 `kind` 必须构造即拒")
    print("✅ 契约层：kind 必填 + 非法值构造即拒（无默认兜底）")


def test_allows_remember_matrix():
    """`remember` 可用性判据**单源**：只有工具审批支持。"""
    tool = ApprovalRequest(request_id="a", kind=KIND_TOOL,
                           tool_name="shell_execute", created_at=0.0)
    cmd = _cmd_req("b")
    assert allows_remember(tool) is True, "工具审批有会话级同类放行缓存"
    assert allows_remember(cmd) is False, \
        "命令确认是一次性的——接受 remember 会写出误导性审计"
    print("✅ 判据单源：allows_remember（tool=True / command=False）")


# ---------------------------------------------------------------- 展示分流

def test_pending_renders_command_confirm_not_tool_line():
    """`/pending` 对命令确认**如实展示**（不伪造"工具：-"行）。"""
    wd = _ws()
    FileApprovalBus(wd).publish(_cmd_req("cc-render-1", wd=wd))
    sink: list = []
    cmd_pending(_ctx(wd, sink), "")
    text = "\n".join(sink)
    assert "确认：回退到 1 轮？" in text, f"命令确认须按问句呈现：{text!r}"
    assert "工具：" not in text, \
        f"命令确认**没有**工具维度——不得伪造工具行：{text!r}"
    assert "cc-render-1" in text and "无限等" in text
    print("✅ /pending 按 kind 分流（命令确认 → 「确认：<问句>」，无工具行）")


def test_tool_approval_render_unchanged():
    """反向：工具审批的展示**逐字未变**（工具/参数/风险/原因四段仍在）。"""
    wd = _ws()
    FileApprovalBus(wd).publish(ApprovalRequest(
        request_id="tl-render-1", kind=KIND_TOOL, tool_name="shell_execute",
        created_at=time.time(), args_display="command: echo hi",
        risk="medium | 执行代码", system_reason="需要审批", work_dir=wd))
    sink: list = []
    cmd_pending(_ctx(wd, sink), "")
    text = "\n".join(sink)
    for value in ("工具：shell_execute", "参数：command: echo hi",
                  "风险：medium | 执行代码", "原因：需要审批（系统判定）"):
        assert value in text, f"工具审批展示缺 {value!r}\n{text}"
    print("✅ 反向：工具审批展示零回归（四段仍在）")


# ---------------------------------------------------------------- remember 语义

def test_decide_remember_refused_for_command_confirm():
    """`/decide … remember` 对命令确认**可见拒绝**，且**不写决策文件**。"""
    wd = _ws()
    bus = FileApprovalBus(wd)
    bus.publish(_cmd_req("cc-rem-1", wd=wd))
    sink: list = []
    cmd_decide(_ctx(wd, sink), "cc-rem-1 remember")
    text = "\n".join(sink)
    assert "无「记住」语义" in text, f"须可见拒绝（不静默当作 allow）：{text!r}"
    assert [r.request_id for r in bus.list_pending()] == ["cc-rem-1"], \
        "拒绝后请求必须**保持待批**（未写决策文件）"
    print("✅ /decide remember → 命令确认可见拒绝（请求保持待批）")


def test_decide_remember_still_works_for_tool_approval():
    """反向：工具审批的 `remember` **照旧受理**（不误伤第一类原语）。"""
    wd = _ws()
    bus = FileApprovalBus(wd)
    bus.publish(ApprovalRequest(
        request_id="tl-rem-1", kind=KIND_TOOL, tool_name="shell_execute",
        created_at=time.time(), work_dir=wd))
    sink: list = []
    cmd_decide(_ctx(wd, sink), "tl-rem-1 remember")
    assert any("已受理" in ln for ln in sink), sink
    assert bus.list_pending() == [], "工具审批 remember 应已受理"
    print("✅ 反向：工具审批 remember 照旧受理（不误伤）")


def test_decide_as_agent_refuses_remember_for_command():
    """程序化作答入口（`decide_as_agent`）走**同一判据**——可见原因、不写决策。"""
    wd = _ws()
    bus = FileApprovalBus(wd)
    bus.publish(_cmd_req("cc-rem-2", wd=wd))
    ok, msg = decide_as_agent(wd, "cc-rem-2", "remember", agent_id="reviewer")
    assert ok is False and "无「记住」语义" in msg, (ok, msg)
    assert [r.request_id for r in bus.list_pending()] == ["cc-rem-2"]
    print("✅ decide_as_agent 同判据拒绝（跨 agent 入口不漏判）")


# ---------------------------------------------------------------- 展示方选档

def test_non_tty_explicit_local_refuses_visibly_without_touching_bus():
    """显式 `local` + 非 TTY ⇒ **可见拒绝**（不静默降级、不触碰总线）。"""
    wd = _ws()
    approval_presenters.set_presenter(wd, approval_presenters.PRESENTER_LOCAL)
    try:
        with _stdio(tty=False) as out:
            ok = aui._confirm_yn("回退到 1 轮？", work_dir=wd)
        text = out.getvalue()
    finally:
        approval_presenters.clear_presenter(wd)
    assert ok is False, "显式 local 但环境不支持 ⇒ 安全默认拒绝"
    assert "不是 TTY" in text or "approval-presenter=local" in text, \
        f"必须给出**可见**原因与正确用法：{text!r}"
    assert FileApprovalBus(wd).list_pending() == [], \
        "可见拒绝路径**不得**触碰总线（显式声明的意义）"
    print("✅ 显式 local + 非 TTY ⇒ 可见拒绝（给用法、不碰总线）")


def test_tty_routes_to_local_panel_not_bus():
    """TTY + `auto` ⇒ 走**本地面板**（不触碰总线——工具审批同款反向断言）。"""
    wd = _ws()
    seen: list = []
    orig = aui._confirm_yn_local
    aui._confirm_yn_local = lambda p, **k: (seen.append(p), True)[1]
    try:
        with _stdio(tty=True):
            ok = aui._confirm_yn("回退到 1 轮？", work_dir=wd)
    finally:
        aui._confirm_yn_local = orig
    assert ok is True and seen == ["回退到 1 轮？"], (ok, seen)
    assert FileApprovalBus(wd).list_pending() == [], \
        "TTY 路径**不得**触碰总线（0 回归）"
    print("✅ TTY ⇒ 本地面板（不接总线；非 TTY 才走总线）")


def test_tty_local_panel_and_audit_match_tool_approval():
    """TTY 本地档：命令确认也打**展示行单源面板** + 落**审计单点**（与工具审批同构）。

    改前该路径**只有弹窗**——无面板（绕过 `render_request_lines` 单源 ⇒ 第二份
    渲染）、不落审（而工具审批 TTY 路径落审、飞书命令确认两分支都落审）⇒ 同一类
    原语在 audit.log 里时有时无，下游按 decision 过滤会漏。
    """
    wd = _ws()

    class _Dlg:
        def __init__(self, answer: bool) -> None:
            self._answer = answer

        def run(self):
            return self._answer

    orig_dlg = aui._build_button_dialog
    try:
        # ① 允许分支
        aui._build_button_dialog = lambda *a, **k: _Dlg(True)
        with _stdio(tty=True) as out:
            ok = aui._confirm_yn("删除 3 个会话及其全部产物，继续？", work_dir=wd)
        text = out.getvalue()
        assert ok is True, text
        assert "命令确认" in text and "确认：删除 3 个会话" in text, \
            f"TTY 档须打展示行单源面板（与 /pending 投影同一渲染）：{text!r}"
        log = _log(wd)
        assert "approve" in log and "删除 3 个会话" in log \
            and "审批人: user" in log, f"须落审计单点：{log!r}"

        # ② 拒绝分支（也留痕——与飞书命令确认"两分支都落审"同源）
        aui._build_button_dialog = lambda *a, **k: _Dlg(False)
        with _stdio(tty=True):
            ok2 = aui._confirm_yn("再确认一次？", work_dir=wd)
        assert ok2 is False
        assert "deny" in _log(wd), "拒绝分支也须留痕"
    finally:
        aui._build_button_dialog = orig_dlg
    print("✅ TTY 档：命令确认同构（面板单源 + 审计单点，两分支留痕）")


def test_local_audit_routes_through_harness_single_source():
    """E4b A1/A2：CLI 本地确认审计经 harness.approval.audit_local。

    源码守卫：`approval_ui` 不得再直连 `approval_pending.audit_decision`；
    行为守卫：注入 fake service 时审计参数逐字段来自旧路径（work_dir/
    tool_name/decision/summary/approver），且 CLI 自身不写 audit.log
    （无双审计）。
    """
    import ast
    import inspect

    src = inspect.getsource(aui)
    tree = ast.parse(src)
    modules = set()
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            modules.add(str(node.module or ""))
            imported.update(alias.name for alias in node.names)
    assert not any(m.startswith("deeparche.product.orch.approval_pending")
                   for m in modules), "CLI 不得 import approval_pending"
    assert "audit_decision" not in imported, "CLI 不得直连审批审计业务单点"
    assert "audit_local" in src, "本地确认须走 harness.approval.audit_local"

    wd = _ws()
    calls: list[dict] = []

    class _Approval:
        def audit_local(self, **kwargs):
            calls.append(kwargs)
            return "approve"

    class _Service:
        approval = _Approval()

    class _Dlg:
        def run(self):
            return True

    orig = aui._build_button_dialog
    aui._build_button_dialog = lambda *a, **k: _Dlg()
    try:
        with _stdio(tty=True):
            ok = aui._confirm_yn("确认回退？", work_dir=wd,
                                 command="sessions", service=_Service())
    finally:
        aui._build_button_dialog = orig
    assert ok is True
    assert len(calls) == 1, calls
    call = calls[0]
    assert call["work_dir"] == wd, call
    assert call["tool_name"] == "sessions", call
    assert call["decision"] == "approve", call
    assert call["summary"] == "确认回退？", call
    assert call["approver"] == "user", call
    assert not audit_path(wd).exists(), "CLI 不得绕过 harness 自行写审计"
    print("✅ 本地确认审计经 harness.approval.audit_local（无直连/无双审计）")


# ---------------------------------------------------------------- 端到端

def test_non_tty_publishes_command_request_and_external_answer_allows():
    """非 TTY + `auto` ⇒ 走总线：发布 `kind=command`；外部 allow ⇒ 命令继续。

    这是本轮修的**能力缺口**的直接断言：改前该路径恒 False（命令被取消）。
    """
    wd = _ws()
    sink: list = []
    th = threading.Thread(target=_capture_then_answer, args=(wd, sink),
                          kwargs={"answer": APPROVE, "decider": "agent:driver"},
                          daemon=True)
    th.start()
    with _stdio(tty=False):
        ok = aui._confirm_yn("回退到 1 轮？", work_dir=wd)
    th.join(timeout=20)

    assert ok is True, "外部主体 allow ⇒ 命令确认须为「是」（改前恒 False）"
    assert sink, "必须发布到总线（外部主体要能发现）"
    req = sink[0]
    assert req.kind == KIND_COMMAND, f"类别必须是命令确认：{req.kind!r}"
    assert req.tool_name == "", "命令确认无工具名（不伪造）"
    assert req.system_reason == "回退到 1 轮？", "载荷 = 那句问句"
    assert req.timeout_s is None, "默认永不超时（与工具审批**单源**）"
    text = _log(wd)
    assert "approve" in text and "回退到 1 轮？" in text, \
        f"命令确认决策须落审计（改前完全不落审）：{text!r}"
    print("✅ 非 TTY 命令确认走总线（kind=command + 外部 allow + 落审计）")


def test_non_tty_deny_answer_cancels_command():
    """外部 deny ⇒ 命令取消（返回 False——安全默认方向一致）。"""
    wd = _ws()
    sink: list = []
    th = threading.Thread(target=_capture_then_answer, args=(wd, sink),
                          kwargs={"answer": "deny", "decider": "agent:driver"},
                          daemon=True)
    th.start()
    with _stdio(tty=False):
        ok = aui._confirm_yn("删除 3 个会话？", work_dir=wd)
    th.join(timeout=20)
    assert ok is False and sink, (ok, sink)
    assert "deny" in _log(wd)
    print("✅ 外部 deny ⇒ 命令取消（False + 落审计）")


def test_non_tty_explicit_timeout_denies_without_hanging():
    """显式 `DACH_APPROVAL_TIMEOUT_S` ⇒ 超时保真（命令安全取消；不挂死）。"""
    wd = _ws()
    os.environ["DACH_APPROVAL_TIMEOUT_S"] = "1"
    try:
        with _stdio(tty=False):
            t0 = time.time()
            ok = aui._confirm_yn("回退到 1 轮？", work_dir=wd)
            elapsed = time.time() - t0
    finally:
        os.environ.pop("DACH_APPROVAL_TIMEOUT_S", None)
    assert ok is False, "超时 ⇒ 安全默认拒绝"
    assert elapsed < 10, f"显式超时必须生效（实测 {elapsed:.1f}s）"
    text = _log(wd)
    # 超时与"用户明确拒绝"在审计里**可辨**：decision=timeout +
    # approver=system（M1.2c 不再降级为 deny）。
    assert "timeout" in text and "审批人: system" in text, \
        f"超时须在审计里可辨（与用户拒绝区分）：{text!r}"
    print("✅ 显式超时 ⇒ timeout（不挂死；approver=system 可辨）")


def test_e2e_publish_then_command_face_decide_allows():
    """端到端（发布侧 → 命令面）：`/pending` 可见 → `/decide allow` → 命令继续。

    覆盖"deeparche 被 CLI 当任务子代理拉起"这一真实场景的完整链路。
    """
    wd = _ws()
    got: dict = {}

    def _driver() -> None:
        bus = FileApprovalBus(wd)
        end = time.time() + 20
        while time.time() < end:
            pend = bus.list_pending()
            if pend:
                rid = pend[0].request_id
                sink: list = []
                ctx = _ctx(wd, sink)
                cmd_pending(ctx, "")              # 命令面：可见
                got["pending"] = "\n".join(sink)
                sink.clear()
                cmd_decide(ctx, f"{rid} allow")   # 命令面：作答
                got["decide"] = "\n".join(sink)
                return
            time.sleep(0.02)

    th = threading.Thread(target=_driver, daemon=True)
    th.start()
    with _stdio(tty=False):
        ok = aui._confirm_yn("删除 3 个会话及其全部产物（不可恢复），继续？",
                             work_dir=wd)
    th.join(timeout=25)

    assert ok is True, got
    assert "确认：删除 3 个会话" in got.get("pending", ""), got
    assert "已受理" in got.get("decide", ""), got
    print("✅ 端到端：发布 → /pending 可见 → /decide allow → 命令继续")


def _capture_then_answer(wd: str, sink: list, *, answer: str = APPROVE,
                         decider: str = "agent:driver",
                         deadline_s: float = 20.0) -> None:
    """记录已发布的请求（供断言契约字段），随后作答。"""
    bus = FileApprovalBus(wd)
    end = time.time() + deadline_s
    while time.time() < end:
        pend = bus.list_pending()
        if pend:
            sink.append(pend[0])
            bus.decide(pend[0].request_id, answer, decider=decider)
            return
        time.sleep(0.02)


# ---------------------------------------------------------------- 全局开关 T2

def test_confirm_gate_default_true_keeps_presenter_payload():
    """默认 true：命令确认照常走展示实现（命令名/参数载荷逐字段不变）。"""
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.tests._config_fixture import write_config

    wd = scratch_path("cc_gate_on_")
    write_config(wd, "permissions.toml", "", encoding="utf-8")
    seen: list = []
    ctx = CommandContext(
        work_dir=wd,
        _confirm_impl=lambda prompt, command, args: (
            seen.append((prompt, command, args)), True)[1])
    ctx.command_name, ctx.command_arg = "/sessions", "delete demo"
    assert ctx.confirm("删除 demo？") is True
    assert seen == [("删除 demo？", "/sessions", "delete demo")], seen
    print("✅ 默认 true：confirm → 展示实现（命令名/参数载荷不变）")


def test_confirm_gate_false_skips_presenter_and_bus():
    """false：TTY/非 TTY 都直接放行；不调用展示实现；不发布命令确认到总线。"""
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.tests._config_fixture import write_config

    wd = scratch_path("cc_gate_off_")
    write_config(wd, "permissions.toml",
                 "[approval]\ncommand_confirmation = false\n",
                 encoding="utf-8")
    called: list = []
    ctx = CommandContext(
        work_dir=wd,
        _confirm_impl=lambda *a: (called.append(a), False)[1])
    for tty in (True, False):
        with _stdio(tty=tty):
            assert ctx.confirm("删除 3 个会话？") is True, "false 必须直接放行"
    assert called == [], f"false 不得调用展示实现（TTY/非 TTY 同一路径）: {called}"
    assert FileApprovalBus(wd).list_pending() == [], \
        "false 不得发布命令确认到总线"
    print("✅ false：TTY/非 TTY 直接放行（不调展示、不发布总线）")


def test_confirm_gate_invalid_config_warns_and_keeps_confirmation():
    """非法值：可见告警 + 保持 true（不得静默关闭确认）。"""
    import warnings

    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.tests._config_fixture import write_config

    wd = scratch_path("cc_gate_bad_")
    write_config(wd, "permissions.toml",
                 '[approval]\ncommand_confirmation = "no"\n',
                 encoding="utf-8")
    calls: list = []
    ctx = CommandContext(
        work_dir=wd,
        _confirm_impl=lambda *a: (calls.append(a), True)[1])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert ctx.confirm("继续？") is True
    assert len(calls) == 1, "非法值不得静默关闭命令确认"
    assert any("command_confirmation" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    print("✅ 非法值：可见告警 + 保持 true（不静默关闭）")


def test_command_confirmation_single_gate_source_guard():
    """源码守卫：命令确认开关只有一个配置读取点 + 一个门禁调用点。"""
    from pathlib import Path

    from deeparche.product.orch.actions import base as actions_base

    root = Path(aui.__file__).resolve().parents[2]
    refs = sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*.py")
        if "tests" not in p.parts
        and "command_confirmation_enabled" in p.read_text(encoding="utf-8"))
    assert refs == [
        "product/orch/actions/approval.py",
        "product/orch/actions/base.py",
        "product/orch/approval.py",
    ], refs
    src = inspect.getsource(actions_base.CommandContext.confirm)
    assert src.index("command_confirmation_enabled") < src.index("_confirm_impl"), \
        "门禁必须在调用展示实现之前"
    print("✅ 单点：配置读取仅 approval.py；门禁仅 CommandContext.confirm")


def test_approval_status_shows_tool_and_command_switches():
    """/approval status 同时展示 tool_confirmation 与 command_confirmation。"""
    from deeparche.product.orch.actions.approval import cmd_approval
    from deeparche.tests._config_fixture import write_config

    wd = scratch_path("cc_status_")
    write_config(wd, "permissions.toml",
                 "[approval]\ntool_confirmation = true\n"
                 "command_confirmation = false\n", encoding="utf-8")
    sink: list = []
    ctx = _ctx(wd, sink)
    cmd_approval(ctx, "")
    text = "\n".join(sink)
    assert "工具权限审批：开启" in text, text
    assert "命令确认：关闭" in text, text
    assert "command_confirmation=false" in text, text
    print("✅ /approval status：两个开关同屏（工具审批开启 · 命令确认关闭）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_kind_is_required_and_validated,
        test_allows_remember_matrix,
        test_pending_renders_command_confirm_not_tool_line,
        test_tool_approval_render_unchanged,
        test_decide_remember_refused_for_command_confirm,
        test_decide_remember_still_works_for_tool_approval,
        test_decide_as_agent_refuses_remember_for_command,
        test_non_tty_explicit_local_refuses_visibly_without_touching_bus,
        test_tty_routes_to_local_panel_not_bus,
        test_tty_local_panel_and_audit_match_tool_approval,
        test_local_audit_routes_through_harness_single_source,
        test_non_tty_publishes_command_request_and_external_answer_allows,
        test_non_tty_deny_answer_cancels_command,
        test_non_tty_explicit_timeout_denies_without_hanging,
        test_e2e_publish_then_command_face_decide_allows,
        test_confirm_gate_default_true_keeps_presenter_payload,
        test_confirm_gate_false_skips_presenter_and_bus,
        test_confirm_gate_invalid_config_warns_and_keeps_confirmation,
        test_command_confirmation_single_gate_source_guard,
        test_approval_status_shows_tool_and_command_switches,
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
        print(f"approval_command_confirm 测试失败 ❌"
              f"（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_command_confirm 测试全部通过 ✅（{len(tests)} 项）")
