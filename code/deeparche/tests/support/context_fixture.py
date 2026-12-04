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
    """P2 测试夹具：把消息写成 `<sid>/events.jsonl` + `<sid>/session.json`。

    主路径续接只读事件日志；旧 manifest 夹具（`store.save`）属于 P4 待删
    路径，测试需显式区分。
    """
    from deeparche.orch.event_journal import EventJournal
    ctx = context_from_messages(system, messages)
    journal = EventJournal(store.sessions_dir, session_id)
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
