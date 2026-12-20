"""公共 Context 夹具：只用 ContextManager 公共 API 构造（Phase 1）。

测试不得再反向调用生产私有 helper；需要从消息列表构造 Context 时，
用本模块（public add_user/add_assistant/add_tool_result）。
"""

from __future__ import annotations

from deeparche.core.context import ContextManager, PROMPT_SECTION_KEYS
from deeparche.core.types import Part, Turn, parse_tool_arguments


def prompt_spec_dict(system: str) -> dict:
    """测试夹具：identity-only SystemPromptSpec（0.45.8 需要 spec 才能恢复）。

    仅用于测试会话（system 字节等价）；不模拟产品多 section 装配。
    """
    sections = {k: "" for k in PROMPT_SECTION_KEYS}
    sections["identity"] = system
    return {"sections": sections,
            "order": list(PROMPT_SECTION_KEYS),
            "identity": system}


def write_event_session(store, session_id: str, system: str,
                        messages: list[dict], *, name: str = "",
                        checkpoint: dict | None = None,
                        cost_data: dict | None = None) -> str:
    """P2 测试夹具：按**统一存储端口**写事件 + UI 索引。

    Phase 2（PLAN-000446）：不得绕过 `SessionStore.open_journal()` 直接
    构造 concrete EventJournal——File/SQLite 后端经同一端口落盘。
    """
    ctx = context_from_messages(system, messages)
    journal = store.open_journal(session_id)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch(system, [])
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        session_id, name=name, system_prompt=system,
        system_spec=prompt_spec_dict(system),
        cost_data=cost_data or {}, checkpoint=checkpoint or {},
        message_count=len(messages), count_is_estimate=False)
    return session_id


def write_large_payload_session(
        store, session_id: str, system: str = "SYS",
        *, checkpoint: dict | None = None) -> dict:
    """写入含大展示字段的会话（完整展示/媒体引用夹具）。

    覆盖：turn 长 text/reasoning/tool_result、tool_arguments 多键与嵌套
    list、media_base64、compaction summary、控制文本 payload.text；
    另含普通小内容（用户文本、工具参数短键）用于验证完整字段不误改。
    返回关键 event_id 与原始字符串（供 snapshot/history/show/detail 断言）。
    """
    big = 64 * 1024
    big_text = "T" * (big + 3000)
    big_reason = "Q" * (big + 100)
    big_result = "R" * (big + 1000)
    big_arg = "A" * (big + 2000)
    big_media = "M" * (big + 500)
    big_summary = "S" * (big + 700)
    big_cmd = "C" * (big + 900)
    big_notice = "N" * (big + 800)
    ctx = ContextManager(system)
    journal = store.open_journal(session_id)
    try:
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch(system, [])
        small_user = ctx.add_user("small-user-text").event_id
        tool_call = ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="reasoning", text=big_reason),
            Part(
                type="tool_call", tool_call_id="tc-big",
                tool_name="fake_write",
                tool_arguments={
                    "path": "src/small.py",
                    "content": big_arg,
                    "command": "echo small",
                    "diff": big_arg,
                    "nested": {"files": [{
                        "patch": big_arg,
                        "before": "small-before",
                        "after": "small-after",
                    }]},
                }),
            Part(type="text", text=big_text),
        ])).event_id
        ctx.add_tool_result("tc-big", "fake_write", big_result)
        tool_result = ctx.events[-1].event_id
        media = ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="media", media_base64=big_media,
                 mime_type="image/png"),
        ])).event_id
        command = ctx.append_control("sys_command", {
            "direction": "output", "command": "/diff",
            "text": big_cmd, "call_id": "cmd-big",
        }, critical=True).event_id
        notice = ctx.append_control("sys_notice", {
            "text": big_notice, "kind": "system",
        }, critical=True).event_id
        ctx.apply_compaction({
            "summary": big_summary, "source": "model", "index": 1,
            "tail_start_id": small_user, "pinned_ids": [], "prefix_ids": [],
        })
        compaction = ctx.events[-1].event_id
        ctx.flush_event_journal()
    finally:
        journal.close()
    store.save_index(
        session_id, system_prompt=system,
        system_spec=prompt_spec_dict(system),
        checkpoint=checkpoint or {"agent": "code"},
        message_count=4, count_is_estimate=False)
    return {
        "session_id": session_id,
        "event_ids": {
            "small_user": small_user,
            "tool_call": tool_call,
            "tool_result": tool_result,
            "media": media,
            "command": command,
            "notice": notice,
            "compaction": compaction,
        },
        "raw": {
            "big_text": big_text,
            "big_reason": big_reason,
            "big_result": big_result,
            "big_arg": big_arg,
            "big_media": big_media,
            "big_summary": big_summary,
            "big_cmd": big_cmd,
            "big_notice": big_notice,
        },
    }


def context_from_messages(system: str, messages: list[dict]) -> ContextManager:
    """消息列表 → ContextManager（公共 API；跳过空 assistant/非协议 role）。"""
    ctx = ContextManager(system)
    for message in messages:
        role = message.get("role")
        if role == "user":
            ctx.add_user(message.get("content") or "")
        elif role == "assistant":
            parts: list[Part] = []
            reasoning = message.get("reasoning_content")
            if reasoning:
                parts.append(Part(type="reasoning", text=reasoning))
            content = message.get("content")
            if content:
                parts.append(Part(type="text", text=content))
            for call in message.get("tool_calls") or []:
                fn = call.get("function", {})
                parts.append(Part(
                    type="tool_call",
                    tool_call_id=call.get("id", ""),
                    tool_name=fn.get("name", ""),
                    tool_arguments=parse_tool_arguments(fn.get("arguments", "{}")),
                ))
            has_text = any(p.type == "text" and p.text for p in parts)
            has_call = any(p.type == "tool_call" for p in parts)
            if not has_text and not has_call:
                continue
            ctx.add_assistant(Turn(role="assistant", parts=parts))
        elif role == "tool":
            ctx.add_tool_result(message.get("tool_call_id", ""),
                                message.get("name", ""),
                                message.get("content") or "")
    return ctx
