"""
CLI 信任展示与历史渲染（B3 2026-09-12——自 cli/main.py 拆出）。

职责：**启动信任门禁展示**（未注册工作区的确认/拒绝）与**历史对话渲染**
（只读展示——不修改 context）。
启动信息面板自 2026-10-20（item 2）起收口到 `product/cli/startup.py`
（数据 → 纯渲染 → 唯一打印点）；本模块不再拼启动横幅。
"""

from __future__ import annotations

from itertools import chain
from typing import Any, Iterable, Iterator

from deeparche.product.cli.colors import BOLD, CYAN, DIM, GREEN, RESET, YELLOW
from deeparche.product.cli.renderer import DisplayRenderer

_SENTINEL = object()


def _message_chunks(source: Any) -> Iterator[Iterable[dict]]:
    """把 messages 列表或 DisplayPage（流）拆成逐条消息块（不复制全量）。"""
    if hasattr(source, "records"):
        from deeparche.product.orch.transcript_view import messages_from_page
        yield messages_from_page(source)
        return
    if isinstance(source, (list, tuple)):
        yield source
        return
    if not hasattr(source, "__iter__"):
        yield source
        return
    iterator = iter(source)
    first = next(iterator, _SENTINEL)
    if first is _SENTINEL:
        return
    if hasattr(first, "records"):
        from deeparche.product.orch.transcript_view import messages_from_page
        yield messages_from_page(first)
        for page in iterator:
            yield messages_from_page(page)
        return
    yield chain((first,), iterator)


def print_trust_display(decision, *, detail: bool = False) -> None:
    """渲染启动信任门禁展示（**带色**；两档密度——2026-10-11 用户裁定）。

    - `detail=False`（默认）：**精简档**——每层一行（层名 + 各类型状态标记）。
      启动横幅不该把 6 行绝对路径铺满屏；
    - `detail=True`：**明细档**（层头 + 目录 + 文件名单行）——`[display].verbose / /verbose` 时用；
      交互确认提示天然走明细档（那是需要知情的时刻，见 `workspaces.require_trusted`）。

    样式在**展示层**注入：`workspaces.render_trust_display` 只认语义键与前后缀
    （编排层不得 import 展示层——分层守卫在案）。
    """
    from deeparche.product.orch.workspaces import render_trust_display
    style = {
        "title": (DIM, RESET),      # 解释文字：压暗
        "tier": (BOLD, RESET),      # 结构骨架：用明度分层（色相留给语义）
        "path": (DIM, RESET),       # 长路径：压暗
        "ok": (GREEN, RESET),       # 存在
        "absent": (DIM, RESET),     # 缺省（不是错误——不用红）
        "ws": (CYAN, RESET),        # 当前工作区（"你在这里"）
        "warn": (YELLOW, RESET),    # 显式授权提示（沿用既有语义色）
    }
    for line in render_trust_display(decision, detail=detail, style=style):
        print(line)


def _local_ts(iso: str | None) -> str:
    """ISO8601（UTC 显式 Z）→ 本地「YYYY-MM-DD HH:MM:SS」（S1 2026-09-26）。

    存量无 ts / 非法 → 「—」（不重写历史——定稿 §1）。
    """
    if not iso:
        return "—"
    try:
        from datetime import datetime
        s = str(iso).replace("Z", "+00:00")
        return datetime.fromisoformat(s).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001 —— 非法 ts 显示占位（不炸渲染）
        return "—"


def render_user_message(msg: dict, renderer: DisplayRenderer) -> None:
    """渲染**一条 user 消息**（历史渲染与即时通知**共用单源**——2026-10-13）。

    为什么提取（用户 2026-10-13 裁定）：能力变更 / 后台结果通知的落盘形态**就是**
    `role="user"`（模型可见 + resume 不丢）。此前 CLI 对它们**额外**做了一次裸行
    打印（`print(f"{DIM}  {line}")`）⇒ 同一内容两种样式（用户报障："挤在 `>` 提示符
    处、半像半不像"）。两处共用本函数后 ⇒ **渲染单源**：通知在即时与历史里都按
    **用户消息**呈现，没有第二套样式、也不需要前缀识别（避免"独特渲染"带来的
    resume/多前端维护成本）。
    """
    content = msg.get("content", "")
    if not content:
        return
    renderer.user_input(content)
    # D 定稿（2026-10-02 用户方案）：时间戳独立浅灰行（不挤占正文前缀）
    print(f"{DIM}  [{_local_ts(msg.get('ts'))}]{RESET}")
    renderer.separator()


def _render_history(
    messages_log: Any,
    renderer: DisplayRenderer,
    cost_rows: dict[str, str] | None = None,
) -> None:
    """渲染历史对话（只读显示，不修改 context）。

    职责边界：Context 只由 EventLog 投影；本函数只读展示流（R5）；
    本函数只负责显示（历史版本曾同时填充 context，导致 resume/revert 后 turns 重复）。

    参数：
        messages_log: 消息列表，或 `DisplayPage` / 页迭代器（按页流式渲染；
            每页渲染后即可丢弃，不构造全量 messages）
        renderer: 显示渲染器
        cost_rows: 逐轮成本行（2026-08-17——命令层 _cost_rows 预计算，
            与 REPL 同一 format_summary 逐轮累计；与消息中带 tokens 的
            assistant 消息一一对应——渲染每轮内容后紧跟该轮 cost 行，
            而非集中堆在末尾）
    """
    # 2026-08-17（渲染收敛）：工具参数解析单源（与 EventLog 序列化共用——
    # 此前两处独立实现 json.loads 容错——行为漂移风险）
    from deeparche.product.orch.checkpoint import parse_tool_arguments
    for chunk in _message_chunks(messages_log):
        for msg in chunk:
            _render_history_message(msg, renderer, cost_rows,
                                    parse_tool_arguments)


def _render_history_message(
    msg: dict,
    renderer: DisplayRenderer,
    cost_rows: dict[str, str] | None,
    parse_tool_arguments: Any,
) -> None:
    """渲染单条历史消息（`_render_history` 的单消息体；页/列表共用）。"""
    role = msg.get("role", "")

    if role == "user":
        # CMP-2A：**typed compaction 字段优先**（`compaction_mark` 是
        # 解析单源）⇒ 渲染卡片；其余带 `kind` 的（系统通知）走通知样式；
        # 无 `kind` 才是真人发言。摘要正文来自字段，不依赖 XML/文本标签。
        from deeparche.core.compaction import COMPACTION_FIELD, compaction_mark
        from deeparche.product.cli.renderer import render_compaction_card
        _mark = compaction_mark(msg.get(COMPACTION_FIELD))
        if _mark is not None:
            render_compaction_card(_mark)
            return
        _kind = str(msg.get("kind") or "")
        if _kind:
            from deeparche.product.orch.system_notice import unwrap
            renderer.notice(unwrap(str(msg.get("content") or "")), _kind)
            return
        render_user_message(msg, renderer)

    elif role == "assistant":
        content = msg.get("content", "")
        tool_calls = msg.get("tool_calls", [])
        thinking = msg.get("reasoning_content", "") or msg.get("thinking", "")

        # 显示思考
        if thinking:
            renderer.reasoning_full(thinking)

        # 显示工具调用
        if tool_calls:
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                args_dict = parse_tool_arguments(fn.get("arguments", "{}"))
                renderer.tool_call(name, args_dict)

        # 显示文本回复（中断轮标记——2026-08-17 取消数据保存）
        # D 定稿（2026-10-02）：时间戳独立浅灰行（正文零前缀——长会话扫描友好）
        if content:
            _dur = msg.get("duration_ms")
            _suffix = (f" · {int(_dur) / 1000:.1f}s"
                       if isinstance(_dur, (int, float)) and _dur else "")
            renderer.text_full(content)
            print(f"{DIM}  [{_local_ts(msg.get('ts'))}{_suffix}]{RESET}")
        if msg.get("stopped"):
            renderer.text_full(f"{DIM}（此轮被用户中断）{RESET}")

        if content or msg.get("stopped"):
            renderer.separator()

            # 该轮 cost 行紧跟本轮内容（2026-08-17——与 REPL 每轮同款）
            _eid = str(msg.get("event_id") or "")
            if cost_rows is not None and _eid in cost_rows:
                for _ln in str(cost_rows[_eid]).splitlines():
                    print(f"{DIM}  {_ln}{RESET}")

    elif role == "tool":
        name = msg.get("name", "")
        content = msg.get("content", "")
        # 2026-08-17（渲染收敛）：补传状态与错误码——与流式渲染观感一致
        renderer.tool_result(
            name, content,
            status="error" if msg.get("error_code") else "ok",
            error_code=msg.get("error_code", ""))

    elif role == "command":
        # 命令记录（审计——`kind` = input / output；2026-10-17）
        _ck = str(msg.get("kind") or "")
        _ct = str(msg.get("content") or "")
        if _ck == "input":
            renderer.command_line(_ct)
        else:
            renderer.command_output(_ct)

    elif role == "internal":
        # 内部记录（**用户可见、模型不可见**——标题命名 / 审批结果；
        # 2026-10-17 用户裁定）。与对话时的边界行**同一分派**
        # （`boundary_text`）⇒ 对话时 == 重放时。
        renderer.internal(str(msg.get("content") or ""),
                          str(msg.get("kind") or ""))
