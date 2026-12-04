#!/usr/bin/env python3
"""运行期能力钩子**接线锁**（2026-10-15 P2-a）。

**缺陷背景**（用户实测报障）：`/cd`、`/workspace use` 报「本面暂不支持运行时切换
目录」；`/sandbox <模式>` 报「本面暂不支持运行期切换沙箱」。根因**两个独立缺陷**：
  D1 **注错对象**：CLI 把 `rebind_sandbox` 赋给 `context`（ContextManager），
     而命令读的是 `command_ctx`（CommandContext）——全仓零消费者 = 死代码；
  D2 **完全缺失**：CLI 侧没有 `reload_workspace` 的实现与注入。
⇒ 既有测试（`test_cwd_command.py` / `test_runtime_commands.py`）都用**手工假 ctx**
只测 handler 逻辑 ⇒ **接线层无锁**，缺陷可长期存活。

本测试补上**接线锁**：断言"凡注册了这些命令的面，其命令上下文必注入对应钩子"，
并**禁止**回潮到旧对象/旧名。

判据：
  L1 CLI：`command_ctx.reload_workspace` / `command_ctx.rebind_sandbox` 已注入
  L2 CLI：**不得**赋给 `context`（防 D1 回潮——那是死代码）
  L3 服务面：`ProductRuntime.command_context()` 注入两个钩子（`overrides.setdefault`）
  L4 服务面：`ProductRuntime.reload_workspace` / `rebind_sandbox` 方法存在
  L5 命令注册表：`/cd` `/workspace use` `/sandbox` 在册（命令面存在才谈接线）
  L6 旧名 `rebind_work_dir` 已无残留（语义升级为 `reload_workspace`）

红证（手工）：注释掉 `cli/main.py` 的 `command_ctx.reload_workspace = …` ⇒ L1 立即红。
运行：python tests/test_rebind_wiring.py
"""

import pathlib
import sys

code_dir = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.core.tools import ToolRegistry
from deeparche.product.api.commands import register_commands
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

_PKG = pathlib.Path(code_dir) / "deeparche"


def _src(*parts: str) -> str:
    return (_PKG.joinpath(*parts)).read_text(encoding="utf-8")


def test_l1_l2_cli_injects_into_command_ctx_only():
    """L1/L2：CLI 把钩子注入 `command_ctx`，且**不得**注入 `context`（防 D1 回潮）。

    只认**非注释行**——否则"把注入行注释掉"也能骗过本锁（红证已验证该鉴别力）。
    """
    src = _src("product", "cli", "main.py")
    code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
    for hook in ("reload_workspace", "rebind_sandbox"):
        assert any(f"command_ctx.{hook} = " in ln for ln in code_lines), \
            f"CLI 未把 {hook} 注入 command_ctx（命令读的就是它）——接线缺失"
    # D1 回潮守卫：钩子赋给 `context`（ContextManager）⇒ 命令永远读不到（死代码）
    for hook in ("reload_workspace", "rebind_sandbox", "rebind_work_dir"):
        assert not any(f"context.{hook} = " in ln for ln in code_lines), \
            f"CLI 又把 {hook} 赋给 `context` 了（注错对象——命令读 command_ctx）"
    # 2026-11-07 OUT-000146：序列入口走 API 薄包装，不再直连 orch.reload
    assert "from deeparche.product.api import reload_workspace as _seq" in src, \
        "CLI reload 必须经 product.api.reload_workspace"
    assert "product.orch.reload" not in src, "CLI 不得直接 import product.orch.reload"
    print("✅ L1/L2 CLI：钩子注入 command_ctx；reload 经 API 薄包装（未回潮）")


def test_l3_l4_service_face_injects_and_implements():
    """L3/L4：服务面注入两个钩子，且两个方法存在。"""
    src = _src("product", "api", "runtime.py")
    code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
    for hook in ("reload_workspace", "rebind_sandbox"):
        assert any(f'overrides.setdefault("{hook}", self.{hook})' in ln
                   for ln in code_lines), \
            f"服务面未注入 {hook}（飞书经 ProductRuntime 继承 ⇒ 三面齐的前提）"
        assert f"def {hook}(self" in src, f"服务面缺 {hook} 方法"
    # 序列单源：API 薄包装委托 reload.py（不得自造重建序列）
    assert "from deeparche.product.api import reload_workspace as _seq" in src, \
        "服务面 reload_workspace 必须委托 product.api.reload_workspace"
    assert "product.orch.reload" not in src, "服务面不得直接 import product.orch.reload"
    api_init = _src("product", "api", "__init__.py")
    assert "def reload_workspace" in api_init, "API 缺 reload_workspace 薄包装"
    assert "from deeparche.product.orch.reload import reload_workspace as _seq" in api_init, \
        "API 薄包装必须委托 product/orch/reload.py（序列单源）"
    print("✅ L3/L4 服务面：两钩子已注入 + 方法存在 + API 薄包装委托序列")


def test_l5_commands_registered():
    """L5：命令面存在（`/cd` `/workspace use` `/sandbox`）。"""
    reg = ToolRegistry()
    register_commands(reg)
    names = set(reg.command_names())
    for name in ("/cd", "/workspace", "/sandbox"):
        assert name in names, f"{name} 不在命令注册表：{sorted(names)}"
    print("✅ L5 命令面在册（/cd · /workspace · /sandbox）")


def test_l6_no_legacy_name():
    """L6：旧名 `rebind_work_dir` 在**产品源码**中无残留（语义已升级）。

    只扫 `deeparche/product/**`（tests 里刻意保留旧名作守卫/历史说明，不算残留）。
    """
    hits = []
    for path in (_PKG / "product").rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        text = path.read_text(encoding="utf-8")
        if "rebind_work_dir" in text:
            # 允许出现在"历史说明"注释里（说明升级来源），但不得是**代码引用**
            for no, line in enumerate(text.splitlines(), 1):
                if "rebind_work_dir" in line and not line.strip().startswith("#"):
                    hits.append(f"{path.relative_to(_PKG)}:{no}")
    assert not hits, f"旧名 rebind_work_dir 仍有代码引用（应已改 reload_workspace）：{hits}"
    print("✅ L6 旧名无代码残留（注释中的历史说明允许保留）")


if __name__ == "__main__":
    setup_stdout()
    tests = [test_l1_l2_cli_injects_into_command_ctx_only,
             test_l3_l4_service_face_injects_and_implements,
             test_l5_commands_registered,
             test_l6_no_legacy_name]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n接线锁测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n接线锁测试全部通过 ✅（{len(tests)} 项）")
