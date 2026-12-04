"""Quickstart：零依赖自定义工具（与内置工具同源注册）。

运行：python code/deeparche/examples/dev/platform/quickstart_tool_simple.py

展示两条等价注册路径（同一 `ToolRegistry`）：
1. `@registry.register(...)` 装饰器（builtin 主用法）；
2. `registry.add(ToolDef(...))` / `registry.add(name=...)` 命令式（product packs 主用法）。

同时提供 `register(registry, *, work_dir)` 入口——把本文件作为
`[tools] paths` 用户工具包入口时，加载器用同一契约注入注册表。
"""

import os
import sys

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.core.tools import ToolRegistry


def register(registry, *, work_dir, tools_config=None):
    """用户工具包入口契约（tool.toml: entry = "本文件.py:register"）。"""

    @registry.register(
        name="hello_tool",
        description="按名字打招呼（零依赖）",
        parameters={"type": "object", "properties": {"name": {"type": "string"}},
                    "required": ["name"]},
        read_only=True,
        risk_level="low",
    )
    def hello_tool(name: str) -> str:
        return f"hello, {name}"

    # 命令式注册 = 同一个表、同一套元数据（与 packs 用法一致）
    registry.add(
        name="echo_tool",
        description="原样回显（命令式注册示例）",
        parameters={"type": "object", "properties": {"text": {"type": "string"}},
                    "required": ["text"]},
        fn=lambda text: f"echo: {text}",
        read_only=True,
        risk_level="low",
    )


def main() -> None:
    registry = ToolRegistry()
    register(registry, work_dir=os.getcwd())
    print("已注册：", registry.names)
    print("hello_tool →", registry.execute("hello_tool", {"name": "world"}))
    print("echo_tool  →", registry.execute("echo_tool", {"text": "同源注册"}))


if __name__ == "__main__":
    main()
