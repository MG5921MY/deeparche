#!/usr/bin/env python3
"""命令确认在**非 TTY**下的总线语义（2026-10-20 真实 CLI 测试 + 用户裁定 C）。

背景（含一次自我纠正）
----------------------
本轮先发现：`/revert <label>` 在 `--exec` 下挂住不返回。当时的判断是"批处理
没有决策方 ⇒ 必挂"，于是在产品代码里加了 `batch` 档做 fail-fast。

**该判断是错的**，两个原因：
1. `--exec` 的执行序列里确实没有 `/pending` + `/decide` 的回合，但**外部主体**
   （另一个终端、父代理）可以作答——实测发布到总线后面板会打印待批 id 与
   `/decide … allow|deny`，外部 approve 后 0.06s 即继续执行；
2. "看不到面板"是**缓冲假象**：管道捕获 + 超时杀进程时 Python 的块缓冲丢失，
   面板其实已经打印了（与 reviewer 那次同一个坑）。

fail-fast 的代价是砍掉一个可用能力（`--exec` 下 `/revert`、
`/sessions delete` 永久不可用）。用户裁定 C：回退特判，恢复总线等待，并在
**等待发生的地方**提示"无人作答会一直等、要不要设上限"。

覆盖
----
- 非 TTY 确认 → 发布到总线 + 面板可见（`需要确认（非交互环境）` / 待批 id /
  `/decide … 作答`）；
- 外部 `allow` → 确认返回 True；外部 `deny` → 返回 False；
- 面板在无超时时给出 `DACH_APPROVAL_TIMEOUT_S` 提示（"卡住时知道自己在等什么"）；
- 结构锁（反向）：`_build_command_ctx` 的 `confirm=` 必须经 `_make_confirm`
  注入，且 **`_make_confirm` 不得再出现 `batch` 形参**——防止有人把"批处理
  一律拒绝"的特判加回来。

运行：python tests/test_cli_confirm_bus.py
"""

import ast
import io
import os
import sys
import threading
import time

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.cli.main import _make_confirm                    # noqa: E402
from deeparche.product.orch.approval_api import (                       # noqa: E402
    APPROVE, DENY, FileApprovalBus,
)


def _capture(fn, *a, **kw):
    """在同一线程里跑确认原语并捕获其 stdout（面板可见性断言用）。"""
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        result = fn(*a, **kw)
    finally:
        sys.stdout = old
    return result, buf.getvalue()


def _answer_when_published(bus: FileApprovalBus, decision: str,
                           timeout: float = 20.0) -> dict:
    """后台线程：等到请求出现在总线上就作答，返回观测到的请求载荷。"""
    seen: dict = {}

    def _run() -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for req in bus.list_pending():
                seen["id"] = req.request_id
                seen["kind"] = str(getattr(req, "kind", ""))
                seen["timeout_s"] = getattr(req, "timeout_s", "?")
                seen["reason"] = getattr(req, "system_reason", "")
                bus.decide(req.request_id, decision, decider="test")
                return
            time.sleep(0.05)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    return seen, th


def test_non_tty_publishes_and_panel_is_visible() -> None:
    """非 TTY：确认**发布到总线**，且面板把待批 id 与作答命令打出来。"""
    wd = scratch_path("confirm_bus_")
    confirm = _make_confirm(wd)
    bus = FileApprovalBus(wd)

    seen, th = _answer_when_published(bus, APPROVE)
    result, out = _capture(confirm, "回退到 检查点 t-a？", "/sessions revert context event", "evt-1")
    th.join(timeout=5)

    assert "id" in seen, "确认必须发布到总线（外部主体才看得到）"
    assert seen["kind"] == "command", f"命令确认的 kind 应为 command：{seen}"
    assert result is True, "外部 approve ⇒ 确认结果为是"
    for must in ("需要确认（非交互环境）", "待批 id=", "/decide",
                 "作答"):
        assert must in out, f"面板缺 {must!r}：{out!r}"


def test_external_deny_cancels() -> None:
    """外部 deny ⇒ 确认结果为否（安全默认不变）。"""
    wd = scratch_path("confirm_bus_deny_")
    confirm = _make_confirm(wd)
    bus = FileApprovalBus(wd)

    seen, th = _answer_when_published(bus, DENY)
    result, _out = _capture(confirm, "确认？", "/sessions revert both turn", "1")
    th.join(timeout=5)

    assert "id" in seen, "请求应已发布"
    assert result is False, "外部 deny ⇒ 确认结果为否"


def test_panel_points_to_timeout_switch() -> None:
    """无超时时，面板要告诉用户"怎么给这个等待设上限"。"""
    wd = scratch_path("confirm_bus_hint_")
    confirm = _make_confirm(wd)
    bus = FileApprovalBus(wd)

    seen, th = _answer_when_published(bus, DENY)
    _result, out = _capture(confirm, "确认？", "/sessions revert both turn", "1")
    th.join(timeout=5)

    assert seen.get("timeout_s") is None, "缺省应无超时（无限等）"
    assert "DACH_APPROVAL_TIMEOUT_S" in out, \
        f"面板应给出超时开关提示（卡住时能自救）：{out!r}"


def test_no_batch_shortcut_returns() -> None:
    """结构锁（反向）：`_make_confirm` 不得再有 `batch` 形参。

    这条守着"批处理一律拒绝"的特判不被加回来——它曾以"批处理没有决策方"为
    由砍掉了一个可用能力（外部主体本可作答）。T5 后命令确认由 Harness
    `command.execute(confirm=...)` 注入，`_make_confirm` 位于 repl。
    """
    src_path = os.path.join(
        code_dir, "deeparche", "product", "cli", "repl.py")
    with open(src_path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())

    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "_make_confirm"),
              None)
    assert fn is not None, "未找到 _make_confirm"
    params = [a.arg for a in fn.args.args] + [a.arg for a in fn.args.kwonlyargs]
    assert "batch" not in params, \
        f"_make_confirm 不应再有 batch 形参（实际：{params}）——批处理同样走总线"

    dispatch = next((n for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef)
                     and n.name == "_dispatch_business_command"), None)
    assert dispatch is not None, "未找到 _dispatch_business_command"
    call = next((n for n in ast.walk(dispatch)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "command"), None)
    assert call is not None, "未找到 control.command 调用"
    confirm_kw = next((k for k in call.keywords if k.arg == "confirm"), None)
    assert confirm_kw is not None, "未传 confirm"
    value = confirm_kw.value
    assert isinstance(value, ast.Call) and \
        getattr(value.func, "id", "") == "_make_confirm", \
        f"confirm 必须经 _make_confirm 注入（实际 {ast.unparse(value)[:60]}）"
    assert not any(k.arg == "batch" for k in value.keywords), \
        "confirm 注入不应带 batch= 实参"


def main() -> None:
    setup_stdout()
    tests = [
        test_non_tty_publishes_and_panel_is_visible,
        test_external_deny_cancels,
        test_panel_points_to_timeout_switch,
        test_no_batch_shortcut_returns,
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
        print(f"cli_confirm_bus 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"cli_confirm_bus 测试全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
