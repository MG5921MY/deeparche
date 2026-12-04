"""
CLI 任务模式（B3 2026-09-12——自 cli/main.py 拆出）。

职责：--task 输入/展示适配（直接使用 REPL/--exec 的同一 env/context/loop/
journal 与 run_turn 回合服务）、退出清理、会话退出保存。CLI task 不构建
task-local runtime；会话恢复统一由 `/sessions resume` 命令完成。
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any

from deeparche.product.cli.colors import DIM, RESET, YELLOW
from deeparche.product.cli.consume import (
    _cli_emit, _consume_stream, _sync_repl_refs,
)
from deeparche.product.cli.media import _build_media_parts, _media_capabilities
from deeparche.product.cli.renderer import DisplayRenderer
from deeparche.product.orch.config import resolve_work_dir
from deeparche.product.orch.revert import (
    finalize as revert_finalize,
    snapshot_recorder as revert_snapshot_recorder,
)


def _flush_turn_boundary(components: Any, context: Any, messages_log: list,
                         args: Any, subagent_mgr: Any,
                         background_runner: Any = None,
                         inject_messages: dict | None = None
                         ) -> list[tuple[str, str]]:
    """**回合边界刷新**（CLI 展示：逐行打印）——机制单源在
    `product/orch/turn_boundary.flush_turn_boundary`（2026-10-13）。

    为什么 CLI 需要它：平台在 `wait_policy="detach"` 下**不注入**后台结果
    （`core/loop.py` 只在 `wait_all` 分支注入）⇒ detach 面必须自己取回；
    此前只有交互 REPL 取回（`repl.py::_drain_background_events`），
    `--task`/`--exec` 全漏 ⇒ 后台结果永久丢失。

    D2（2026-10-16）：`inject_messages` 是 `[prompts].inject_messages` **生效表**
    （None = 未配置 ⇒ 内置默认），由**调用方**从装配产物取
    （`getattr(components, "inject_messages", None)`）后显式传入——本函数不自己
    读 toml（原始全局节 ≠ 并层结果 ⇒ 第二条读取路径）。
    """
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    runner = background_runner
    if runner is None:
        runner = getattr(getattr(components, "loop", None),
                         "background_runner", None)
    lines = list(flush_turn_boundary(
        background_runner=runner, context=context,
        messages_log=messages_log, components=components,
        work_dir=resolve_work_dir(getattr(args, "work_dir", None)),
        subagent_mgr=subagent_mgr, inject_messages=inject_messages))
    for _kind, line in lines:
        # 2026-10-17：接 kind（此前 `for line in …` **丢掉** ⇒ `--task` 与交互
        # 对同一事件两种样式）；分派经 `boundary_text` **单源**（含内部记录）。
        print(DisplayRenderer.boundary_text(_kind, line), end="")
    return lines


def _run_task(env: Any, task: str, *,
              display_mode: str = "normal", session_banner: bool = False) -> None:
    """单任务模式——**唯一 task 输入/展示适配**。

    运行引用全部来自 `env`（同一 session context/loop/journal）；本函数
    不构建 task-local context，不调用第二 turn executor，也不做 resume：
    会话恢复统一由 `/sessions resume` 命令（`_sync_cli_after_command` 已把新引用写回 env）。
    """
    from deeparche.orch.turn import run_turn

    loop = env.loop
    session_mgr = env.session_mgr
    session = env.session
    context = env.context
    components = env.components
    args = env.args
    messages_log = env.messages_log
    subagent_mgr = env.subagent_mgr
    cost_tracker = env.cost_tracker

    if session_banner:
        loaded = None
        try:
            # 展示横幅只需只读检查——不在 writable 入口之外触发 recovery 写盘。
            loaded = session_mgr.load_window(env.current_session_id)
        except Exception:                              # noqa: BLE001
            loaded = None
        if loaded:
            print(f"{DIM}  会话 {env.current_session_id}：已有 "
                  f"{len(messages_log)} 条消息（继续追加）{RESET}")
        else:
            print(f"{DIM}  新会话: {env.current_session_id}{RESET}")

    sys.stdout.write(f"{DIM}  > {task}{RESET}\n")
    sys.stdout.flush()
    run_turn(
        loop=loop, user_input=task, messages_log=messages_log,
        session=session, session_mgr=session_mgr,
        current_session_id=env.current_session_id,
        components=components, cost_tracker=cost_tracker,
        args=args, emit=_cli_emit,
        title_prompt=env.prompts_cfg.get("title_prompt"), context=context,
        subagent_mgr=subagent_mgr,
        media_parts=_build_media_parts(
            args, capabilities=getattr(loop, "capabilities", None) or {}),
        snapshot=revert_snapshot_recorder(components),
        revert_finalize=revert_finalize,
        consume=lambda l, u, m, sm, ct, ml: _consume_stream(
            l, u, m, sm, ct, ml, verbose=args.verbose,
            history=env.history, display_mode=display_mode,
            work_dir=resolve_work_dir(getattr(args, "work_dir", None))))
    _flush_turn_boundary(
        components, context, messages_log, args, subagent_mgr,
        env.background_runner,
        inject_messages=getattr(components, "inject_messages", None))
    from deeparche.product.cli.consume import print_cost_line
    _caps = getattr(getattr(components, "loop", None), "capabilities", None) or {}
    print_cost_line(
        cost_tracker,
        context_window=getattr(getattr(components, "compaction", None),
                               "max_tokens", None),
        multimodal=bool(_caps.get("modalities")))
    if context is not None:
        for _p in context.list_persistent():
            _lv = _p.get("level", "user")
            _txt = _p["text"].replace("\n", " ")[:60]
            print(f"{DIM}  [Ⓟ {_lv}] {_txt}{RESET}")

def sync_cli_runtime(env: Any) -> None:
    """把 `env` 的运行期引用收敛到唯一真源 `command_ctx`。

    REPL 与 `--exec` 命令都不持有自己的 loop/context/journal 副本：
    命令可能重建这些对象（/sessions resume /new /agent /revert /cd）。每次命令后必须
    调用本函数，否则后续命令审计会写到已关闭的旧 journal。CLI `--task`
    直接使用当前 env，不重建 context，也不走第二 rebind 收口。
    """
    ctx = getattr(env, "command_ctx", None)
    if ctx is None:
        return
    (env.loop, env.context, env.current_session_id, env.messages_log,
     env.cost_tracker, env.tools) = _sync_repl_refs(ctx)
    # 0.50.0 Phase 3：命令分发/补全消费当前 scoped registry（跟 /agent、
    # /sessions resume、/new 的 loop.tools 重建），不再固定装配期旧视图。
    env.master_tools = env.tools

    cref = getattr(env, "ctx_ref", None)
    if isinstance(cref, dict):
        cref["ctx"] = env.context
        cref["command_ctx"] = ctx
        cref["session_id"] = env.current_session_id

    lref = getattr(env, "loop_ref", None)
    if isinstance(lref, dict):
        lref["loop"] = env.loop
        lref["registry"] = getattr(env, "master_tools", None)

    comps = getattr(env, "components", None)
    if comps is not None:
        comps.context = env.context


# 架构例外（F12.1）：直接有状态单轮 primitive，仅用于显式直调/测试；
# **CLI `--task` 不调用本函数**——CLI 任务只走 `_run_task(env, ...)` 的共享
# env/context 输入/展示适配，resume 统一走 `/sessions resume` 命令。禁止新增 CLI
# 调用点；test_task_session_shared_log 的架构守卫固化该边界。
def _save_session_on_exit(session_mgr: Any, current_session_id: str,
                          messages_log: list[dict], session: Any,
                          cost_tracker: Any) -> None:
    """退出保存单点（每轮 run_turn 已写 events.jsonl + session.json，仅提示）。"""
    if messages_log:
        print(f"{DIM}  会话已保存: {current_session_id}{RESET}")


def _cleanup_task_env(env: Any) -> None:
    """纯 task 计划退出清理（MCP/进程）；子代理由调用方统一清理。"""
    components = env.components
    components.mcp_manager.stop_all()
    try:
        from deeparche.core.process import stop_all_processes
        stop_all_processes(env.work_dir)
    except BaseException:                                        # noqa: BLE001
        pass


def _cleanup_subagents(mgr) -> None:
    """退出统一清理（2026-08-04——设计风格：发现/记录/反馈，不掩盖错误）：
    拒绝未决审批 + 级联取消子代理 loop + 软取消后台任务 + 反馈打印。

    正常退出与 KeyboardInterrupt 强制退出均调用——子代理不空悬、不静默丢弃。
    """
    if mgr is None:
        return
    n1 = mgr.cancel_all_subagents()      # 级联 loop.cancel + 未决审批拒绝
    n2 = mgr.cancel_all_background()     # 后台任务软取消（结果标记丢弃）
    if n1 or n2:
        print(f"{DIM}  已终止 {n1} 个运行中子代理、{n2} 个后台任务"
              f"（结果未持久化——已丢弃；子代理会话恢复为 P2 待办）{RESET}")
