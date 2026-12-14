"""会话动作服务（命令动作单源——S3 2026-09-12 按域拆分自 actions.py）。

子模块：
- base：反馈级别 + CommandContext + resume/落盘原语
- helpers：时间/消息/成本辅助
- session：会话域命令
- approval：审批域命令（/approval——三端同源接线）
- agent：智能体域命令
- revert：回滚域命令

展示层（product.cli / product.api.commands）经本包公共面导入——
拆分仅内部结构变化，公共面不变。
"""

from deeparche.product.orch.actions.agent import (
    _switch_provider_model,
    cmd_agent,
    cmd_model,
    cmd_provider,
    cmd_resume,
    cmd_thinking,
)
from deeparche.product.orch.actions.approval import (
    cmd_approval,
)
from deeparche.product.orch.actions.cwd import (  # 2026-10-01：/pwd /cd（目录域）
    cmd_cd,
    cmd_pwd,
)
from deeparche.product.orch.actions.base import (
    L_DIM,
    L_ERR,
    L_INFO,
    L_OK,
    L_WARN,
    CommandContext,
    cmd_help,
    materialize_pending_session,
    rebuild_context_for_resume,
    save_session,
)
from deeparche.product.orch.actions.helpers import (
    _cost_rows,
    _current_model_efforts,
    _normalize_messages,
    _replay_history,
    fmt_session_time,
)
from deeparche.product.orch.actions.revert import (
    cmd_sessions_revert,
)
from deeparche.product.orch.actions.runtime import (  # 2026-10-02：/sandbox /cancel（运行控制域）
    cmd_cancel,
    cmd_sandbox,
)
from deeparche.product.orch.actions.session import (
    cmd_auth,
    cmd_checkpoint,
    cmd_checkpoints,
    cmd_compact,
    cmd_config,
    cmd_cost,
    cmd_diff,
    cmd_sessions_fork,
    cmd_cost_display,
    cmd_max_turns,
    cmd_verbose,
    cmd_name,
    cmd_new,
    cmd_save,
    cmd_sessions,
)
from deeparche.product.orch.actions.workspace import (
    cmd_workspace,
)

__all__ = [
    "L_DIM",
    "L_ERR",
    "L_INFO",
    "L_OK",
    "L_WARN",
    "CommandContext",
    "_cost_rows",
    "_current_model_efforts",
    "_normalize_messages",
    "_replay_history",
    "_switch_provider_model",
    "cmd_agent",
    "cmd_approval",
    "cmd_auth",
    "cmd_checkpoint",
    "cmd_checkpoints",
    "cmd_compact",
    "cmd_config",
    "cmd_cost",
    "cmd_diff",
    "cmd_sessions_fork",
    "cmd_cost_display",
    "cmd_max_turns",
    "cmd_verbose",
    "cmd_model",
    "cmd_name",
    "cmd_new",
    "cmd_provider",
    "cmd_resume",
    "cmd_sessions_revert",
    "cmd_save",
    "cmd_sessions",
    "cmd_thinking",
    "cmd_workspace",
    "fmt_session_time",
    "materialize_pending_session",
    "rebuild_context_for_resume",
    "save_session",
    # 2026-10-01（命令面补全·第 2 步）：目录域命令 /pwd /cd
    "cmd_cd",
    "cmd_pwd",
    # 2026-10-02（命令面收尾）：运行控制域 /sandbox /cancel
    "cmd_cancel",
    "cmd_sandbox",
]
