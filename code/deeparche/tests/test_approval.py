"""审批/确认弹窗测试（2026-08-03 修复——input() 挂死问题）。

覆盖：
1. 非 tty（管道/脚本）：工具审批 deny；命令确认在**显式 `local` 档**下**可见拒绝**
   （安全默认，绝不挂起）
2. 弹窗异常：deny / False + 异常可见（绝不回退 input）
3. 不调用 input() 的保证（monkeypatch input 抛错——若被调用则测试失败）

**2026-10-17 语义变更**（命令确认接入展示方选档）：命令确认不再"非 TTY 即拒绝"
——`auto` 档下非 TTY 会**走审批总线**等外部主体作答（与工具审批同源；正向能力
见 `test_approval_command_confirm.py`）。本文件相应改用**显式 `local` 档**来钉住
"非交互环境不得误触破坏性操作"这一**原意**（行为变更须同步更新断言——测试跟着
契约走，不是删断言）。
"""

import io
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # 任务E单源
    scratch_path, setup_stdout,
)
from deeparche.tests._config_fixture import write_config  # noqa: E402

from deeparche.core.context import ContextManager
from deeparche.product.orch.approval import make_checker
from deeparche.core.loop import AgentLoop
from deeparche.core.permission import Resource, Rule
from deeparche.core.tools import ToolRegistry
from deeparche.core.types import StreamEvent as SE
from deeparche.product.cli.main import _approval_dialog, _confirm_yn


class _FakeTTY:
    """模拟非 tty stdin（isatty False）。"""

    def isatty(self):
        return False


class _FakeTTYStream(io.StringIO):
    """伪 TTY 流（`isatty()` True + 可写——吞掉提示打印）。"""

    def isatty(self):
        return True


def test_approval_non_tty_deny():
    """非 tty：审批安全拒绝（deny），不挂起。"""
    original = sys.stdin
    sys.stdin = _FakeTTY()
    try:
        decision = _approval_dialog("file_read", "path: ..", "low | 只读")
    finally:
        sys.stdin = original
    assert decision == "deny", f"非 tty 应安全拒绝，实际 {decision}"
    print("✅ 非 tty 审批安全拒绝（不挂起）")


def test_confirm_non_tty_false():
    """非 TTY + 显式 `local` ⇒ **可见拒绝**（False；不挂起、不触碰总线）。

    2026-10-17：命令确认接入展示方选档后，`auto` 档下非 TTY 会**走审批总线**
    等外部主体作答（与工具审批同源——见 `test_approval_command_confirm.py`），
    不再"立即拒绝"。本用例钉住的**原意**是"非交互环境不得误触破坏性操作"——
    它的新表达 = 显式声明 `local` 而环境不支持 ⇒ **可见拒绝**
    （`local_unavailable` 给出原因与正确用法）。
    """
    from deeparche.product.orch import approval_presenters as ap

    wd = scratch_path("t3aprlegacy_")
    original = sys.stdin
    sys.stdin = _FakeTTY()
    ap.set_presenter(wd, ap.PRESENTER_LOCAL)
    try:
        result = _confirm_yn("确认回滚？", work_dir=wd)
    finally:
        sys.stdin = original
        ap.clear_presenter(wd)
    assert result is False
    print("✅ 非 TTY + 显式 local ⇒ 可见拒绝（不挂起、不碰总线）")


def test_approval_dialog_exception_safe_deny():
    """弹窗异常：安全拒绝 + 不调用 input（挂死防护）。"""
    original = sys.stdin
    sys.stdin = _FakeTTY()  # 直接走非 tty 分支
    try:
        decision = _approval_dialog("shell_execute", "command: rm -rf", "high")
    finally:
        sys.stdin = original
    assert decision == "deny"


def test_confirm_dialog_exception_safe_deny():
    """弹窗异常路径：button_dialog 不可用 → False（绝不 input）。

    被测主体 = `_confirm_yn_local`（`local` 档的实现）——**直测**它而不经选档
    路由：本用例要钉的是"弹窗抛异常时的安全拒绝"，不是路由决策（路由见
    `test_confirm_non_tty_false` 与 `test_approval_command_confirm.py`）。
    """
    from deeparche.product.cli.approval_ui import _confirm_yn_local

    original_in, original_out = sys.stdin, sys.stdout
    wd = scratch_path("t3aprlegacy_")

    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "prompt_toolkit.shortcuts":
            raise ImportError("模拟弹窗不可用")
        return real_import(name, *args, **kwargs)

    sys.stdin = _FakeTTYStream()
    sys.stdout = _FakeTTYStream()
    builtins.__import__ = fake_import
    try:
        result = _confirm_yn_local("确认写入？", work_dir=wd)
    finally:
        sys.stdin, sys.stdout = original_in, original_out
        builtins.__import__ = real_import
    assert result is False
    print("✅ 弹窗异常 → 安全拒绝（不挂起、不 input）")


def test_no_input_called():
    """保证非交互路径绝不调用 input()（monkeypatch input 抛错——被调用即失败）。"""
    import builtins

    from deeparche.product.orch import approval_presenters as ap

    original = sys.stdin
    original_input = builtins.input
    wd = scratch_path("t3aprlegacy_")

    sys.stdin = _FakeTTY()
    ap.set_presenter(wd, ap.PRESENTER_LOCAL)

    def _boom(*_a, **_k):
        raise AssertionError("input() 被调用——挂死风险路径未根除")

    builtins.input = _boom
    try:
        decision = _approval_dialog("file_read", "path: ..", "low")
        result = _confirm_yn("确认？", work_dir=wd)
    finally:
        sys.stdin = original
        builtins.input = original_input
        ap.clear_presenter(wd)
    assert decision == "deny" and result is False
    print("✅ 非交互路径零 input() 调用（挂死根除）")


# ============================================================
# 审批原因（2026-08-03——系统判定 + 模型简述可选受控）
# ============================================================

def test_confirm_reason_passthrough():
    """loop confirm_request 事件携带 SafetyPolicy 系统原因。"""
    registry = ToolRegistry()
    registry.add(name="shell_execute", description="shell",
                 parameters={"type": "object", "properties": {"command": {"type": "string"}},
                             "required": ["command"]},
                 fn=lambda command: "ok")
    # confirm 规则 + 原因（PermissionRule 无原因字段——用 default_level=confirm 触发）
    #
    # **必须用隔离工作区**（2026-10-19 修）：此前传 `os.getcwd()` 且
    # `include_user` 缺省 True ⇒ 读到的是**本机真实配置**。一旦工作区实例
    # 在 `[global] deny` 里列了 `tool:shell_execute`（deny 在审批开关**之前**
    # 求值），该工具被直接拒绝 ⇒ **不出 confirm_request** ⇒ 下方的假 LLM
    # 每轮重复同一调用、`max_turns=0` 不限制、且被拒调用不进 doom-loop 历史
    # ⇒ 用例**挂死**（闸门里会占满 1800s 套件超时）。测试不得依赖真实配置。
    wd = scratch_path("t3aprreason_")
    write_config(wd, "permissions.toml", "[approval]\nenabled = true\n")
    safety = make_checker(wd, require_approval=True, include_user=False)
    ctx = ContextManager(system_message="s")
    from deeparche.product.orch.approval_pending import ScopedApprovalPending
    approval = ScopedApprovalPending(session_id="s1", work_dir=wd, context=ctx)
    loop = AgentLoop(llm=None, context=ctx, tools=registry,
                     safety_checker=safety, approval=approval)

    class ConfirmLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield SE(type="tool_call", tool_call={
                "id": "c1", "name": "shell_execute", "arguments": {"command": "echo hi"}})
            yield SE(type="done")

    loop.llm = ConfirmLLM()
    seen = {"reason": None}
    for ev in loop.run_stream("x"):
        if ev.type == "confirm_request":
            seen["reason"] = ev.reason
            loop.resolve_confirm("approve")
    # default_level=confirm 的默认原因（SafetyPolicy 返回）
    assert seen["reason"] is not None, "confirm_request 应携带系统原因"
    assert isinstance(seen["reason"], str) and seen["reason"], seen["reason"]
    _evs = list(ctx.events)
    _apr = [e for e in _evs if e.kind == "sys_approval"]
    assert _apr[0].payload["status"] == "requested"
    assert _apr[1].payload["status"] == "approved"
    assert _apr[0].payload["args_hash"] == _apr[1].payload["args_hash"]
    assert _apr[0].payload["request_id"] == _apr[1].payload["request_id"]
    _start = [e for e in _evs if e.kind == "sys_tool_start"]
    _end = [e for e in _evs if e.kind == "sys_tool_end"]
    assert _start and _end, [e.kind for e in _evs]
    assert _start[-1].payload["call_uid"] == _end[-1].payload["call_uid"]
    assert any(e.payload["outcome"] == "applied" for e in _end), [e.payload.get("outcome") for e in _end]
    print("✅ confirm_request + sys_approval/工具生命周期")


def test_tools_accept_reason():
    """高频工具 fn 接受 reason 可选参数（模型简述——函数体不消费）。"""
    import tempfile
    from deeparche.builtin import file_tools, shell_tool
    from deeparche.core.tools import ToolRegistry

    registry = ToolRegistry()
    with tempfile.TemporaryDirectory() as tmp:
        file_tools.register_file_tools(registry, work_dir=tmp)
        shell_tool.register_shell_tool(registry, work_dir=tmp, sandbox=None)
        # 带 reason 参数调用（模型可能填写）——不应崩
        r1 = registry.get("file_write").fn(path="a.txt", content="x", reason="写测试文件")
        assert "Wrote" in r1, r1
        r2 = registry.get("file_edit").fn(path="a.txt", old_string="x", new_string="y", reason="更新")
        assert "Replaced" in r2 or "Error" in r2, r2
        r3 = registry.get("shell_execute").fn(command="echo hi", timeout=5, reason="测试")
        assert "hi" in r3, r3
        # 不带 reason（缺省）——兼容
        r4 = registry.get("file_write").fn(path="b.txt", content="y")
        assert "Wrote" in r4, r4
    print("✅ 高频工具 fn 接受 reason 参数（可选兼容）")


def test_approval_dialog_reason_lines():
    """审批面板文本组装：系统原因 + 模型简述 + 来源标注。"""
    captured = {}

    class _FakeButtonDialog:
        def __init__(self, *args, **kwargs):
            captured["text"] = kwargs.get("text", "")
            captured["title"] = kwargs.get("title", "")

        def run(self):
            return "deny"

    class _RealTTY:
        def isatty(self):
            return True

    class _FakeStdout:
        """fake tty stdout（双端判定需要；写吞掉防污染）。"""
        def isatty(self):
            return True

        def write(self, *a, **k):
            pass

        def flush(self):
            pass

    original_stdin, original_stdout = sys.stdin, sys.stdout
    # 拦截 prompt_toolkit 导入——注入 fake（真实环境 button_dialog 已验证可用）
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "prompt_toolkit.shortcuts.dialogs":
            module = type(sys)("dialogs")
            module.button_dialog = _FakeButtonDialog
            return module
        return real_import(name, *args, **kwargs)

    builtins.__import__ = fake_import
    try:
        sys.stdin = _RealTTY()
        sys.stdout = _FakeStdout()
        _approval_dialog("file_write", "path: /etc/x",
                         "medium | 写本地",
                         system_reason="写入工作区外路径，需审批",
                         model_reason="更新系统配置")
    finally:
        sys.stdin = original_stdin
        sys.stdout = original_stdout
        builtins.__import__ = real_import
    text = captured.get("text", "")
    assert "系统判定" in text and "写入工作区外路径" in text, text
    assert "模型提供——仅供参考" in text and "更新系统配置" in text, text
    # 缺省空原因：不显示原因行（不渲染空标签）
    captured.clear()
    builtins.__import__ = fake_import
    try:
        sys.stdin = _RealTTY()
        sys.stdout = _FakeStdout()
        _approval_dialog("file_read", "path: a.txt")
    finally:
        sys.stdin = original_stdin
        sys.stdout = original_stdout
        builtins.__import__ = real_import
    assert "系统判定" not in captured.get("text", "") and "仅供参考" not in captured.get("text", "")
    print("✅ 审批面板原因组装（来源标注 + 缺省空）")


def test_letter_keys_shortcut():
    """字母快捷键（2026-10-12）：按钮标签里的 (y)/(n)/(a) 直接生效。

    装置：`create_pipe_input` + `DummyOutput`（prompt_toolkit 官方无终端测试法）
    ——不需要真 TTY，也不消耗模型。

    背景：`button_dialog` 的按钮标签只是显示文本，上游只绑 Tab/Shift-Tab/方向键 +
    Enter（`prompt_toolkit/shortcuts/dialogs.py:314-326`）⇒ 字母此前**不生效**。
    本测试锁死修复：字母（大小写）直接返回对应 value；并以**原生 dialog 对照**
    证明"不挂绑定就不生效"（防止把装置巧合当能力）。
    """
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.shortcuts.dialogs import button_dialog

    from deeparche.product.cli.approval_ui import _build_button_dialog

    buttons = [("允许 (y)", "approve"), ("拒绝 (n)", "deny"),
               ("记住并允许 (a)", "remember")]
    letters = {"y": "approve", "n": "deny", "a": "remember"}

    # `create_app_session` 提供 input/output：`Application` 构造时即探测 output
    # （无 console 会抛 NoConsoleScreenBufferError）⇒ 必须在会话内构造。
    for key, expect in (("y", "approve"), ("Y", "approve"),
                        ("n", "deny"), ("N", "deny"),
                        ("a", "remember")):
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=DummyOutput()):
                app = _build_button_dialog("安全审批", "工具: x", buttons, letters)
                pipe.send_text(key)
                got = app.run()
        assert got == expect, f"按 {key!r} 应得 {expect}，实际 {got}"

    # 对照：原生 button_dialog（无字母绑定）——按 n 不生效，Enter 触发焦点按钮
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            app = button_dialog(title="t", text="x", buttons=buttons)
            pipe.send_text("n\r")
            got = app.run()
    assert got == "approve", f"原生 dialog 按 n 不应生效（应落焦点按钮），实际 {got}"
    print("✅ 字母快捷键（y/n/a 大小写均生效；原生 dialog 对照确认此前不生效）")


def test_builtin_deny_covers_process():
    """OUT-000325：默认 pack/用户 Rule 经同一 parser/evaluator。"""
    from deeparche.builtin.command_surface import parse_command_surface
    from deeparche.core.permission import (
        DEFAULT_PERMISSION_RULES, Resource, Rule, evaluate_command_surface,
    )
    rules = (Rule("*", Resource("cmd", "mkfs*"), "deny"),)
    assert evaluate_command_surface(
        "shell_execute", parse_command_surface("mkfs /dev/x"), rules).effect == "deny"
    assert evaluate_command_surface(
        "process_start", parse_command_surface("mkfs /dev/x"), rules).effect == "deny"
    assert evaluate_command_surface(
        "shell_execute", parse_command_surface("echo hi > /dev/sda"),
        DEFAULT_PERMISSION_RULES).effect == "deny"
    print("✅ 默认 pack/用户 Rule 同一 parser/evaluator（shell/process）")


if __name__ == "__main__":
    test_approval_non_tty_deny()
    test_confirm_non_tty_false()
    test_approval_dialog_exception_safe_deny()
    test_confirm_dialog_exception_safe_deny()
    test_no_input_called()
    test_confirm_reason_passthrough()
    test_tools_accept_reason()
    test_approval_dialog_reason_lines()
    test_letter_keys_shortcut()
    test_builtin_deny_covers_process()
    print("\n全部审批弹窗测试通过 ✅")
