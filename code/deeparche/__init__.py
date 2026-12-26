"""
DeepArche - 模块化 AI Agent 框架（平台/产品分层——S4 2026-09-12）。

平台（零约定——通用 agents 开发）：
- core: Agent 内核（types、context、tools、loop、hooks、compaction、permission）
- llm: LLM 协议适配（adapter、client、pricing、fallback、media）
- orch: 通用编排（bootstrap 显式装配、session、resume/turn、subagent、
  approval 规则闭包、service headless 契约、providers、model_config）
- builtin: 通用工具包（file/shell/repo_map/mcp/skills 等——目录显式）

产品（吃约定——我们的 harness/CLI 是平台的第一个消费者）：
- product: 产品编排（config 两级/assembly/agents/actions/approval/checkpoint/
  revert/instructions）+ 服务契约（api）+ 展示（cli）+ 工具接线（tools）

惰性导出（PEP 562——2026-09-12 底座卓越 A′1）：
本模块**不做任何 eager 导入**——`import deeparche.core` 只加载内核，
不连带产品层与重依赖（0.5.0 审计：core 导入曾连带 68 模块 + mcp/pydantic/rich）。
`from deeparche import X` / `deeparche.X` 首次访问时才导入对应模块（见 _LAZY）。
公共契约分级见 code/deeparche/CONTRACT.md。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

__version__ = "0.55.0"  # 版本单一来源（2026-08-17）：hatchling 动态版本
# 读取本字段（pyproject [tool.hatch.version]）——构建/运行时同源；
# 升级只改本字段 + CHANGELOG 追加一节（此前双维护曾漏改漂移）
# 版本历史（0.3.0 起全量）迁移至 CHANGELOG.md（D2 2026-09-18——本文件只留
# 单一来源字段；发行/升级时：改 __version__ 一处 + CHANGELOG 追加一节）。
# 当前版本摘要（0.30.0）：**接线与真源战役（WebUI 假 UI 清零 + 配置真实来源 + 分层）**
#   —— 审批三模式独立面板（切换即写本地级配置 + 回读校验；`reviewer` 预校验不过
#   则拒写并说明）· 旧 WebUI 设置面板（已随展示层归档；字体维护命令已归档）·
#   假 UI 清零（上下文环 → `/compact`；待决徽章
#   可点跳转；智能体芯片显示真值 `checkpoint.agent` 并接线 `/agent`）· 跨区
#   `/sessions resume` 的 **work_dir 语义对齐**（`state.workspace` / Changes / revert 基准 /
#   侧栏 `contains_current` 全部跟随目标目录——修"切到工作区但运行目录未同步"）·
#   侧栏「＋添加工作区」（接线既有 `POST /api/workspaces`）· 回合尾栏动作
#   （`/sessions revert`・`/sessions fork`・复制）· 窄屏标题栏 JS 折叠（修 `<details>` 在 Chrome 下
#   语言按钮消失）· 紧凑密度真正生效 · `/name <前缀> <名称>` · 侧栏投影缓存陈旧
#   修复（`sidebar_view(force=True)`）· **WebUI 分层重构**（`static/core.js` +
#   `static/panes/*.js` 六块；`app.js` 4614→4189 行；守卫扩为递归静态扫描 +
#   "引用即可服务" + 体量棘轮）——**无缓存纪元**（工具面/系统提示词逐字节一致）
#   ——详见 CHANGELOG.md「0.30.0」。
# （历史）0.27.2：**飞书卡片改态（S6d 补丁）**——点击/超时/停机 →
#   `PATCH im/v1/messages/:message_id` 改卡为只读「已选择 X / 已超时 / 已作废」
#   （无按钮）；过期/停听后回传仍受理 → 失效改态 + 文案（消除平台「回调服务
#   未在线」常驻可点面）；与 WebUI 卡状态机对齐（pending → resolved / stale）；
#   改态失败降级链（原卡派生 → 最小卡 → 文本收口——计数可见）；
#   出站面新增 `FeishuClient.update_card`（`transport.patch_json` 单一骨架）——
#   **无缓存纪元**（工具面/系统提示词逐字节一致）——详见 CHANGELOG.md「0.27.2」。
# （历史）0.27.1：**飞书卡片真端点接线（S6c 补丁）**——确认/选择卡
#   出站（`confirm_card`/`select_card` 经 `FeishuClient.send_card`；失败文本
#   回退）+ `card.action.trigger` 回传（`parse_card_action_event` →
#   `handle_card_action` → 与 WebUI 同一决策面：approve/deny/remember；选项
#   白名单；**同一 id 只受理一次**；超时 deny/取消）+ 飞书业务命令
#   （`/命令` → KIND_COMMAND 同队列——渠道平级）+ 停机收口；
#   能力矩阵 feishu card → **full**——**无缓存纪元**——详见 CHANGELOG.md「0.27.1」。
# （历史）0.27.0：**SSE 事件流 + 渠道正式化**（累计批 S5+S6）——S5：
#   `GET /api/events/stream`（与 /api/events 同源同游标；断线续传
#   Last-Event-ID/since；15s 心跳）· 前端 SSE 优先失败回退 250ms 轮询 ·
#   探测工具 `probe_multimodal.py` 入库（stdlib only；不进 wheel）；
#   S6：`ChannelAddress`（kind/id/extra + to_handle）+ `ChannelConverter`
#   转换协议（入站仍只经 InputQueue）· 能力矩阵常量单源（cli/webui/desktop/
#   feishu——`docs/渠道能力矩阵-20260927.md` 逐字一致）· 飞书卡片模板骨架
#   （confirm/select——契约+mock，真端点后置）· `feishu_send`(tool)≠
#   `feishu`(channel) 命名不互通——**无缓存纪元**——详见 CHANGELOG.md「0.27.0」。
# （历史）0.26.1：**S1b ts 语义修正（补丁）**——user 消息 `ts` = 发送/入队
#   时刻（队列 enqueue 单源打点 + payload 透传；直接调用取 run_turn 收到
#   时刻；已有不重写）+ `user_text` 事件带 ts；慢回合「实时头==刷新头」
#   恢复一致——**无缓存纪元**——详见 CHANGELOG.md「0.26.1」。
# （历史）0.26.0：**展示/语义批 S1–S4**——S1 消息级 `ts`（ISO8601
#   显式 Z 存储；CLI/WebUI 本地展示；存量「—」；不进 LLM 消息）· S2 审批/
#   选择**默认无限等**（超时只读归档 WebUI 的 TOML 配置）· S1b/S1c 回合头=开始时刻/
#   尾=完成+耗时（`duration_ms` 落盘）· 消息稳定 id · 附件 schema · 队列空态收起 ·
#   回底钮 · 流式光标 · S3 切会话自动重放 + 命令二级候选（grammar +
#   `/api/args`）· S4 图片粘贴/上传（内容寻址 media；magic/上限/无穿越）
#   ——**无缓存纪元**——详见 CHANGELOG.md「0.26.0」。
# （历史）0.25.0：**W-UI4**——队列可见可控（`/api/queue`+浮窗）·
#   回合包装（`.turn`）· 流式丝滑（250ms+rAF+增量）· 可渲染块
#   「渲染|源码|复制」（默认渲染；失败落源码+原因条）·
#   Mermaid 11.4.1 vendor（MIT；惰加载；包体 +2.57MB）——**无缓存纪元**。
# （历史）0.24.3：**W-UI3a 完整版**（含 W-UI2）——确认/选择卡
#   防压扁（flex-shrink:0 + min-height:120px）、内容/输入盒同轴且
#   **各列左缘一致**（max-width + width:100% + margin-inline:auto）、`/` 面板全量＋
#   限高滚动；**⚠ 0.24.1（卡压扁）/ 0.24.2（消息列缩宽）勿用**——
#   **无缓存纪元**——详见 CHANGELOG.md「0.24.3」。
# （历史）0.24.1：**W-UI2**——纯展示层修复：（U1）`/` 命令面板
#   可见（挂 `.composer`——不再被 `overflow:hidden` 裁剪）；（U2/U4/U5/U7）工具卡
#   折叠 + 滚动 + 最小高度 + 单列；（U3/U6）选择卡换行/限高、确认卡 sticky；
#   （U8–U10）autoGrow/a11y/z-token——**无缓存纪元**——详见 CHANGELOG.md「0.24.1」。

# ============================================================
# 惰性导出表（名称 → (模块, 属性)）——单源；TYPE_CHECKING 段与之一致
# （test_import_isolation 用 AST 校验两处同步——防漏改）
# ============================================================

_LAZY: dict[str, tuple[str, str]] = {
    # ---- core 内核 ----
    "Part": ("deeparche.core.types", "Part"),
    "Turn": ("deeparche.core.types", "Turn"),
    "Usage": ("deeparche.core.types", "Usage"),
    "StreamEvent": ("deeparche.core.types", "StreamEvent"),
    "ContextManager": ("deeparche.core.context", "ContextManager"),
    "SessionWriteFence": ("deeparche.core.context", "SessionWriteFence"),
    "BackgroundOperationToken": ("deeparche.core.context",
                                 "BackgroundOperationToken"),
    "SessionMutationError": ("deeparche.core.context", "SessionMutationError"),
    "SessionMutationBusy": ("deeparche.core.context", "SessionMutationBusy"),
    "SessionWriteFenced": ("deeparche.core.context", "SessionWriteFenced"),
    "ToolRegistry": ("deeparche.core.tools", "ToolRegistry"),
    "ToolDef": ("deeparche.core.tools", "ToolDef"),
    "CommandDef": ("deeparche.core.tools", "CommandDef"),
    "infer_schema": ("deeparche.core.tools", "infer_schema"),
    "AgentLoop": ("deeparche.core.loop", "AgentLoop"),
    "Resource": ("deeparche.core.permission", "Resource"),
    "Rule": ("deeparche.core.permission", "Rule"),
    "AgentHook": ("deeparche.core.hooks", "AgentHook"),
    "HookContext": ("deeparche.core.hooks", "HookContext"),
    "CompactionPolicy": ("deeparche.core.compaction", "CompactionPolicy"),
    "LLMSummarizer": ("deeparche.core.compaction", "LLMSummarizer"),
    "EnvDetailsFilter": ("deeparche.core.filters", "EnvDetailsFilter"),
    "OutputHistory": ("deeparche.product.cli.history", "OutputHistory"),
    "SandboxRunner": ("deeparche.core.sandbox", "SandboxRunner"),
    "CapabilitySandboxRunner": ("deeparche.core.sandbox", "CapabilitySandboxRunner"),
    "SubprocessSandbox": ("deeparche.core.sandbox", "SubprocessSandbox"),
    "SandboxRequest": ("deeparche.core.sandbox", "SandboxRequest"),
    "SandboxResult": ("deeparche.core.sandbox", "SandboxResult"),
    "create_sandbox": ("deeparche.core.sandbox", "create_sandbox"),
    "SessionLog": ("deeparche.orch.log", "SessionLog"),
    "DEFAULT_RESULT_TRUNCATE_CHARS": ("deeparche.core.tools", "DEFAULT_RESULT_TRUNCATE_CHARS"),
    "truncate_result": ("deeparche.core.tools", "truncate_result"),
    "TRUNCATE_SUFFIX": ("deeparche.core.tools", "TRUNCATE_SUFFIX"),
    # ---- llm 协议 ----
    "ProtocolAdapter": ("deeparche.llm.adapter", "ProtocolAdapter"),
    "ThinkingConfig": ("deeparche.llm.adapter", "ThinkingConfig"),
    "LLMClient": ("deeparche.llm.client", "LLMClient"),
    "FallbackLLM": ("deeparche.llm.fallback", "FallbackLLM"),
    "ModelPricing": ("deeparche.llm.pricing", "ModelPricing"),
    "CostTracker": ("deeparche.llm.pricing", "CostTracker"),
    "get_nested": ("deeparche.llm.stream_parser", "get_nested"),
    "parse_compatible_usage": ("deeparche.llm.stream_parser", "parse_compatible_usage"),
    # ---- orch 通用编排 ----
    "Session": ("deeparche.orch.session", "Session"),
    "FileSessionStore": ("deeparche.orch.session", "FileSessionStore"),
    "SessionStore": ("deeparche.orch.session", "SessionStore"),
    "EnvironmentSnapshot": ("deeparche.orch.session", "EnvironmentSnapshot"),
    "BuildConfig": ("deeparche.orch.bootstrap", "BuildConfig"),
    "AgentComponents": ("deeparche.orch.bootstrap", "AgentComponents"),
    "build_agent": ("deeparche.orch.bootstrap", "build_agent"),
    "SessionRuntime": ("deeparche.orch.runtime", "SessionRuntime"),
    "run_agent_once": ("deeparche.orch.runtime", "run_agent_once"),
    "default_consume": ("deeparche.orch.runtime", "default_consume"),
    "prepare_turn": ("deeparche.orch.turn", "prepare_turn"),
    "finalize_turn": ("deeparche.orch.turn", "finalize_turn"),
    # ---- builtin 通用工具 ----
    "build_repo_map_for_project": ("deeparche.builtin.repo_map", "build_repo_map_for_project"),
    "register_repo_map_tool": ("deeparche.builtin.repo_map", "register_repo_map_tool"),
    "MCPManager": ("deeparche.builtin.mcp", "MCPManager"),
    "MCPServerConfig": ("deeparche.builtin.mcp", "MCPServerConfig"),
    "SkillManager": ("deeparche.builtin.skills", "SkillManager"),
    "SkillInfo": ("deeparche.builtin.skills", "SkillInfo"),
    "parse_frontmatter": ("deeparche.builtin.skills", "parse_frontmatter"),
    # ---- orch.service headless 契约 ----
    "DisplayEvent": ("deeparche.orch.service", "DisplayEvent"),
    "TYPE_REASONING": ("deeparche.orch.service", "TYPE_REASONING"),
    "TYPE_REASONING_END": ("deeparche.orch.service", "TYPE_REASONING_END"),
    "TYPE_TEXT": ("deeparche.orch.service", "TYPE_TEXT"),
    "TYPE_TOOL_CALL": ("deeparche.orch.service", "TYPE_TOOL_CALL"),
    "TYPE_TOOL_RESULT": ("deeparche.orch.service", "TYPE_TOOL_RESULT"),
    "TYPE_CONFIRM_REQUEST": ("deeparche.orch.service", "TYPE_CONFIRM_REQUEST"),
    "TYPE_DONE": ("deeparche.orch.service", "TYPE_DONE"),
    "TYPE_ERROR": ("deeparche.orch.service", "TYPE_ERROR"),
    "TYPE_WARN": ("deeparche.orch.service", "TYPE_WARN"),
    "TYPE_COMPACTION": ("deeparche.orch.service", "TYPE_COMPACTION"),
    "TYPE_STEP_READY": ("deeparche.orch.service", "TYPE_STEP_READY"),
    "StreamSession": ("deeparche.orch.service", "StreamSession"),
    "escape_markup": ("deeparche.orch.service", "escape_markup"),
    "truncate": ("deeparche.orch.service", "truncate"),
    "media_capabilities": ("deeparche.orch.service", "media_capabilities"),
    "build_media_parts": ("deeparche.orch.service", "build_media_parts"),
    # ---- product 产品面（第一个消费者——顶层保持可达） ----
    "Agent": ("deeparche.product.agent", "Agent"),
    "load_config": ("deeparche.product.orch.config", "load_config"),
    "RuntimeConfig": ("deeparche.product.orch.config", "RuntimeConfig"),
    "SessionConfig": ("deeparche.product.orch.config", "SessionConfig"),
    "SessionOverrides": ("deeparche.product.orch.config", "SessionOverrides"),
    "resolve_session_config": ("deeparche.product.orch.config", "resolve_session_config"),
    "default_safety_checker": ("deeparche.product.orch.approval", "default_safety_checker"),
    "AssemblyConfig": ("deeparche.product.orch.assembly", "AssemblyConfig"),
    "assemble_session": ("deeparche.product.orch.assembly", "assemble_session"),
    "discover_presets": ("deeparche.product.orch.agents", "discover_presets"),
    "apply_preset": ("deeparche.product.orch.agents", "apply_preset"),
    "register_product_tools": ("deeparche.product.tools.registry", "register_product_tools"),
    "ProductRuntime": ("deeparche.product.api.runtime", "ProductRuntime"),
    "CommandContext": ("deeparche.product.api.commands", "CommandContext"),
    "register_commands": ("deeparche.product.api.commands", "register_commands"),
    "SESSIONS_DIR": ("deeparche.product.orch.paths", "SESSIONS_DIR"),
}

if TYPE_CHECKING:  # 静态分析/IDE 补全（运行时不执行——与 _LAZY 保持一致）
    from deeparche.builtin.mcp import MCPManager, MCPServerConfig
    from deeparche.builtin.repo_map import (
        build_repo_map_for_project,
        register_repo_map_tool,
    )
    from deeparche.builtin.skills import SkillInfo, SkillManager, parse_frontmatter
    from deeparche.core.compaction import CompactionPolicy, LLMSummarizer
    from deeparche.core.context import (
        BackgroundOperationToken,
        ContextManager,
        SessionMutationBusy,
        SessionMutationError,
        SessionWriteFence,
        SessionWriteFenced,
    )
    from deeparche.product.cli.history import OutputHistory
    from deeparche.core.filters import EnvDetailsFilter
    from deeparche.core.hooks import AgentHook, HookContext
    from deeparche.orch.log import SessionLog
    from deeparche.core.loop import AgentLoop
    from deeparche.core.permission import Resource, Rule
    from deeparche.core.sandbox import (
        CapabilitySandboxRunner,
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
        ToolDef,
        ToolRegistry,
        infer_schema,
        truncate_result,
    )
    from deeparche.core.types import Part, StreamEvent, Turn, Usage
    from deeparche.llm.adapter import ProtocolAdapter, ThinkingConfig
    from deeparche.llm.client import LLMClient
    from deeparche.llm.fallback import FallbackLLM
    from deeparche.llm.pricing import CostTracker, ModelPricing
    from deeparche.llm.stream_parser import get_nested, parse_compatible_usage
    from deeparche.orch.bootstrap import AgentComponents, BuildConfig, build_agent
    from deeparche.orch.runtime import (
        SessionRuntime,
        default_consume,
        run_agent_once,
    )
    from deeparche.orch.service import (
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
        TYPE_WARN,
        DisplayEvent,
        StreamSession,
        build_media_parts,
        escape_markup,
        media_capabilities,
        truncate,
    )
    from deeparche.orch.session import (
        EnvironmentSnapshot,
        FileSessionStore,
        Session,
        SessionStore,
    )
    from deeparche.orch.turn import finalize_turn, prepare_turn
    from deeparche.product.agent import Agent
    from deeparche.product.api.commands import CommandContext, register_commands
    from deeparche.product.api.runtime import ProductRuntime
    from deeparche.product.orch.agents import apply_preset, discover_presets
    from deeparche.product.orch.approval import default_safety_checker
    from deeparche.product.orch.assembly import AssemblyConfig, assemble_session
    from deeparche.product.orch.config import (
        RuntimeConfig,
        SessionConfig,
        SessionOverrides,
        load_config,
        resolve_session_config,
    )
    from deeparche.product.orch.paths import SESSIONS_DIR
    from deeparche.product.tools.registry import register_product_tools


def __getattr__(name: str):
    """惰性导出（PEP 562）：首次访问才导入对应模块（导入结果缓存在 globals）。"""
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
            f"（公共契约分级见 code/deeparche/CONTRACT.md）")
    module = importlib.import_module(target[0])
    value = getattr(module, target[1])
    globals()[name] = value  # 缓存：后续访问零开销
    return value


def __dir__() -> list[str]:
    """dir() 覆盖（含未访问的惰性名称——REPL/补全友好）。"""
    return sorted(set(globals()) | set(_LAZY))


__all__ = sorted(_LAZY)
