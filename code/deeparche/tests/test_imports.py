"""导入测试 - 验证所有模块可以正常导入"""

import os
import sys
from pathlib import Path

# 添加 code 目录到 sys.path
code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.approval import make_checker
# Windows 控制台默认 GBK，无法输出 emoji（UnicodeEncodeError）。
# 统一将 stdout 切换为 UTF-8，保证跨平台可用。
from deeparche.tests._test_bootstrap import (  # 任务E单源
    setup_stdout, scratch_path,
)


def test_core_imports():
    """测试 Core 层导入"""
    from deeparche.core import types, permission, tools, context, hooks
    from deeparche.core import compaction, filters, loop
    print("✅ Core layer imports successful")


def test_llm_imports():
    """测试 LLM 层导入"""
    from deeparche.llm import pricing, stream_parser, adapter, client
    print("✅ LLM layer imports successful")


def test_orch_imports():
    """测试 Orch 层导入（S3 2026-09-12——配置拆分：model_config 平台；
    load_config 产品）"""
    from deeparche.orch import model_config, session
    from deeparche.product.orch import config, hot_reload  # noqa: F401  # 产品编排子域
    print("✅ Orch layer imports successful")


def test_cli_imports():
    """测试 CLI 层导入"""
    # 2026-09-16（F11）：prompts 兼容壳已删除（此前仅本测试引用）
    from deeparche.product.cli import commands, history, renderer, main
    print("✅ CLI layer imports successful")


def test_builtin_imports():
    """测试 Builtin 层导入（2026-08-24——MCP/Skills 工具源独立化）"""
    from deeparche.builtin import file_tools, shell_tool, mcp, skills
    print("✅ Builtin layer imports successful")


def test_core_classes():
    """测试 Core 层核心类可实例化"""
    from deeparche.core.types import Part, Turn, Usage, StreamEvent
    from deeparche.core.permission import Resource, Rule
    from deeparche.core.tools import ToolRegistry
    
    # 测试实例化
    part = Part(type="text", text="test")
    turn = Turn(role="user", parts=[part])
    usage = Usage(input_tokens=100, output_tokens=50)
    event = StreamEvent(type="text", delta="hello")
    policy = make_checker(scratch_path("imports_wd_"), include_user=False)
    rule = Rule("test_*", None, "allow")
    registry = ToolRegistry()
    
    print("✅ Core classes instantiation successful")


def test_llm_classes():
    """测试 LLM 层核心类可实例化"""
    from deeparche.llm.pricing import ModelPricing, CostTracker
    from deeparche.core.types import Usage
    
    pricing = ModelPricing.mimo()
    tracker = CostTracker(pricing)
    usage = Usage(input_tokens=100, output_tokens=50)
    tracker.add(usage)
    
    assert tracker.total.input_tokens == 100
    assert tracker.total.output_tokens == 50
    print("✅ LLM classes instantiation successful")


def test_package_public_surface():
    """顶层公开面守卫（2026-09-10）：__all__ 每个名字可解析。

    防两类问题：幻影导出（__all__ 有名字但模块没有——如已删的
    DisplayBackend/SQLiteSessionManager）与死导出（实现被删但导出未清）。
    """
    import deeparche
    missing = [n for n in deeparche.__all__ if not hasattr(deeparche, n)]
    assert not missing, f"公开面存在无法解析的导出: {missing}"
    print(f"✅ 顶层公开面（{len(deeparche.__all__)} 个导出全部可解析）")


if __name__ == "__main__":
    test_core_imports()
    test_llm_imports()
    test_orch_imports()
    test_cli_imports()
    test_builtin_imports()
    test_core_classes()
    test_llm_classes()
    test_package_public_surface()
    print("\n" + "="*50)
    print("✅ All import tests passed!")
    print("="*50)
