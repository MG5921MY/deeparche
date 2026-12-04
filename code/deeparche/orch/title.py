"""
会话标题生成（orch 层——2026-08-19 阶段1 合并：主/子代理共用）。

背景：api/turn.py `_generate_title` 与 orch/subagent.py `_session_name`
逐字复制（同一提示词/清洗/失败静默）——合并到 orch 单源——api 依赖 orch
（现有方向——turn.py 已 import orch record_turn_snapshot）——子代理获得
title_prompt 配置通道（[prompts] title_prompt——与主代理一致）。
"""

from __future__ import annotations

from typing import Any


def generate_session_title(loop: Any, messages: list[dict],
                           title_prompt: str | None = None) -> str:
    """LLM 生成会话标题（首轮后；≤40 字；失败静默——命名是锦上添花）。

    主/子代理同一实现（2026-08-19 阶段1 合并——消除逐字复制）：
    - 用调用方自己的 LLM（谁的会话谁生成标题——实例语义）
    - title_prompt（[prompts] 配置）覆盖内置提示词；None = 内置默认
    - 失败静默（命名不中断会话——与主代理行为一致）

    Args:
        loop: 会话所属 AgentLoop（用其 llm 生成——实例自己的模型）
        messages: 消息日志（取最后一条作标题依据）
        title_prompt: [prompts] title_prompt 配置（None = 内置默认）

    Returns:
        标题（失败/超长 = 空串——调用方保持既有名）
    """
    prompt = title_prompt or (
        "为以下对话生成一个简短的会话标题（不超过 20 字，直接输出标题）：\n")
    try:
        _last = messages[-1].get("content", "") if messages else ""
        _msgs = [{"role": "user", "content": prompt + str(_last)[:200]}]
        _ctx = getattr(loop, "context", None)
        _req = None
        if _ctx is not None:
            _adapter = getattr(loop.llm, "adapter", None)
            _req = _ctx.append_request_intent(
                _msgs, None, model=str(getattr(_adapter, "model", "") or ""),
                generation={"spec": "title"})
        content, _tc, _usage, _rs, _fr = loop.llm.complete(
            _msgs, capabilities=loop.capabilities)
        if _ctx is not None and _req is not None:
            _ctx.append_model_result(
                request_id=str(_req.get("call_id") or ""), name="title",
                model=str(getattr(getattr(loop.llm, "adapter", None),
                                  "model", "") or ""), usage=_usage)
        title = (content or "").strip().strip('"\'“”').replace("\n", " ")
        if not title or len(title) > 40:
            return ""
        return title[:40]
    except Exception:
        return ""  # 生成失败静默（命名是锦上添花——不中断会话）
