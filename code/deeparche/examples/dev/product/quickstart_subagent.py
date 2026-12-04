"""
Quickstart：子代理编排（orch/subagent——调度器 + 审批通道 + 管理工具集）。

覆盖（0.3.1 语义——子代理 = 主智能体启用的另一个完整智能体实例）：
1. 装配自动实例化（assemble_session——[agents] 配置/预设自动注册）
2. 同步子代理（run_subagent——"工具即子代理"：独立上下文执行）
3. 审批通道（confirm_handler 回调——恒上浮语义：None = pending 上浮用户
   （父 tick 弹窗——同步执行同样生效——2026-08-19 定稿））
4. 后台子代理（run_subagent_background——完成结果经 background_runner
   drain_results 取回；子会话独立记账，父 report 可按 subagent:<id>
   owner 聚合）
5. 管理工具集（subagent_wait/status/cancel/session/list/cancel_all——
   模型可见的工具接口——装配注入）
6. model_info 目录（allow_model_change 开启时——供应商/模型/成本/能力）

运行：python code/deeparche/examples/dev/product/quickstart_subagent.py
（需本地级 ./.deeparche/deeparche.toml 或用户级 ~/.deeparche/deeparche.toml
+ 实际 provider API Key；无 provider/无实际 key 时明确提示并退出，不启动。
`result.subagent_mgr` 为 `AssemblyResult` 字段，P3 后仍由主装配注入。）
"""

import os
import sys

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

from deeparche.product import (AssemblyConfig, SessionOverrides,
                               assemble_session, load_config, load_env,
                               resolve_session_config, resolve_work_dir)
from deeparche.orch.providers import (api_key_env_name, load_cost_presets,
                                      load_providers, resolve_api_key,
                                      select_model)
from deeparche.builtin.subagent_tool import register_subagent_tool


# ============================================================
# 1. 装配（子代理管理器自动实例化——agent 预设驱动）
# ============================================================

def assemble() -> tuple[AssemblyConfig, object]:
    """装配——subagent_configs 来自 agent 预设（mode="all"）自动注册。

    <work_dir>/.deeparche/agents/research/agent.toml 示例：
        [agent]
        name = "research"
        description = "检索类子代理（只读工具）"
        mode = "all"
        execution_mode = "auto"      # auto | sync | async（执行模式约束）
    """
    wd = resolve_work_dir()      # 工作目录单源（F7：不各处各取一次 cwd）
    load_env(wd)                 # 来源层 .env 先就绪（load_config 不加载它）
    toml_config = load_config(wd)
    session_defaults = resolve_session_config(toml_config)
    providers = load_providers(toml_config)
    if not providers:
        raise SystemExit("错误: 未配置任何供应商——本示例需真实配置/API Key")
    cost_presets = load_cost_presets(toml_config)
    active_name = (session_defaults.agent_provider or next(iter(providers)))
    active_spec = providers.get(active_name)
    if active_spec is None:
        raise SystemExit(f"错误: 未找到供应商 {active_name!r}（检查配置）")
    api_key = resolve_api_key(active_spec)
    if not api_key:
        raise SystemExit(
            f"错误: 供应商 {active_name} 无实际 API Key——请设置 "
            f"{api_key_env_name(active_spec.api_key)} 环境变量（或 .env）")
    model = select_model(active_spec, None)
    cfg = AssemblyConfig(
        work_dir=wd,
        toml_config=toml_config,
        args=type("Args", (), {
            "thinking": True, "thinking_effort": None,
            "image": None, "audio": None, "video": None,
        })(),
        # 会话级显式覆盖（示例：最多 10 轮；None = 未显式，用 toml/智能体预设）
        overrides=SessionOverrides(max_turns=10),
        active_spec=active_spec,
        api_key=api_key,
        start_model=model,
        pricing=None,
        media_exts=frozenset(),
        tools_cfg=toml_config.get("tools", {}),
        prompts_cfg=toml_config.get("prompts", {}),
        safety_cfg=toml_config.get("safety", {}),
        register_tools=lambda reg: None,
        subagent_tool_register=lambda reg, mgr: register_subagent_tool(reg, mgr),
        wait_policy="detach",
        # 0.3.1（模型选择能力/独立记账——装配传入）
        providers=providers,
        cost_presets=cost_presets,
    )
    result = assemble_session(cfg)
    print(f"  子代理类型: {', '.join(sorted(result.subagent_configs))}")
    print(f"  配额: 并发≤{result.subagent_policy['max_concurrent']} "
          f"总数≤{result.subagent_policy['max_total']} | "
          f"最大深度: {result.subagent_policy.get('max_depth')} | "
          f"模型选择: {result.subagent_policy.get('allow_model_change')}")
    return cfg, result


# ============================================================
# 2. 同步子代理 + 审批通道（confirm_handler）
# ============================================================

def sync_subagent_demo(result) -> None:
    """同步子代理：run_subagent 直接执行（spawn+wait 合一）。

    confirm_handler：子代理内部工具调用的审批决策回调（任意线程安全）——
    返回 "approve" 放行 / 其他拒绝。None = pending 上浮用户（2026-08-19
    定稿——审批恒上浮——父主线程 tick 弹窗——同步执行同样生效——
    超时兜底拒绝——可恢复）。
    """
    print("\n=== 同步子代理（run_subagent + 审批回调）===")
    mgr = result.subagent_mgr
    if mgr is None:
        print("  [跳过] 未配置子代理（[agents] 节）")
        return

    def confirm_handler(ev) -> str:
        # 子代理内部确认请求（如工作区外路径）——生产：展示层弹窗
        print(f"  [子代理审批] {ev.tool_name} — 自动批准（示例）")
        return "approve"

    sub = mgr.run_subagent(
        "列出当前目录的文件名（用 file_glob **/* 或 shell）",
        subagent_type="research" if "research" in result.subagent_configs else None,
        confirm_handler=confirm_handler,
    )
    print(f"  状态: {sub.status} | 深度: {sub.depth}")
    if sub.output:
        print(f"  输出摘要: {sub.output[:200]}")


# ============================================================
# 3. 后台子代理（主回合不等待——结果经 drain_results 取回）
# ============================================================

def background_subagent_demo(result) -> None:
    """后台子代理：run_subagent_background 提交——主回合立即继续。

    完成结果：wait_all（主回合内）或 drain_results（回合外轮询——
    CLI 输入前 / TUI 每秒刷新）取回；结果注入下轮 user 前缀。
    子代理 usage 进自己的会话/tracker；父 cost_report 以
    owner=subagent:<id> 显式聚合 child entries（不写父 tracker、
    不静默丢失）。
    """
    print("\n=== 后台子代理（run_subagent_background）===")
    mgr = result.subagent_mgr
    if mgr is None:
        print("  [跳过] 未配置子代理")
        return
    task_id = mgr.run_subagent_background(
        "数一下当前目录有多少个 .py 文件",
        subagent_type="research" if "research" in result.subagent_configs else None,
    )
    print(f"  已提交: {task_id}（主回合不等待）")
    # 回合外轮询取结果（展示层 drain 点——CLI 输入前/状态刷新）
    import time
    deadline = time.time() + 180
    while time.time() < deadline:
        completed = result.background_runner.drain_results()
        if completed:
            print(f"  完成: {completed[0][:200]}")
            return
        time.sleep(1)
    print("  [超时] 180s 未完成")


# ============================================================
# 4. 管理工具集（subagent_wait/status/cancel/session/list/cancel_all）
# ============================================================

def management_tools_demo(result) -> None:
    """管理工具集（0.3.1——用户语义 a-f 全覆盖——装配注入模型可见）：
    subagent_wait/status/cancel（生命周期）+ subagent_session（会话记录
    完整/检索）+ subagent_list（列表+配额）+ subagent_cancel_all（批量）。
    本示例展示程序化等价物（list/session——只读）。"""
    print("\n=== 管理工具集（list/session——只读）===")
    mgr = result.subagent_mgr
    if mgr is None:
        return
    # 持久子代理列表（可续接概览——含配额头）
    listing = mgr.list_subagents("persistent")
    print(f"  list_subagents: {listing.replace(chr(10), ' | ')[:200]}")
    # 最近持久会话记录查询（若有）
    for sid in mgr._list_persistent_subagents()[:1]:
        info = mgr.session_info(sid[0])
        print(f"  session_info({sid[0]}): {info[:120]}")


# ============================================================
# 主流程
# ============================================================

if __name__ == "__main__":
    print("=== 1. 装配（子代理管理器自动实例化）===")
    cfg, result = assemble()

    sync_subagent_demo(result)
    background_subagent_demo(result)
    management_tools_demo(result)

    print("\n完成——子代理：完整智能体实例（独立上下文 + 配置链 + 独立记账；"
          "父 cost_report 按 subagent:<id> owner 聚合）/"
          "审批恒上浮用户/嵌套与模型选择由 [subagent] 开关控制——"
          "全部由 orch/subagent 统一实现。")
