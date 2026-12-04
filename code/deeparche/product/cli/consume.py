"""
CLI 反馈与流式消费（B3 2026-09-12——自 cli/main.py 拆出）。

职责：语义级反馈 emit（颜色映射）、命令后成本打印、环境块剥离、
StreamSession 消费回调（spinner/渲染/审批交互——回合内展示负责方）。
"""

from __future__ import annotations

import os
import re
import sys
import time
from typing import Any

from deeparche.product.cli.history import OutputHistory
from deeparche.product.orch.channel import LoopPort
from deeparche.core.types import CANCELLED_MARKER
from deeparche.llm.pricing import CostTracker, UNSET
from deeparche.product.cli.colors import DIM, GREEN, RED, RESET, YELLOW
from deeparche.product.cli.renderer import DisplayRenderer, StatusIndicator

from deeparche.product.cli.approval_ui import _approval_dialog

# CLI 渲染反馈（api 命令 emit 语义级反馈 → CLI ANSI 着色）
_LEVEL_COLORS = {"ok": GREEN, "warn": YELLOW, "err": RED, "dim": DIM, "info": ""}


def _cli_emit(text: str, level: str = "info") -> None:
    """语义级反馈打印（CLI ANSI 着色——api 命令 emit 回调）。"""
    color = _LEVEL_COLORS.get(level, "")
    sys.stdout.write(f"{color}{text}{RESET if color else ''}\n")
    sys.stdout.flush()

def print_cost_line(tracker, *, context_window=None, multimodal=False,
                    last_call=UNSET, prefix="  ") -> None:
    """打印成本摘要（成本展示单源——2026-09-14；2026-10-20 三行版）。

    为什么单源：此前 REPL 每轮与命令后两处各自拼 format_summary +
    try/except——格式与失败策略双实现，改动需同步两处（易漂移）。
    本函数收敛为唯一打印路径：成功 dim 多行；失败黄色 ⚠（失败可见
    ——绝不静默，否则用户以为 cost 未实现）。

    last_call 语义透传 CostTracker.format_summary：
    - UNSET（默认）= REPL/--task 每轮模式——本轮段自动取 turn_usage；
    - None = 命令后明确无落盘数据——不显示本轮段（不回退残留）。

    Args:
        tracker: 成本跟踪器（CostTracker）
        context_window: 上下文窗口（None 不显示上下文行）
        multimodal: 多模态模型（上下文行附图/音/视实计）
        last_call: 本轮 usage（哨兵语义见上）
        prefix: 行首缩进（默认两空格——与 REPL 各展示行对齐）
    """
    try:
        text = tracker.format_summary(
            context_window=context_window, multimodal=multimodal,
            last_call=last_call)
        for line in str(text).splitlines() or [""]:
            print(f"{DIM}{prefix}{line}{RESET}")
    except Exception as exc:
        print(f"{YELLOW}  ⚠ 成本摘要显示失败: {exc}{RESET}")

def _print_post_command_cost(spec, command_ctx, cost_display) -> None:
    """对话结束命令后打印成本状态（2026-08-17）。

    /new /fork 不重放渲染——打印单行当前会话状态（new：累计 0 / cache
    N/A / ¥0；fork：继承会话累计）。/sessions resume /revert /revert undo 的逐轮
    cost 已随 _replay_history 渲染内嵌——不在此路径。
    2026-08-17（用户批评"静默丢弃报错"）：打印失败**必须可见**——绝不
    静默 pass（否则用户以为 cost 未实现）。
    2026-09-14（成本展示单源）：打印收敛到 print_cost_line；last_call
    显式传 None（命令后无本轮段）。本处 try 兜住 window/multimodal
    取值本身异常（helper 内部另有失败可见兜底）。
    """
    if not (getattr(spec.handler, '_needs_post_cost', False) and cost_display):
        return
    try:
        _win = getattr(getattr(command_ctx.components, "compaction", None),
                       "max_tokens", None)
        _multimodal = bool(
            (command_ctx.loop.capabilities or {}).get("modalities"))
        print_cost_line(command_ctx.cost_tracker, context_window=_win,
                        multimodal=_multimodal, last_call=None)
    except Exception as exc:
        print(f"{YELLOW}  ⚠ 成本摘要显示失败: {exc}{RESET}")

def _strip_env_details(text: str) -> str:
    """去除用户输入中的 <environment_details> 标签（IDE 注入）。"""
    text = re.sub(r'<environment_details>.*?</environment_details>', '', text, flags=re.DOTALL)
    return text.strip()


def _recycle_notice(extra: dict, display_mode: str) -> str | None:
    """崩溃回收提示策略（2026-09-15 用户定稿——策略 A）。

    - **就地输出**：调用方在事件到场时打印（紧跟回收/重试时点，不累计到
      回合末——"仅首次"只约束重复次数，不改变输出位置）；
    - compact → 静默；verbose → 详细（第 N/M 次 + 剥离体积）；
    - 默认 → 仅首次一行极简；
    - 非回收类 extra → None（调用方走通用 warn 渲染）。

    Returns:
        待打印文本（None = 不打印）
    """
    if not extra.get("recycle"):
        return None
    attempt = int(extra.get("attempt") or 0)
    if display_mode == "compact":
        return None
    if display_mode == "verbose":
        kb = max(1, int(extra.get("bytes") or 0) // 1024)
        return (f"  ⟲ 已回收未送达内容并重试（第 {attempt}/"
                f"{extra.get('max')} 次，剥离约 {kb}KB）")
    return "  ⟲ 已回收未送达内容并重试" if attempt <= 1 else None


def _consume_stream(
    loop: LoopPort,
    user_input: str,
    media_parts: list | None,
    subagent_mgr: Any,
    cost_tracker: CostTracker,
    messages_log: list | None,
    *,
    verbose: bool,
    history: OutputHistory,
    display_mode: str = "normal",
    confirm_router: Any = None,
    work_dir: str = "",
) -> tuple[str, list[dict], str, dict]:
    """流式消费回调（run_turn consume——2026-08-26 收敛）。

    2026-10-21（回合头合并）：第 4 项返回 display_meta
    （protocol/elapsed/completed_at）——run_turn 透传，repl 打印合并行；
    消费实现不直接打印最终状态行。

    2026-08-05（api 层迁移）：事件消费/过滤/计时/收集统一在
    api.stream.StreamSession（CLI/TUI 共用）——本函数只保留展示职责：
    spinner 控制、渲染回调（DisplayRenderer）、审批交互（弹窗 + 决策回传）。
    2026-08-26（run_turn 收敛）：签名对齐 ConsumeFn
    （loop, user_input, media_parts, subagent_mgr, cost_tracker,
    messages_log）-> (final_content, tool_messages, reasoning_text)——
    verbose/history 为展示层状态（闭包捕获）——回合前/后由 run_turn 持有。
    """
    from deeparche.orch.service import TYPE_COMPACTION, TYPE_CONFIRM_REQUEST, TYPE_DONE, TYPE_ERROR, TYPE_REASONING, TYPE_REASONING_END, TYPE_TEXT, TYPE_TOOL_CALL, TYPE_TOOL_RESULT, TYPE_WARN, StreamSession

    renderer = DisplayRenderer(verbose=verbose, history=history,
                               display_mode=display_mode)
    spinner = StatusIndicator()
    # api 层：过滤（EnvDetailsFilter）/工具计时/消息收集/结束提醒（子代理成本
    # 独立记账——不跨层汇总——2026-08-19）
    ss = StreamSession(loop, user_input, media_parts=media_parts,
                       subagent_mgr=subagent_mgr,
                       messages_log=messages_log)
    start = time.time()
    first_event = True
    # 成本记账（2026-08-17 ctx 取样/2026-08-23 tok/s 计时）已由内核
    # usage_sink 自动完成（A′2 2026-09-12）——展示层不再手工 add

    # 2026-08-17（状态指示器——等待阶段可视化）：B1 首 token 前
    # （TTFT）显示"等待模型响应…"；reasoning/text 增量到达即 stop
    # （增量即反馈——内容滚动=生成中）；工具执行中（B5）与工具后
    # 再次生成（B6）重新启动——静默期全覆盖（慢供应商不再"卡住感"）
    spinner.start("等待模型响应…")

    iterator = iter(ss)
    completed = False
    try:
        for ev in iterator:
            if first_event:
                spinner.stop()
                first_event = False

            if ev.type == TYPE_REASONING:
                spinner.stop()  # 有输出增量——生成中（B2）
                renderer.reasoning_delta(ev.delta)

            elif ev.type == TYPE_REASONING_END:
                # 思考→正文/工具转换（对齐 CLI flush_reasoning 语义；
                # 2026-09-14 P7：走公开接口，不再跨模块访问私有成员）
                if renderer.reasoning_active:
                    renderer.flush_reasoning()

            elif ev.type == TYPE_TEXT:
                spinner.stop()  # 有输出增量——生成中（B3）
                renderer.text_delta(ev.delta, first_chunk=ev.first_chunk)

            elif ev.type == TYPE_TOOL_CALL:
                # v4（2026-08-18 标题通道）：渲染前无需 stop（标题与主
                # 输出流完全独立——无 \r 竞争）；渲染后 start 新阶段标题
                renderer.tool_call(ev.tool_name, ev.tool_arguments)
                # B5：工具执行中（tool_call → tool_result 间隙——慢工具
                # 如 shell 长命令/子代理等待有反馈——终端标题通道）
                spinner.start(f"执行工具 {ev.tool_name}…")

            elif ev.type == TYPE_TOOL_RESULT:
                renderer.tool_result(ev.tool_name, ev.tool_result,
                                     ev.tool_status, elapsed=ev.elapsed,
                                     error_code=ev.error_code)
                # B6：工具后再次生成（下轮 LLM TTFT——模型继续思考/回复）
                spinner.start("等待模型响应…")

            elif ev.type == TYPE_CONFIRM_REQUEST:
                # 安全审批弹窗（展示交互——2026-08-26 最终精简——决策经
                # loop.resolve_confirm 三值回传——loop 事件协议）
                spinner.stop()  # F2：弹窗期间不旋转（等待用户决定）
                if renderer.reasoning_active:  # 2026-09-14 P7：公开接口
                    renderer.flush_reasoning()
                # D03（2026-10-09）：**面板不再在此打印**——此前这里自建并
                # `print(panel)`，而下游 `resolve_confirm_interactive` 又构建/打印同一
                # 面板 ⇒ 每次审批**打印两遍**（且违反该函数 docstring "禁止第二份展示/
                # 审计逻辑"）。面板的唯一构造与打印在展示单源（`approval_ui.py`）。
                if confirm_router is not None:
                    # 批5（2026-09-22）：审批经**输入队列**（control 即时派发
                    # ——handler 执行既有单源 approve 交互；工具/模型无从入队）
                    confirm_router(ev, loop)
                else:
                    # 无队列场景（--task 一次性路径/测试/库调用）——同一单源
                    from deeparche.product.cli.approval_ui import (
                        resolve_confirm_interactive,
                    )
                    # `work_dir`（T3-P2 追补）：**审批落点必须与会话同源**——
                    # 此前不传 ⇒ 展示单源回退 `resolve_work_dir()`（= cwd），
                    # 而 `/pending` 读 `ctx.work_dir` ⇒ `--work-dir` 与 cwd 不一致时
                    # "同一个会话里发起、却看不到自己的待批"（实测复现的根因）。
                    resolve_confirm_interactive(ev, loop, source="主代理",
                                                work_dir=(work_dir or None))

            elif ev.type == TYPE_COMPACTION:
                # C1 压缩事件（2026-08-17——loop 成对 start/end）：
                # 压缩中显示"压缩上下文…"（LLM 摘要耗时静默期）
                if ev.delta == "start":
                    spinner.start("压缩上下文…")
                else:
                    spinner.stop()
                    # CMP-2A：end 携带 typed 压缩信息（summary/source/index/
                    # 锚点）——自动压缩与手动 /compact 共用同一落盘入口。
                    _info = dict(ev.extra or {})
                    _summary = _info.get("summary")
                    if _summary and messages_log is not None:
                        # 落盘单源（2026-09-14——手动 /compact 同源调用）
                        from deeparche.product.orch.checkpoint import (
                            append_compaction_summary,
                        )
                        append_compaction_summary(messages_log, _info)
                        # W3-3 2026-10-06：压缩（系统侧决定）→ WAL `meta` 单元
                    if _summary:
                        # 2026-10-17（存储 role 体系）：压缩**发生**的用户可见提示
                        # 走**内部记录**（用户可见、**模型不可见**）。来源取自
                        # typed 字段真值（不硬编码、不区分 mechanical）。
                        from deeparche.product.orch.internal_events import queue

                        _n = (f" #{int(_info.get('index') or 0)}"
                              if _info.get("index") else "")
                        _src = ("模型摘要"
                                if _info.get("source") == "model"
                                else "来源未知")
                        queue("compaction", f"上下文已压缩{_n}（{_src}）",
                              chars=len(str(_summary)))

            elif ev.type == TYPE_ERROR:
                spinner.stop()
                renderer.error(ev.delta or "unknown error")

            elif ev.type == TYPE_WARN:
                # B2 2026-09-12（事件分级）：非致命警告（如 max_turns 提前量）——
                # 不停止生成（spinner 继续）；黄色提示
                # 2026-09-15（崩溃回收提示策略 A——用户定稿）：**就地输出**
                # （紧跟回收/重试时点，不累计到回合末——见 _recycle_notice）
                _notice = _recycle_notice(ev.extra or {}, display_mode)
                if _notice is not None:
                    print(f"{DIM}{_notice}{RESET}")
                elif not (ev.extra or {}).get("recycle"):
                    renderer.warn(ev.delta or "")

            elif ev.type == TYPE_DONE:
                spinner.stop()  # 回合结束
                if renderer.reasoning_active:  # 2026-09-14 P7：公开接口
                    renderer.flush_reasoning()
                # 成本记账已由内核 usage_sink 自动完成（A′2 2026-09-12）——
                # 展示层不再手工 add（此前 ctx 取样/tok-s 参数随 sink 迁移）
                # 截断/过滤提示（P4）：输出被 max_tokens 截断或内容被过滤时告知用户
                finish_reason = ev.extra.get("finish_reason")
                if finish_reason in ("length", "max_tokens"):
                    print(f"{YELLOW}  ⚠ 输出已达上限被截断（可调大 max-output-tokens 或 /config 修改）{RESET}")
                elif finish_reason == "content_filter":
                    print(f"{YELLOW}  ⚠ 输出被内容过滤截断{RESET}")
        completed = True
    except KeyboardInterrupt:
        spinner.stop()
        renderer.error(CANCELLED_MARKER)
        return ss.final_content or CANCELLED_MARKER, ss.log.to_list(), "", {}
    except Exception as exc:
        spinner.stop()
        renderer.error(str(exc))
        return ss.final_content or f"[错误: {exc}]", ss.log.to_list(), "", {}
    finally:
        # S5（OUT-000244）：非正常退出（取消/异常/弃流）必须显式 close，
        # 触发核心 turn finalizer 补写缺失 tool 结果；close 不再 yield。
        if not completed and hasattr(iterator, "close"):
            try:
                iterator.close()
            except Exception:  # noqa: BLE001 —— 不改变返回内容/取消标记
                pass

    if first_event:
        spinner.stop()

    # 记录 agent 回复（历史回显——跨轮累积语义保持）
    if ss.final_content:
        history.add("agent_reply", ss.final_content)

    elapsed = time.time() - start
    print()
    renderer.separator()

    # 落盘终稿 = 末轮正文（2026-09-14——工具轮叙述已在 tool_call 条目，
    # 终稿只含最后一条 LLM 消息文本；此前返回跨轮累积值 → 重建形状 ≠ 实发）
    # 2026-10-21（回合头合并）：display_meta 由 repl 打印
    # `✓ timestamp · elapsed | protocol`；此处不再打印最终状态行。
    return (
        ss.last_round_content or ss.final_content,
        ss.log.to_list(),
        ss.reasoning_text,
        {"protocol": "stream", "elapsed": elapsed,
         "completed_at": time.time()},
    )

def _sync_repl_refs(command_ctx):
    """REPL 每轮从命令上下文同步运行时引用（2026-08-16 重启调查根因修复）。

    背景：/sessions resume //revert /agent 等命令在 command_ctx 内**重建** loop/
    context/会话 id/messages_log/成本追踪器（新对象引用）。此前 REPL
    主循环使用装配时的局部变量——resume 重建被架空：模型上下文无历史
    （实测 resume 后输入 token 数与全新会话完全一致 32958=32958），
    继续对话的消息保存到旧会话 id，成本恢复值不落盘（第二次 /sessions resume
    只恢复 ¥0.0007——旧 tracker 从未更新）。REPL 每轮运行前必须经
    本函数取最新引用。

    Returns:
        (loop, context, current_session_id, messages_log, cost_tracker, tools)

    `tools` 也必须同步（装配链审计 E3）：热重载 / MCP 懒激活重建的是
    `loop.tools`（预设过滤视图），而 `command_ctx.tools` 是**另一份引用**——
    不同步则 `/sessions resume` `/new` 以陈旧视图重建（热重载新增的工具被丢掉）。
    """
    return (command_ctx.loop, command_ctx.context,
            command_ctx.current_session_id, command_ctx.messages_log,
            command_ctx.cost_tracker, command_ctx.tools)
