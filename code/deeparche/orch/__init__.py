"""
deeparche.orch —— 平台·通用编排公开 API（装配/会话/子代理/服务契约）。

平台层零约定（守卫：scripts/check_dependencies.py）：不读取用户配置目录、
不 import `deeparche.product`。产品入口（CLI/门面/API）见 `deeparche.product`。

用法：
    from deeparche.orch import build_agent
    components = build_agent(api_key="sk-...", model="mimo-v2.5-pro")
"""

from deeparche.orch.bootstrap import (
    AgentComponents,
    BuildConfig,
    build_agent,
    default_safety_checker,
)
from deeparche.orch.model_config import (
    model_context_limit,
    resolve_model_config,
)
from deeparche.orch.runtime import (
    SessionRuntime,
    default_consume,
    run_agent_once,
)
from deeparche.orch.providers import (
    ProviderSpec,
    load_providers,
    resolve_api_key,
    select_model,
)
from deeparche.orch.service import (
    DisplayEvent,
    SessionLog,
    StreamSession,
    build_media_parts,
    escape_markup,
    media_capabilities,
    truncate,
)
from deeparche.orch.event_journal import (
    EventJournalPort,
    EventLogCorrupt,
    EventNotFoundError,
)
from deeparche.orch.session_lock import (
    SessionBusy,
    SessionLeaseError,
    SessionLeaseLost,
    lease_is_held,
)
from deeparche.orch.session import (
    CloneStorageResult,
    EventTransform,
    EventWrite,
    FileSessionStore,
    ImportStats,
    Session,
    SessionCloneError,
    SessionDerivedWrite,
    SessionFork,
    SessionIdentity,
    SessionIndexUnsupported,
    SessionLayout,
    SessionMetaWrite,
    SessionScanResult,
    SessionScanSkip,
    SessionSnapshot,
    SessionSnapshotWrite,
    SessionStateWrite,
    SessionStorageInspection,
    SessionStore,
    UNSET,
    derive_session_fork,
    derive_session_identity,
    new_session_id,
    rebuild_cost_data,
    validate_session_id,
)
from deeparche.orch.sqlite_session import SqliteSessionStore

__all__ = [
    "AgentComponents", "BuildConfig", "build_agent", "default_safety_checker",
    "resolve_model_config", "model_context_limit",
    "SessionRuntime", "run_agent_once", "default_consume",
    "ProviderSpec", "load_providers", "resolve_api_key", "select_model",
    "Session", "FileSessionStore", "SqliteSessionStore", "SessionStore",
    "EventJournalPort", "new_session_id",
    # 平台存储公开能力（PLAN-000453 Phase 1）
    "SessionIdentity", "SessionFork", "derive_session_identity",
    "derive_session_fork", "validate_session_id",
    "SessionMetaWrite", "SessionStateWrite", "SessionDerivedWrite",
    "SessionSnapshot", "SessionSnapshotWrite", "EventWrite",
    "EventTransform", "ImportStats", "SessionLayout",
    "SessionStorageInspection", "UNSET", "rebuild_cost_data",
    "SessionIndexUnsupported", "SessionCloneError", "SessionScanResult",
    "SessionScanSkip", "CloneStorageResult",
    "SessionBusy", "SessionLeaseError", "SessionLeaseLost",
    "lease_is_held", "EventLogCorrupt", "EventNotFoundError",
    # 平台 headless 服务契约（orch/service）
    "DisplayEvent", "StreamSession", "SessionLog",
    "escape_markup", "truncate", "build_media_parts", "media_capabilities",
]
