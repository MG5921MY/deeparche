#!/usr/bin/env python3
"""审批**展示方**显式档位测试（T3-P2.5——消灭 `isatty()` 隐含双路）。

为什么必须有这些断言（用户裁定 2026-10-10）
--------------------------------------------
本项目纪律「**一切可控、不走隐含设计**」（`.tasks/PLAN/rg对齐与搜索能力最优路线-20261003.md:82,115`）。
此前"本地弹窗 vs 跨主体总线"由 `sys.stdin/stdout.isatty()` **隐含**决定：不可声明、
不可覆盖、两模式默认语义还不同。本批把它变成**显式档位**（`auto|local|bus`），
`auto` 只是**可见的兼容档**。因此要钉：

1. **优先级与来源诚实**：运行期命令 > 启动参数 > 配置层 > auto，
   且 `source`（runtime/cli/config/default）必须如实（cli 不得显示成 runtime）；
2. **配置层带 mtime 失效**：改 toml **立刻生效**（不需要重启），无变化则零重解析；
   非法值 ⇒ **可见**回退（source 标 config-invalid），不静默当未配置；
3. **显式不等于隐含**：`local` 在非 TTY 下**可见拒绝**（给正确用法）；
   `bus` 在 TTY 下**照样走总线**（新增能力：把 ask 交给外部主体）；
4. **两轴可见**：`/approval` 无参必须把"谁判 + 怎么问"**都**打印；
   `presenter` 子命令即时生效 + 非法值可见报错。

运行：python tests/test_approval_presenter.py
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.orch import approval_presenters as pres          # noqa: E402
from deeparche.product.orch.actions.approval import cmd_approval       # noqa: E402


def _ws() -> str:
    return scratch_path("t3pres_")


def _ctx(wd: str) -> SimpleNamespace:
    lines: list = []
    return SimpleNamespace(work_dir=wd, lines=lines,
                           emit=lambda t, level="info": lines.append(str(t)))


def test_precedence_and_honest_source():
    """优先级：运行期 > 启动参数 > 配置 > auto；来源标签如实。"""
    pres._reset_for_tests()                                          # noqa: SLF001
    wd = _ws()
    plan = pres.resolve(wd, tty=False)
    assert plan.declared == pres.PRESENTER_AUTO and plan.source == "default", plan
    assert plan.effective == pres.PRESENTER_BUS, "非 TTY 下 auto 应推导为 bus"
    assert "auto → bus" in plan.describe() and "来源=default" in plan.describe(), plan.describe()
    assert pres.resolve(wd, tty=True).effective == pres.PRESENTER_LOCAL, "TTY 下 auto ⇒ local"

    pres.set_cli_presenter(wd, pres.PRESENTER_LOCAL)
    p2 = pres.resolve(wd, tty=True)
    assert p2.declared == pres.PRESENTER_LOCAL and p2.source == "cli", p2
    assert p2.effective == pres.PRESENTER_LOCAL

    pres.set_presenter(wd, pres.PRESENTER_BUS)          # 运行期覆盖 > 启动参数
    p3 = pres.resolve(wd, tty=True)
    assert p3.declared == pres.PRESENTER_BUS and p3.source == "runtime", p3
    pres.clear_presenter(wd)
    assert pres.resolve(wd, tty=True).source == "cli", "清除运行期覆盖后回落启动参数"
    print("✅ 优先级与来源诚实（runtime > cli > config > auto；来源标签不混淆）")


def test_config_layer_mtime_invalidation_and_invalid_visible():
    """配置层：改 toml 立刻生效（mtime 失效）；非法值 ⇒ 可见回退（不静默）。"""
    pres._reset_for_tests()                                          # noqa: SLF001
    wd = _ws()
    cfg = Path(wd) / ".deeparche" / "deeparche.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('[approval]\npresenter = "bus"\n', encoding="utf-8")
    p1 = pres.resolve(wd, tty=True)
    assert p1.declared == pres.PRESENTER_BUS and p1.source == "config", p1

    cfg.write_text('[approval]\npresenter = "local"\n', encoding="utf-8")
    p2 = pres.resolve(wd, tty=True)
    assert p2.declared == pres.PRESENTER_LOCAL and p2.source == "config", \
        f"改 toml 必须立刻生效（mtime 失效）：{p2}"

    cfg.write_text('[approval]\npresenter = "weird"\n', encoding="utf-8")
    p3 = pres.resolve(wd, tty=True)
    assert p3.declared == pres.PRESENTER_AUTO, "非法值不得当作声明生效"
    assert p3.source.startswith("config-invalid"), \
        f"非法配置必须**可见**（source 标注），不得静默当未配置：{p3.source}"
    print("✅ 配置层 mtime 失效（改 toml 立刻生效）+ 非法值可见回退")


def test_normalize_errors_and_local_unavailable_scope():
    """未知名可见报错（列可选档）；`local_unavailable` 只对 `local` + 非 TTY 生效。"""
    try:
        pres.normalize("whatever")
        raise AssertionError("未知名必须报错")
    except ValueError as exc:
        msg = str(exc)
        assert all(x in msg for x in pres.PRESENTERS), msg
    pres._reset_for_tests()                                          # noqa: SLF001
    wd = _ws()
    assert pres.local_unavailable(pres.resolve(wd, cli="local", tty=False)) is not None
    assert pres.local_unavailable(pres.resolve(wd, cli="local", tty=True)) is None
    assert pres.local_unavailable(pres.resolve(wd, cli="bus", tty=False)) is None, \
        "bus 在任何环境都可用（TTY 下 = 交给外部主体）"
    local_msg = pres.local_unavailable(
        pres.resolve(wd, cli="local", tty=False))
    assert "终端交互" in local_msg and "弹窗" not in local_msg, local_msg
    print("✅ 未知名可见报错 + `local_unavailable` 只在 local+非 TTY 触发")


def test_command_face_two_axes_and_presenter_subcommand():
    """`/approval` 无参打印**两轴**；`presenter` 子命令即时生效 + 非法值可见报错。"""
    pres._reset_for_tests()                                          # noqa: SLF001
    wd = _ws()
    ctx = _ctx(wd)
    cmd_approval(ctx, "")
    both = "\n".join(ctx.lines)
    assert "审批模式" in both and "审批展示方" in both, \
        f"无参必须把两轴都打印（否则用户不知道另一轴存在）：{both}"

    ctx = _ctx(wd)
    cmd_approval(ctx, "presenter bus")
    out = "\n".join(ctx.lines)
    assert "bus" in out and "runtime" in out, out
    assert pres.resolve(wd).declared == pres.PRESENTER_BUS, "命令必须即刻生效"

    ctx = _ctx(wd)
    cmd_approval(ctx, "presenter status")
    assert "bus" in "\n".join(ctx.lines), ctx.lines

    ctx = _ctx(wd)
    cmd_approval(ctx, "presenter whatever")
    assert any("未知展示方" in ln for ln in ctx.lines), ctx.lines

    ctx = _ctx(wd)
    cmd_approval(ctx, "presenter reset")
    assert pres.get_presenter(wd) is None, "reset 应清除会话覆盖"
    print("✅ 命令面两轴（无参双打印）+ `presenter` 子命令（生效/非法可见/清除）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_precedence_and_honest_source,
        test_config_layer_mtime_invalidation_and_invalid_visible,
        test_normalize_errors_and_local_unavailable_scope,
        test_command_face_two_axes_and_presenter_subcommand,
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
        print(f"approval_presenter 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"approval_presenter 测试全部通过 ✅（{len(tests)} 项）")
