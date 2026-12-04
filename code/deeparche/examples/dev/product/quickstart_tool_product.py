"""Quickstart：依赖产品层能力的自定义工具（内外同源注册）。

运行：python code/deeparche/examples/dev/product/quickstart_tool_product.py

要点：
- 工具函数经闭包依赖**产品公共面** `deeparche.product.make_session_store`
  （会话路径与旁路产物的构造单源）；
- 注册仍走内核 `ToolRegistry`（builtin / product packs / 用户包同一个表）；
- 本文件同款 `register(registry, *, work_dir)` 可直接作为 `[tools] paths`
  工具包入口（tool.toml: entry = "本文件.py:register"）。
"""

import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.core.tools import ToolRegistry
from deeparche.product import make_session_store, sessions_dir


def register(registry, *, work_dir, tools_config=None):
    """用户工具包入口契约——产品能力经装配期注入（文件零 import 亦可）。"""
    store = make_session_store(sessions_dir(work_dir))

    @registry.register(
        name="recent_sessions",
        description="列出本工作区最近会话（产品会话存储只读视图）",
        parameters={"type": "object",
                    "properties": {"limit": {"type": "integer"}},
                    "required": []},
        read_only=True,
        risk_level="low",
    )
    def recent_sessions(limit: int = 5) -> str:
        rows = store.list_sessions()[: max(1, int(limit))]
        if not rows:
            return "（暂无会话）"
        return "\n".join(
            f"{m.session_id}  {m.message_count} msgs  last_active={m.last_active:.0f}"
            for m in rows)


def main() -> None:
    work_dir = Path(tempfile.mkdtemp(prefix="dach_tool_example_"))
    registry = ToolRegistry()
    register(registry, work_dir=work_dir)
    print("已注册：", registry.names)
    print("recent_sessions →")
    print(registry.execute("recent_sessions", {"limit": 3}))


if __name__ == "__main__":
    main()
