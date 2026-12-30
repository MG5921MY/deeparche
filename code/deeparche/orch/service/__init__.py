"""
deeparche.orch.service —— 平台·headless 服务契约（S2 2026-09-12 自 api/ 上收）。

展示无关的消费契约（任何展示端/服务端可用）：事件类型 + 流式会话 +
渲染安全 + 媒体附件。实现单源在本包与 core/llm/orch。

分层：core → llm → orch（本包属于 orch）→ product（产品消费方）
"""

from deeparche.orch.log import SessionLog
from deeparche.orch.service.contract import escape_markup, truncate
from deeparche.orch.service.events import (
    TYPE_COMPACTION,
    TYPE_CONFIRM_REQUEST,
    TYPE_DONE,
    TYPE_ERROR,
    TYPE_REASONING,
    TYPE_REASONING_END,
    TYPE_STEP_READY,
    TYPE_TEXT,
    TYPE_TOOL_CALL,
    TYPE_TOOL_RESULT,
    TYPE_TOOL_RESULT_REWRITE,
    TYPE_WARN,
    DisplayEvent,
)
from deeparche.orch.service.live_feed import (
    LiveFeedError,
    LiveFeedEvent,
    LiveSessionFeed,
    LiveSubscription,
)
from deeparche.orch.service.media import build_media_parts, media_capabilities
from deeparche.orch.service.stream import StreamSession

__all__ = [
    # events
    "DisplayEvent",
    "TYPE_REASONING",
    "TYPE_REASONING_END",
    "TYPE_TEXT",
    "TYPE_TOOL_CALL",
    "TYPE_TOOL_RESULT",
    "TYPE_CONFIRM_REQUEST",
    "TYPE_COMPACTION",
    "TYPE_DONE",
    "TYPE_ERROR",
    "TYPE_WARN",
    "TYPE_TOOL_RESULT_REWRITE",
    "TYPE_STEP_READY",
    # stream
    "StreamSession",
    # live feed（generic；无产品依赖）
    "LiveSessionFeed",
    "LiveFeedEvent",
    "LiveFeedError",
    "LiveSubscription",
    # log（实现单源 orch/log.py）
    "SessionLog",
    # contract
    "escape_markup",
    "truncate",
    # media
    "build_media_parts",
    "media_capabilities",
]
