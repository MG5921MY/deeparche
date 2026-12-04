#!/usr/bin/env python3
"""
配置级 hook 加载测试（2026-08-16——A2）。

覆盖：
- 加载成功（六方法 hook 实例化 + 顺序保持）
- 格式非法/文件不存在/类未继承 AgentHook/实例化失败 → ValueError（显式）
- agent.toml [agent] hooks 解析（AgentPreset.hooks）

运行：python tests/test_hooks_loader.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源


def _write_hook_module(work: Path, name: str, class_name: str, body: str) -> Path:
    p = work / name
    p.write_text(body, encoding="utf-8")
    return p


def test_load_hooks_success():
    """加载成功：AgentHook 子类实例化 + 顺序保持。"""
    from deeparche.product.orch.hooks_loader import load_hooks

    work = Path(tempfile.mkdtemp(prefix="hooks_ok_"))
    _write_hook_module(work, "h1.py", "HookOne", (
        "from deeparche.core.hooks import AgentHook\n"
        "class HookOne(AgentHook):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.tag = 'one'\n"
    ))
    _write_hook_module(work, "h2.py", "HookTwo", (
        "from deeparche.core.hooks import AgentHook\n"
        "class HookTwo(AgentHook):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.tag = 'two'\n"
    ))
    hooks = load_hooks(["h1.py:HookOne", "h2.py:HookTwo"], str(work))
    assert len(hooks) == 2
    assert hooks[0].tag == "one" and hooks[1].tag == "two", "顺序应与 spec 一致"
    print("✅ load_hooks 成功（AgentHook 子类实例化 + 顺序）")


def test_load_hooks_errors():
    """四类失败 → ValueError（显式报错——不静默）。"""
    from deeparche.core.hooks import AgentHook
    from deeparche.product.orch.hooks_loader import load_hooks

    work = Path(tempfile.mkdtemp(prefix="hooks_err_"))
    cases = [
        ("格式非法", "no-colon", None),
        ("文件不存在", "missing.py:MissingHook", None),
    ]
    for label, spec, _ in cases:
        try:
            load_hooks([spec], str(work))
            assert False, f"{label} 应 ValueError"
        except ValueError:
            pass

    # 类未继承 AgentHook
    _write_hook_module(work, "badcls.py", "NotHook", "class NotHook:\n    pass\n")
    try:
        load_hooks(["badcls.py:NotHook"], str(work))
        assert False, "非 AgentHook 类应 ValueError"
    except ValueError as exc:
        assert "必须继承 AgentHook" in str(exc)

    # 类不存在
    _write_hook_module(work, "nocl.py", "X", "class Y:\n    pass\n")
    try:
        load_hooks(["nocl.py:Nope"], str(work))
        assert False, "类不存在应 ValueError"
    except ValueError as exc:
        assert "类不存在" in str(exc)

    # 实例化失败（要求无参构造）
    _write_hook_module(work, "badinit.py", "BadInit", (
        "from deeparche.core.hooks import AgentHook\n"
        "class BadInit(AgentHook):\n"
        "    def __init__(self, required):\n"
        "        super().__init__()\n"
    ))
    try:
        load_hooks(["badinit.py:BadInit"], str(work))
        assert False, "实例化失败应 ValueError"
    except ValueError as exc:
        assert "实例化失败" in str(exc)
    print("✅ load_hooks 四类失败显式 ValueError（格式/文件/契约/构造）")


def test_preset_hooks_parsed():
    """agent.toml [hooks].paths 解析进 AgentPreset.hooks（绝对化）。"""
    from deeparche.product.orch.agents import load_preset

    work = Path(tempfile.mkdtemp(prefix="preset_hooks_"))
    preset_dir = work / "myagent"
    preset_dir.mkdir()
    (preset_dir / "agent.toml").write_text(
        '[agent]\ndescription = "测试"\n'
        '[hooks]\npaths = ["hooks.py:MyHook"]\n',
        encoding="utf-8")
    preset = load_preset(preset_dir)
    assert preset is not None
    assert len(preset.hooks) == 1 and preset.hooks[0].endswith(":MyHook"), \
        preset.hooks
    hook_file = Path(preset.hooks[0].rsplit(":", 1)[0])
    assert hook_file.is_absolute() and hook_file == (preset_dir / "hooks.py")
    print("✅ agent.toml [hooks].paths 解析（AgentPreset.hooks 绝对化）")


if __name__ == "__main__":
    tests = [
        test_load_hooks_success,
        test_load_hooks_errors,
        test_preset_hooks_parsed,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nhook 加载测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nhook 加载测试全部通过 ✅（{len(tests)} 项）")
