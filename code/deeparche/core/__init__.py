"""
deeparche.core —— 内核层公开 API（开发者入口）。

用法（从零构建自定义 agent，见 examples/dev/platform/quickstart_kernel.py）：
    from deeparche.core import (AgentLoop, ContextManager, ToolRegistry,
                                CompactionPolicy, LLMSummarizer)
    tools = ToolRegistry()
    tools.add(name="echo", description="回显", parameters={...}, fn=lambda: "ok")
    context = ContextManager(system_message="你是助手")
    loop = AgentLoop(llm=llm, context=context, tools=tools)
    for event in loop.run_stream("你好"):
        ...

核心概念：
- AgentLoop：工具循环（hooks/安全/压缩/媒体门控/doom 防护）
- ContextManager：上下文（缓存安全：system 会话内 byte-stable）
- ToolRegistry：工具注册（register 装饰器 / add 程序化 + schema 自动推断）
- Rule/Resource：权限规则与资源契约（决策函数由编排层注入）
- StreamEvent：流式事件（reasoning/text/tool_call/tool_result/confirm_request/done/error）
"""
from deeparche.core.approval import (
    APPROVAL_STATUSES,
    APPROVED,
    CANCELLED,
    DENIED,
    TIMEOUT,
    ApprovalOutcome,
    ApprovalPort,
    ApprovalTicket,
)
from deeparche.core.call_lease import (
    CallLease,
    CallLeaseRegistry,
    CleanupFailure,
    LeaseClosedError,
)
from deeparche.core.tool_host import ToolHost, ToolHostResult
from deeparche.core.command_grammar import CommandResult
from deeparche.core.compaction import (CompactionPolicy, LLMSummarizer,
                                       Summarizer, SummaryResult)
from deeparche.core.context import (
    BackgroundOperationToken,
    ContextManager,
    SessionMutationBusy,
    SessionMutationError,
    SessionWriteFence,
    SessionWriteFenced,
)
from deeparche.core.token_estimate import (
    estimate_media_tokens,
    estimate_tokens,
    estimate_turn_tokens,
)
from deeparche.core.errors import (
    ALL_TOOL_ERROR_CODES,
    PERMISSION_DENIED,
    SANDBOX_BLOCKED,
    TOOL_CRASH,
    TOOL_TIMEOUT,
    is_tool_error_code,
)
from deeparche.core.filters import EnvDetailsFilter
from deeparche.core.hooks import (
    AgentHook,
    HookAbortRun,
    HookContext,
    NoOpHook,
    SkipLLMCall,
    SkipToolExecution,
)
from deeparche.core.invariants import InvariantError, invariant
from deeparche.core.loop import AgentLoop
from deeparche.core.media import (
    EXT_TO_MIME,
    build_data_url,
    mime_for_path,
    modality_of,
    resolve_media_exts,
)
from deeparche.core.permission import (
    Rule,
    Resource,
)
from deeparche.core.sandbox import (
    CapabilitySandboxRunner,
    DockerSandbox,
    SandboxRequest,
    SandboxResult,
    SandboxRunner,
    SubprocessSandbox,
    create_sandbox,
)
from deeparche.core.tools import (
    DEFAULT_RESULT_TRUNCATE_CHARS,
    TRUNCATE_SUFFIX,
    CommandDef,
    CommandSpec,
    ToolDef,
    ToolRegistry,
    infer_schema,
    truncate_result,
)
from deeparche.core.types import CANCELLED_MARKER, Part, StreamEvent, Turn, Usage

__all__ = [
    "AgentLoop", "AgentHook", "HookContext", "HookAbortRun", "NoOpHook",
    "SkipLLMCall", "SkipToolExecution",
    "ApprovalPort", "ApprovalTicket", "ApprovalOutcome",
    "CallLease", "CallLeaseRegistry", "CleanupFailure", "LeaseClosedError",
    "ToolHost", "ToolHostResult",
    "APPROVED", "DENIED", "TIMEOUT", "CANCELLED", "APPROVAL_STATUSES",
    "ContextManager", "estimate_tokens", "estimate_turn_tokens", "estimate_media_tokens",
    "SessionWriteFence", "BackgroundOperationToken", "SessionMutationError",
    "SessionMutationBusy", "SessionWriteFenced",
    "ToolRegistry", "ToolDef", "infer_schema", "CommandDef", "CommandSpec",
    "CommandResult",
    "DEFAULT_RESULT_TRUNCATE_CHARS", "truncate_result", "TRUNCATE_SUFFIX",
    "Rule", "Resource",
    "CompactionPolicy", "LLMSummarizer", "Summarizer", "SummaryResult",
    "Part", "Turn", "Usage", "StreamEvent", "CANCELLED_MARKER",
    "EnvDetailsFilter",
    "SandboxRunner", "SubprocessSandbox", "CapabilitySandboxRunner",
    "DockerSandbox", "SandboxRequest", "SandboxResult", "create_sandbox",
    "EXT_TO_MIME", "mime_for_path", "modality_of", "build_data_url", "resolve_media_exts",
    "TOOL_TIMEOUT", "PERMISSION_DENIED", "SANDBOX_BLOCKED", "TOOL_CRASH",
    "ALL_TOOL_ERROR_CODES", "is_tool_error_code",
    "invariant", "InvariantError",
]
