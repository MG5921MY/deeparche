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
from deeparche.orch.session import (
    FileSessionStore,
    Session,
    SessionStore,
    new_session_id,
)

__all__ = [
    "AgentComponents", "BuildConfig", "build_agent", "default_safety_checker",
    "resolve_model_config", "model_context_limit",
    "SessionRuntime", "run_agent_once", "default_consume",
    "ProviderSpec", "load_providers", "resolve_api_key", "select_model",
    "Session", "FileSessionStore", "SessionStore", "new_session_id",
    # 平台 headless 服务契约（orch/service）
    "DisplayEvent", "StreamSession", "SessionLog",
    "escape_markup", "truncate", "build_media_parts", "media_capabilities",
]
