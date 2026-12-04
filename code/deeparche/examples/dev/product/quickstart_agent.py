"""Quickstart：deeparche.Agent 门面（5 行跑起来——教学/嵌入入口）。

运行：python code/deeparche/examples/dev/product/quickstart_agent.py
（需本地级 ./.deeparche/deeparche.toml 或用户级 ~/.deeparche/deeparche.toml
+ 对应 API Key；**本示例无 Mock 路径——按实际 provider key 判断，无 Key 直接显式退出**）

说明：门面与 CLI 同构——复用同一装配链与回合编排（run_turn），
不是教学专用的第二套实现。想深入各层时可看：
- platform/quickstart_kernel.py       内核（六件事最小示例）
- platform/quickstart_orchestrator.py 平台编排（build_agent 显式装配）
- quickstart_api.py                   产品服务契约（事件流/命令表）
"""

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche import Agent
from deeparche.orch.providers import (
    api_key_env_name, load_providers, resolve_api_key,
)
from deeparche.product import (
    load_config, load_env, resolve_session_config,
)


def _require_real_provider_key() -> tuple[str, str]:
    """按当前产品配置解析实际 provider key；无 key 显式退出。"""
    work_dir = str(Path.cwd())
    load_env(work_dir)
    toml_config = load_config(work_dir)
    providers = load_providers(toml_config)
    if not providers:
        raise SystemExit(
            "未配置任何供应商——本示例需真实 LLM；先 deeparche config init 并配置 API Key")
    defaults = resolve_session_config(toml_config)
    name = defaults.agent_provider or next(iter(providers))
    spec = providers.get(name)
    if spec is None:
        raise SystemExit(f"未找到当前供应商 {name!r}——检查配置后重试")
    key = resolve_api_key(spec)
    if not key:
        raise SystemExit(
            f"供应商 {name} 无实际 API Key——请设置 "
            f"{api_key_env_name(spec.api_key)} 环境变量（或 .env）")
    return name, key


def main() -> None:
    # 配置存在不等于有 key：必须按当前 provider 解析实际凭证。
    # 无实际 key ⇒ 明确退出，绝不静默进入真实网络路径。
    _require_real_provider_key()
    # Level 1：构造即装配（配置/供应商/工具/会话全部就绪）
    with Agent() as agent:
        answer = agent.run("用三句话介绍当前项目的目录结构")
        print(answer)
        print(f"\n[session] {agent.session_id}")
        for _ln in agent.cost_tracker.format_summary().splitlines():
            print(f"[cost] {_ln}")

    # Level 2 示例（注释保留——按需启用）：
    #
    # agent = Agent(on_confirm=lambda name, args, risk, sys_reason, model_reason:
    #               "approve")            # 审批回调（缺省 = 拒绝）
    # for ev in agent.stream("继续讲讲 builtin 工具层"):   # 流式事件（api DisplayEvent）
    #     if ev.type == "text":
    #         print(ev.delta, end="", flush=True)
    #
    # session = agent.session_id
    # agent2 = Agent(session_id=session)     # 续接会话（历史恢复）


if __name__ == "__main__":
    main()
