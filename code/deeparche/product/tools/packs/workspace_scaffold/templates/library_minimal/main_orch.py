"""编排层最小样例——build_agent 一键装配（契约面：deeparche.orch / llm / builtin）。

用法：
    python main_orch.py "你的任务"
    （密钥经 DEEPSEEK_API_KEY / 来源层 .deeparche/.env 提供）

与 main_agent.py 的关系：
    main_agent.py = 产品服务面（ProductRuntime——会话/命令/成本一体化）
    本文件        = 编排层手动装配（build_agent——看清每一步接了什么）

装配产物（AgentComponents）里可拿到全部组件（llm/tools/session/context/
compaction/loop/cost_tracker）——需要精细控制时直接取用。
"""

import os
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent


def _require_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        print("缺少 DEEPSEEK_API_KEY——请把 .deeparche/.env.example 复制为 "
              ".deeparche/.env 并填入密钥")
        raise SystemExit(2)
    return key


def build_components():
    """装配：LLM 连接 + 工具注入 + 会话/上下文/压缩/循环（build_agent 全包）。"""
    from deeparche.builtin.file_tools import register_file_tools
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.orch.bootstrap import build_agent
    from deeparche.orch.providers import build_llm_client

    llm = build_llm_client(
        protocol="compatible",
        base_url="https://api.deepseek.com",
        api_key=_require_key(),
        model="deepseek-v4.1-flash",
    )

    def register_tools(registry) -> None:
        # 编排层不含内置工具——由调用方注入（此处给最小的文件 + shell）
        register_file_tools(registry, str(APP))
        register_shell_tool(registry, str(APP))

    return build_agent(
        llm=llm,                 # 已构建的连接（也可直接传 api_key/base_url/...）
        work_dir=str(APP),
        max_turns=20,
        register_tools=register_tools,
    )


def main() -> int:
    task = (" ".join(sys.argv[1:]).strip()
            or "列出当前目录的文件，然后写一句总结到 notes.md")
    components = build_components()
    final = ""
    for event in components.loop.run_stream(task):
        if event.type == "text":
            print(event.delta, end="", flush=True)
            final += event.delta or ""
        elif event.type == "tool_call":
            print(f"\n  [工具] {event.tool_name}")
        elif event.type == "tool_result":
            print(f"  [结果] {(event.tool_result or '')[:80]}")
        elif event.type == "done":
            final = event.content or final
    print()
    total = components.cost_tracker.total
    print(f"[tokens] in={total.input_tokens} out={total.output_tokens}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
