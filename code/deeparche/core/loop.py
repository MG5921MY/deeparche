"""
Agent 主循环模块：思考 → 行动 → 观察

本模块提供 Agent 的核心执行循环，是 Agent 与 LLM 和工具交互的核心引擎。

设计原理：
- 经典的 Think-Act-Observe 循环模式
- 钩子系统提供可观测性和控制流
- 安全策略检查工具权限
- 上下文压缩策略控制 Token 使用

核心组件：
- AgentLoop：Agent 主执行循环

支持的功能：
- 钩子系统（可观测性 + 控制流）
- 安全策略（工具权限检查）
- 上下文压缩（CompactionPolicy）
- 流式输出（实时更新）
- 并行工具执行

执行流程：
1. 思考（Think）：调用 LLM 获取响应
2. 行动（Act）：执行工具调用（如果有）
3. 观察（Observe）：将工具结果返回给 LLM
4. 循环：重复直到完成或达到最大轮次

使用场景：
- Agent 与 LLM 的交互循环
- 工具调用和结果处理
- 流式输出和实时更新
- 安全策略执行

注意事项：
- 轮次默认不限制（0）——doom-loop 检测防无限循环；可显式设上限
- 并行工具执行提高效率
- 钩子系统提供扩展点
- 安全策略保护系统安全
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import threading
import time
import traceback
import uuid
import warnings
from dataclasses import asdict, dataclass, field, is_dataclass
from itertools import count
from typing import Any, Generator

from deeparche.core.approval import APPROVED as APPROVAL_APPROVED
from deeparche.core.approval import CANCELLED as APPROVAL_CANCELLED
from deeparche.core.compaction import (COMPACT_SKIP_TEXT,
                                       COMPACTION_STAGE_APPLY,
                                       COMPACTION_STAGE_PERSIST,
                                       COMPACTION_STAGE_PROJECTION,
                                       COMPACTION_STAGE_SUMMARY,
                                       CompactionPolicy)
from deeparche.core.context import ContextManager
from deeparche.core.turn_token import (
    TurnToken, TurnCancelled, TurnBusyError, accepts_cancel_token,
    iter_with_cancel,
)
from deeparche.core.turn_transaction import TurnTransaction
from deeparche.core.provider_error import classify_provider_error
from deeparche.core.hooks import (
    AgentHook,
    HookAbortRun,
    HookContext,
    SkipLLMCall,
    SkipToolExecution,
)
from deeparche.core.inject_texts import inject_text
from deeparche.core.request_cleanup import (
    MIN_RETRY_REDUCTION,
    measure_serialized_payload_bytes,
)
from deeparche.core.tools import (DEFAULT_MAX_PARALLEL_TOOLS,
                                  DEFAULT_RESULT_TRUNCATE_CHARS, ToolRegistry,
                                  truncate_result)
from deeparche.core.types import (
    parse_tool_arguments,
    CANCELLED_MARKER,
    Part,
    StreamEvent,
    Turn,
    ensure_tool_call_id,
)


# ============================================================
# 消费结果三态（C4 2026-09-16——模块级常量，替代散落魔法字符串）：
# `_stream_consume_llm`/`_gate_parsed_calls`/`_emit_tool_results` 的
# 整回合控制信号（生成器 return 值）：
#   RESULT_ABORT   终止整回合（错误/取消/hook 中止——done 已补发）
#   RESULT_RECLAIM 崩溃回收后重发本轮（未送达载荷已剥离/说明已写入）
#   RESULT_CLEANUP 413 历史清理后重发本轮（请求投影已变小，仅一次）
#   None           正常继续（无信号）
# 不引重状态机（教学可读——见审计清单 C4）。
# ============================================================
RESULT_ABORT = "abort"
RESULT_RECLAIM = "reclaim"
RESULT_CLEANUP = "cleanup"


# ============================================================
# Loop 反馈消息默认值（提示词可配置：AgentLoop(messages=...) 覆盖）
# 模板占位符：
#   doom_loop_warning    {name} {count} {limit}
#   doom_loop_force      {name} {count}
#   max_turns_reached    {max_turns}
#   turns_progress       {turn}
# ============================================================
DEFAULT_LOOP_MESSAGES = {
    "doom_loop_warning": (
        "\n[Doom loop warning: '{name}' called with identical arguments {count} "
        "times consecutively — will force-stop at {limit}]\n"
    ),
    "doom_loop_force": (
        # C0（2026-08-26）：自产合成结果去 "Error:" 前缀——失败态由
        # tool_status="error" 结构化承载（与权限拒绝路径同批去耦）
        "Doom loop detected — '{name}' was called with identical "
        "arguments {count} times consecutively. "
        "Stopping to avoid infinite repetition. Try a different approach."
    ),
    "doom_loop_stopped": "\n[Doom loop detected — stopped]\n",
    "max_turns_warning": "⚠️ Approaching max turn limit ({max_turns}), please simplify task",
    "max_turns_reached": "Max turns ({max_turns}) reached",
    # 无上限进度提示（路线 A 2026-09-13——可见性不打断；仅 max_turns<=0 生效）
    "turns_progress": (
        "ℹ️ 已持续 {turn} 轮工具循环（未设轮次上限）——"
        "可 Esc 取消或 /max-turns N 设限"
    ),
    # 软阈值提示（P0-4 2026-10-16）：`soft_ratio` 此前只有内部标志、无消费者
    # ⇒ 配置面存在但**零可见效果**。首次跨过软阈值时给用户一条可见提示
    # （**事件流——不进消息字节 ⇒ 缓存零影响**）；可经
    # `[prompts].loop_messages.compaction_soft_notice` 覆盖。
    "compaction_soft_notice": (
        "ℹ️ 上下文已用 {percent}%（软阈值 {soft}%）——接近硬压缩阈值，"
        "必要时可 /compact 或 /new"
    ),
    # 结构性放弃告警（2026-10-18）：实计**已越硬阈值**却压不动 ⇒ 此前完全
    # 静默（"压缩永久失效"无人察觉——实测 40 轮长跑 ctx 涨到 194.3K/262.1K、
    # 0 次压缩）。原因变化时上报一次（**事件流——不进消息字节**）。
    # 文案表单源在 `core.compaction.COMPACT_SKIP_TEXT`。
    "compaction_stuck_notice": (
        "⚠️ 上下文已越硬压缩阈值但**无法压缩**——{reason}；"
        "上下文将继续增长，建议 /new 起新会话（或 /compact 手动尝试）"
    ),
    # 崩溃回收（2026-09-14）：未送达载荷剥离后追加给模型的失败说明——
    # 含原因/观测事实（请求体大小）/行动建议（模型未见原内容，可改参重试）
    "recycle_note": (
        "\n\n[回收说明] 该结果因请求被端点拒绝而**未送达模型**"
        "（原因：{reason}；端点反馈：{detail}；本次请求体约 {size_kb}KB）。"
        "相关媒体载荷已剥离以减小请求体。请调整参数后重试"
        "（例如缩小/裁剪图片、减少单次读取量），或改用其他方式获取该信息。"
    ),
}

# 崩溃回收：每回合"回收-重发"上限（内核默认——编排透传 / 产品 toml 可配；
# 0 = 禁用回收。熔断只结束本轮并保留可继续的小请求体——不锁会话）
# 2026-10-19：2 → 5（用户裁定）——放宽结果截断后单轮内可能多次触顶，
# 2 次即熔断会把"改小参数重试"的机会吃光。
DEFAULT_RECYCLE_MAX_PER_TURN = 5


def _estimate_request_bytes(turns: list) -> int:
    """请求体近似字节数（崩溃回收提示用——轻量累加，不序列化整包）。

    用途：失败说明中的"观测事实"（该端点本次拒绝约 X KB）——**不做任何
    预检阻断**（不猜测网关限制；只把已发生的事实告诉模型）。文本按 UTF-8
    字节；媒体按 base64 长度；每轮 +64 框架开销。
    """
    total = 0
    for t in turns:
        total += 64
        for p in t.parts:
            if p.text:
                total += len(p.text.encode("utf-8"))
            if p.tool_result:
                total += len(p.tool_result.encode("utf-8"))
            if p.tool_arguments:
                total += len(json.dumps(p.tool_arguments,
                                        ensure_ascii=False).encode("utf-8"))
            if p.media_base64:
                total += len(p.media_base64)
            elif p.media_url:
                total += len(p.media_url)
    return total




@dataclass(frozen=True)
class StepTiming:
    """单次模型调用的计时事实（T1/PLAN-000454——只承载 timing）。

    `step_index` 与 `step_usages` 下标 / `step_ready.extra.step_index` 同值；
    step 身份/usage 继续由 step_usages/step_ready 提供，本对象不复制。
    `generation_ms` 由 Loop 用单调时钟实测（模型调用开始→完成）；
    未知则 None——不伪造 0，也不与 turn wall/generation 混用。
    """

    step_index: int
    generation_ms: int | None = None


@dataclass
class LoopTiming:
    """回合内 in-memory 计时事实（T1/PLAN-000454——不落事件/不进模型消息）。

    orch 读取 `AgentLoop.last_timing` 聚合为 turn 级 timing（T3）；
    本对象不是 durable 事实，也不是第二事件源。

    - steps：只含已有 timing 事实的 step（与 step_usages 下标对齐）；
      取消/异常/空回复/无 usage 不生成占位 step（缺失 = unknown）。
    - approval_wait_ms：本回合审批请求→决策的累计实测等待（毫秒）；
      无已完成审批 = None（unknown），不用 0 伪装。
    - approval_wait_incomplete：true = 有审批请求未在回合内到达决策
      （取消/中断/无决策）——已决策段保留实测值，但不冒充完整等待。
    """

    steps: list[StepTiming] = field(default_factory=list)
    approval_wait_ms: int | None = None
    # True = 本回合至少有一次审批请求未在回合内到达决策（取消/中断/无决策）；
    # T3 聚合时可把 approval_wait 视为 unknown，不把部分等待当完整。
    approval_wait_incomplete: bool = False

    def add_step(self, step_index: int,
                 generation_ms: int | None = None) -> None:
        """追加一个已测得（或显式未知）的 step generation 事实。"""
        self.steps.append(StepTiming(step_index=int(step_index),
                                     generation_ms=generation_ms))

    def mark_approval_pending(self) -> None:
        """审批请求已建立、尚未到达决策（取消/中断时保持 incomplete）。"""
        self.approval_wait_incomplete = True

    def mark_approval_resolved(self) -> None:
        """本次审批已到达真实决策（等待段完整）。"""
        self.approval_wait_incomplete = False

    def add_approval_wait(self, wait_ms: int) -> None:
        """累计一次审批请求→决策的实测等待（毫秒）。"""
        base = self.approval_wait_ms or 0
        self.approval_wait_ms = base + max(0, int(wait_ms))


@dataclass
class _RunFrame:
    """run_stream 运行期状态载体（2026-08-26 任务A 拆分引入）。

    跨轮回合持久：total_usage / last_call_usage / turn_gen_elapsed
    单轮回合（begin_turn 重置）：content / reasoning / tool_calls /
        turn_usage / parsed_calls / args_by_id
    """

    total_usage: Any = None
    last_call_usage: Any = None
    turn_gen_elapsed: float = 0.0
    # 本回合 in-memory 计时事实（T1）——由 `_run_stream_impl` 绑定到
    # `AgentLoop.last_timing`（同一对象）；不落事件、不进模型消息。
    timing: LoopTiming = field(default_factory=LoopTiming)
    # 本轮**逐次调用** usage（2026-10-11 多轨计费）：非线性定价（规模档
    # ctx_over）必须逐次算钱——"累计 usage 一次算价"仅对线性单价等价。
    # 与 total_usage 同生命周期（run_stream 内累计；begin_turn 不重置）。
    step_usages: list = field(default_factory=list)
    # 与 step_usages 对齐的 capture 时 pricing 快照（内核只透传 opaque dict；
    # 不 import llm/pricing）。None = 该 step 无可用快照（历史无 structured cost）。
    step_pricing: list = field(default_factory=list)
    # provider 上报金额（可选；与 step 对齐，None = 未上报）。
    step_reported_cost: list = field(default_factory=list)
    # step_ready 已通知到的 step_usages 下标（G1-G3 2026-12-13）：只做
    # 通知去重——不参与成本计算；跨轮累计（begin_turn 不重置）。
    announced_steps: int = 0
    # usage sink 已通知标记（A′2 2026-09-12——每回合恰一次）
    usage_notified: bool = False
    # ---- 单轮回合 ----
    content: str = ""
    reasoning: str = ""
    #: [(text, signature)]——Claude thinking block；无签名块 signature=None
    reasoning_blocks: list = field(default_factory=list)
    tool_calls: list = field(default_factory=list)
    turn_usage: Any = None
    parsed_calls: list = field(default_factory=list)
    args_by_id: dict = field(default_factory=dict)
    # 本批实际执行工具的统一耗时（call_id → execution_ms；sys_tool_timing
    # 同一测量值——仅供 StreamEvent 展示，不进入模型消息）
    tool_timings: dict = field(default_factory=dict)
    # 崩溃回收（跨轮累计——不随 begin_turn 重置）：本回合已回收-重发次数
    reclaim_count: int = 0
    # 413 历史清理（跨轮累计——每用户回合固定最多一次；不随 begin_turn 重置）
    cleanup_413_attempted: bool = False

    def begin_turn(self) -> None:
        """进入新一轮 LLM 调用前重置单轮缓冲。"""
        self.content = ""
        self.reasoning = ""
        self.reasoning_blocks = []
        self.tool_calls = []
        self.turn_usage = None
        self.parsed_calls = []
        self.args_by_id = {}
        self.tool_timings = {}


#: 序列化器版本（request_digest 可解释性；不随模型/配置变化）。
SERIALIZER_EPOCH = "build_messages.v1"

#: 改变模型可见前缀的事件：request_digest 必须全量重算。
_DIGEST_STRUCTURAL_KINDS = frozenset({
    "sys_reset", "sys_revert", "sys_branch", "sys_compaction",
    "sys_reclaim", "text_revision",
})


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)


def _sha16(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:16]


def _elapsed_ms(start_mono: float) -> int:
    """单调时钟毫秒差（duration 只用单调时钟；wall 只做绝对时间戳）。"""
    return int(round((time.monotonic() - start_mono) * 1000))


def _config_dict(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return {str(k): _config_dict(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_config_dict(v) for v in value]
    return str(value)


class AgentLoop:
    """Agent 主循环：思考 → 行动 → 观察。

    设计原理：
    - 经典的 Think-Act-Observe 循环模式
    - 钩子系统提供可观测性和控制流
    - 安全策略检查工具权限
    - 上下文压缩策略控制 Token 使用

    支持的功能：
    - 钩子系统（可观测性 + 控制流）
    - 安全策略（工具权限检查）
    - 上下文压缩（CompactionPolicy）
    - 流式输出（实时更新）
    - 并行工具执行

    执行流程：
    1. 思考（Think）：调用 LLM 获取响应
    2. 行动（Act）：执行工具调用（如果有）
    3. 观察（Observe）：将工具结果返回给 LLM
    4. 循环：重复直到完成或达到最大轮次

    使用场景：
    - Agent 与 LLM 的交互循环
    - 工具调用和结果处理
    - 流式输出和实时更新
    - 安全策略执行
    """

    def __init__(
        self,
        llm: Any,  # LLMClient（定义于 client.py）
        context: ContextManager,
        tools: ToolRegistry,
        *,
        max_turns: int = 0,  # 0/负数 = 不限制（路线 A 2026-09-13）
        max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,
        hooks: list[AgentHook] | None = None,
        # 安全决策回调（2026-08-26 最终精简——编排注入——loop 零权限知识）：
        # safety_checker(tool_name, resources) -> (decision: "allow"|"deny"|"ask", reason)
        # ——编排 make_checker（规则匹配 + 未命中策略）——None = 最小语义（全放行）
        # ——ask 的审批交互由 loop 事件协议承担（yield confirm_request → resolve_confirm）
        # 旧 SafetyPolicy/PermissionService 对象不再接受（规则/策略全在编排）
        safety_checker: Any = None,
        # M1.2c：审批端口的唯一 owner（core.ApprovalPort；None = fail-closed）
        approval: Any = None,
        compaction: CompactionPolicy | None = None,
        doom_loop_warn_threshold: int = 3,
        # 2026-10-19：5 → 10（用户裁定）——同参重复调用在合法场景下会超过 5 次
        # （轮询等待服务起来、重试同一命令），5 次门槛把合法重试误判为死循环
        doom_loop_force_end_threshold: int = 10,
        messages: dict | None = None,
        capabilities: dict | None = None,
        # P0-7：工具结果截断阈值（此前硬编码 10KB）+ max_turns 警告提前量（此前固定倒数第二轮）
        result_truncate_limit: int = DEFAULT_RESULT_TRUNCATE_CHARS,
        max_turns_warn_ahead: int = 2,
        # 无上限模式进度提示间隔（0=关闭；仅 max_turns<=0 生效——可见性不打断）
        turn_notice_every: int = 100,
        # 2026-08-03：异步执行（后台任务）——工具异步三态：
        # ToolDef.background（True/False 显式）> default_async（全局）> 内置同步
        # background_runner: 后台任务容器（None = 无后台能力，background 工具降级同步）
        default_async: bool = False,
        background_runner: Any = None,
        # 2026-08-05（wait_policy——后台任务等待语义可配置）：
        # "wait_all"（默认——现状）：done 前等待全部后台任务完成并注入结果
        # "detach"：done 直接返回——后台任务继续运行（结果由上层
        #   drain_results 收集/通知——如 REPL 输入前轮询；不空悬原则的放宽）
        wait_policy: str = "wait_all",
        # 2026-09-12（A′2 底座卓越——记账单源）：usage sink——每回合恰一次，
        # 在本轮带 usage 的 done 产出前调用：(turn_usage, last_call_usage,
        # turn_elapsed, step_usages) -> None。内核不感知成本概念（不 import
        # llm）；step_usages = 本轮逐次调用 usage（2026-10-11 多轨计费——
        # 非线性定价必须逐次算钱；线性定价下与累计一次算价等价）；
        # 编排层（build_agent）注入 cost_tracker.add 适配闭包；sink 异常
        # 吞 + warn（记账问题不得中断回合）。None = 不通知。
        usage_sink: Any = None,
        # OUT-389：每 step 的 opaque pricing capture 回调（编排注入；
        # 内核只透传到 turn event，不感知成本/货币/定价）。
        step_pricing_provider: Any = None,
        # D2（2026-10-16——提示词可达性收编）：用户通道**注入文案表**
        # （`[prompts].inject_messages` 解析结果）。内核不读配置——产品经
        # 装配显式传入；None/空 = 全部用内置默认（逐字节不变）。本表键
        # `deny_safety` / `deny_user` 分别覆盖审批拒绝的两条结果文案。
        inject_messages: dict | None = None,
    ) -> None:
        """初始化 Agent 循环。

        Args:
            llm: LLM 客户端
            context: 上下文管理器
            tools: 工具注册表
            max_turns: 最大对话轮次（0/负数 = 不限制——路线 A 2026-09-13；
                护栏 = doom-loop 检测 + 真实 usage 压缩 + 厂商硬限）
            max_parallel_tools: 最大并行工具执行数（默认单源 =
                `core.tools.DEFAULT_MAX_PARALLEL_TOOLS`；产品经
                `[agent] max_parallel_tools` 覆盖）
            hooks: 钩子列表
            safety_checker: 安全决策回调（编排注入——None = 最小语义全放行）
            approval: 审批端口（实现 core.ApprovalPort；None = ask 时 fail-closed）
            compaction: 压缩策略
            doom_loop_warn_threshold: 连续相同工具调用警告阈值（0 = 禁用检测）
            doom_loop_force_end_threshold: 连续相同工具调用强制结束阈值（0 = 禁用）
            messages: 反馈消息覆盖（默认见 DEFAULT_LOOP_MESSAGES；
                键：doom_loop_warning/doom_loop_force/max_turns_reached/
    doom_loop_stopped/max_turns_warning）
            capabilities: 模型能力（含 modalities/video_fps/video_resolution/
                media_exts；None = 纯文本，媒体一律占位——见 llm/media.py 门控）
            result_truncate_limit: 工具结果截断阈值（默认
                DEFAULT_RESULT_TRUNCATE_CHARS；0 = 禁用截断）
            max_turns_warn_ahead: max_turns 警告提前量（默认 2；仅上限模式）
            turn_notice_every: 无上限模式进度提示间隔（默认 100；0=关闭——
                仅 max_turns<=0 生效；可见性提示不打断——路线 A）
            default_async: 工具异步三态全局默认（ToolDef.background 显式 >
                本默认 > 内置同步）
            background_runner: 后台任务容器（None = 无后台能力——background
                工具降级同步）
            wait_policy: 后台任务等待语义（"wait_all"=done 前等全部后台完成
                /"detach"=done 直接返回——后台由上层收集——REPL 场景）
            usage_sink: 用量通知回调（(turn_usage, last_call, elapsed,
                step_usages) -> None——每回合恰一次；编排层注入记账闭包；
                step_usages = 本轮**逐次调用** usage（多轨计费逐次算钱用）；
                None = 不通知）
            inject_messages: 用户通道注入文案表（`[prompts].inject_messages`
                解析结果——本 loop 消费 `deny_safety` / `deny_user`；
                None/空 = 内置默认，输出与未配置时逐字节相同）

        记忆说明：记忆 = md 文件（两级 project/ 与 timeline/ 结构——目录
        约定由装配方/产品层提供），由模型用现有
        文件工具主动读写（见 product/orch/instructions.py 与 ARCHITECTURE.md）；
        内核不做被动注入——零缓存影响，符合生产实践（MiMo-Code / Claude Code）。
        """
        self.llm = llm
        self.context = context
        self.tools = tools
        self.max_turns = max_turns
        self.max_parallel_tools = max_parallel_tools
        self.hooks = list(hooks or [])
        # 2026-08-26（最终精简）：安全决策回调（编排注入——None = 最小语义全放行）
        self.safety_checker = safety_checker
        # M1.2c：单一 approval owner；未注入时 ask 一律拒绝，不落第二份事实。
        self.approval = approval
        self.approval_requester = "main"
        self.compaction = compaction
        # P1-4：压缩种子只认 UsageLedger 的**最后一次请求** input
        # （provider 绑定本 loop context；累计值只用于成本展示）。
        if (self.compaction is not None
                and hasattr(self.compaction, "usage_provider")):
            self.compaction.usage_provider = getattr(
                self.context, "latest_request_usage", None)
        self.doom_loop_warn_threshold = doom_loop_warn_threshold
        self.doom_loop_force_end_threshold = doom_loop_force_end_threshold
        self._messages = {**DEFAULT_LOOP_MESSAGES, **(messages or {})}
        self._result_truncate_limit = result_truncate_limit
        self._max_turns_warn_ahead = max(1, max_turns_warn_ahead)
        self._turn_notice_every = max(0, int(turn_notice_every))
        self.capabilities = capabilities  # 模型媒体能力（媒体门控，见 llm/media.py）
        # request_digest 前缀缓存：append-only 回合只更新新增消息；结构事件全量。
        self._digest_state: dict | None = None
        # 异步执行（后台任务）：全局默认 + 任务容器（工具级 ToolDef.background 覆盖）
        self._default_async = default_async
        self.background_runner = background_runner
        # 后台任务等待语义（"wait_all" | "detach"——编排层决策，引擎提供能力）
        self.wait_policy = wait_policy
        # 用量通知（A′2——记账单源：编排注入；None = 不通知）
        self._usage_sink = usage_sink
        self._step_pricing_provider = step_pricing_provider
        # 缓存保活观察者（2026-10-21 TTL/keepalive；产品装配注入；
        # None = 完全零行为——循环不感知 CacheKeeper）。
        self._cache_observer: Any = None
        # 用户通道注入文案表（D2 2026-10-16——快照拷贝：调用方后续改字典
        # 不影响本实例；空表 = 全走内置默认）
        self._inject_messages: dict = dict(inject_messages or {})
        self._last_finish_reason: str | None = None  # 最近一次 LLM 完成原因（截断感知透传）
        # OUT-000251：取消唯一凭据（无第二套 _cancelled 布尔状态）
        self._turn_token = TurnToken()
        self._parent_turn_token: TurnToken | None = None
        self._turn_txn: TurnTransaction | None = None
        self._run_guard = threading.Lock()
        # 串行化 cancel 与回合 token/txn 发布（首回合启动前取消不得丢失）
        self._turn_state_lock = threading.RLock()
        # M1.2：side-effect/process 工具生命周期 start 标记（call_uid→已启动）
        self._lifecycle_started: set[str] = set()
        # 估算 usage 提示（0.8.0——端点无实计时压缩判定暂停；每 loop 提示一次）
        self._estimated_usage_warned = False
        # 崩溃回收（2026-09-14）：未送达内容回收 + 重发（参数=内核接口——
        # 编排透传 / 产品 toml 可配；recycle_max_per_turn=0 = 禁用）
        self.recycle_enabled = True
        self.recycle_max_per_turn = DEFAULT_RECYCLE_MAX_PER_TURN
        # 回合终止原因（error-abort 与用户取消**语义分离**——None = 正常/取消）
        self.last_abort_reason: str | None = None
        # 最近一次 run_stream 的 in-memory 计时事实（T1/PLAN-000454）：
        # 每次回合开始替换为新对象；取消/异常保留已测得的真实部分；
        # 不落事件、不进模型消息、不跨 loop 复制（copy_from 默认 None）。
        self.last_timing: LoopTiming | None = None
        # confirm 审批状态（M1.2c：ticket/outcome 由 port 产生；生成器恢复时消费）
        self._confirm_ticket: Any = None
        self._confirm_outcome: Any = None
        self._confirm_error: str | None = None
        # 审批记住缓存（会话级——"同意+记住"只对**精确 args_hash** 生效）
        self._remember_cache: set[str] = set()
        self._pending_remember_key: str | None = None
        # 工具调用历史（doom loop 检测用）：[(tool_name, args_hash), ...]
        self._tool_history: list[tuple[str, str]] = []

    def update_messages(self, messages: dict | None) -> None:
        """运行期更新反馈消息（2026-08-19——6.3 待办落地——预设切换用）。

        反馈消息 = StreamEvent 输出文本（警告/通知——展示层事件）——不进
        system/context/messages——运行期更新零缓存影响（理论链：事件流
        文本非消息字节——内核设计综合评估 6.3 评估"可做（零缓存影响）"）。

        Args:
            messages: 覆盖字典（None/空 = 无操作——保持现状）
        """
        if messages:
            self._messages = {**DEFAULT_LOOP_MESSAGES, **messages}

    def _notify_usage(self, fr: "_RunFrame") -> None:
        """用量通知（A′2 2026-09-12——记账单源：每回合恰一次）。

        在**带 usage 的 done** 产出前调用（与旧消费方"done 携带 usage 才
        记账"语义一致）；无 usage / 已通知 / 未注入 sink → 跳过。
        sink 异常吞 + warn——记账问题绝不中断回合。
        """
        if self._usage_sink is None or fr.usage_notified:
            return
        if fr.total_usage is None:
            return
        fr.usage_notified = True
        try:
            self._usage_sink(fr.total_usage, fr.last_call_usage,
                             fr.turn_gen_elapsed, fr.step_usages)
        except Exception as exc:
            warnings.warn(
                f"[loop] usage sink 失败（本轮记账跳过——不阻断）: {exc}",
                RuntimeWarning)

    def _capture_step_pricing(self, fr: "_RunFrame", usage: Any) -> None:
        """为一次 step 捕获 opaque pricing 快照（与 step_usages 对齐）。"""
        snap = None
        provider = self._step_pricing_provider
        if provider is not None:
            try:
                snap = provider(copy.copy(usage))
            except Exception as exc:  # noqa: BLE001
                warnings.warn(
                    f"[loop] step pricing 快照失败（该 step 无 structured cost）: {exc}",
                    RuntimeWarning)
        fr.step_pricing.append(snap)
        fr.step_reported_cost.append(getattr(usage, "cost", None))

    def bind_context(self, context: ContextManager) -> None:
        """替换 loop 的 Context 并重绑压缩 UsageLedger provider（P1-4）。"""
        self.context = context
        if (self.compaction is not None
                and hasattr(self.compaction, "usage_provider")):
            self.compaction.usage_provider = getattr(
                context, "latest_request_usage", None)

    @classmethod
    def copy_from(cls, other: "AgentLoop", *, context: ContextManager,
                  tools: ToolRegistry, llm: Any = None, **overrides: Any) -> "AgentLoop":
        """从现有 loop 复制全部行为配置（resume 重建用——行为字段不丢失）。

        2026-08-05（P1-1 审计修复）：resume 重建曾只传 6 个参数——doom 阈值/
        结果截断/异步默认/wait_policy/警告提前量等回默认值——resume 前后
        行为漂移（如 CLI detach 变 wait_all——后台语义变化）。

        Args:
            other: 源 loop（行为配置复制源）
            context: 新上下文（resume 重建）
            tools: 新工具视图
            llm: LLM 客户端（None = 继承 other.llm）
            **overrides: 覆盖字段（如 max_turns）

        Returns:
            新 AgentLoop（行为配置与 other 一致）
        """
        # P1-1（0.43.1）：压缩策略必须**每 loop 独立**。共享实例会让
        # prefix_provider（bound method）继续持有旧 loop/context，跨会话
        # 摘要会读到旧前缀，并延长旧会话内存生命周期。
        compaction = None
        if other.compaction is not None:
            cloner = getattr(other.compaction, "clone", None)
            if cloner is None:
                raise TypeError(
                    "AgentLoop.copy_from 需要 compaction.clone()："
                    "压缩策略不得跨会话共享")
            compaction = cloner()
        kwargs = dict(
            max_turns=other.max_turns,
            max_parallel_tools=other.max_parallel_tools,
            hooks=list(other.hooks) if other.hooks else None,
            safety_checker=other.safety_checker,
            compaction=compaction,
            doom_loop_warn_threshold=other.doom_loop_warn_threshold,
            doom_loop_force_end_threshold=other.doom_loop_force_end_threshold,
            messages=dict(other._messages),
            capabilities=other.capabilities,
            result_truncate_limit=other._result_truncate_limit,
            max_turns_warn_ahead=other._max_turns_warn_ahead,
            turn_notice_every=other._turn_notice_every,
            default_async=other._default_async,
            background_runner=other.background_runner,
            wait_policy=other.wait_policy,
            # A′2：用量通知随行为配置复制（resume 后记账不丢）
            usage_sink=getattr(other, "_usage_sink", None),
            step_pricing_provider=getattr(other, "_step_pricing_provider", None),
            # D2：注入文案表随行为配置复制——否则 resume 重建/子代理克隆
            # 丢配置（拒绝文案静默退回内置默认）
            inject_messages=dict(getattr(other, "_inject_messages", None) or {}),
        )
        kwargs.update(overrides)  # 显式覆盖优先
        return cls(
            llm=llm if llm is not None else other.llm,
            context=context,
            tools=tools,
            **kwargs,
        )

    def _tool_lifecycle(self, phase: str, call: dict, grant: Any,
                        tool_def: Any, result: Any = None,
                        is_error: bool = False,
                        outcome: str | None = None,
                        attempt_status: str | None = None) -> None:
        """M1.2：工具生命周期事件（side-effect/process；纯读不写）。"""
        if tool_def is None or getattr(tool_def, "read_only", False):
            return
        from deeparche.core.call_grant import canonical_args_hash
        cid = str(call.get("id") or "")
        if phase == "start":
            self.context.append_control("sys_tool_start", {
                "session_id": self.context.session_id,
                "call_id": cid, "call_uid": grant.call_uid,
                "tool_name": call.get("name") or "",
                "args_hash": canonical_args_hash(
                    call.get("name") or "", call.get("arguments") or {}),
                "run_mode": ("process"
                             if str(getattr(tool_def, "run_mode", "inline"))
                             == "process" else "side_effect"),
                "attempt_id": cid,
                "side_effect": "possible",
                "grant": grant.call_uid,
            }, critical=True)
            self.context.ensure_action_barriers("tool_effect")
            self._lifecycle_started.add(grant.call_uid)
            return
        if grant.call_uid not in self._lifecycle_started:
            return
        self._lifecycle_started.discard(grant.call_uid)
        _provided = (outcome if outcome in
                     ("applied", "not_applied", "unknown") else None)
        if _provided is None and isinstance(result, dict):
            _candidate = result.get("outcome")
            if _candidate in ("applied", "not_applied", "unknown"):
                _provided = _candidate
        if attempt_status in ("completed", "failed", "cancelled",
                              "leaked", "unknown"):
            status, outcome = attempt_status, "unknown"
        elif not grant.active:
            if str(getattr(grant, "reason", "")) == "timeout":
                status, outcome = "unknown", "unknown"
            else:
                status, outcome = "cancelled", "unknown"
        elif is_error:
            status, outcome = "failed", _provided or "unknown"
        else:
            status, outcome = "completed", _provided or "applied"
        try:
            self.context.append_control("sys_tool_end", {
                "session_id": self.context.session_id,
                "call_id": cid, "call_uid": grant.call_uid,
                "tool_name": call.get("name") or "",
                "args_hash": canonical_args_hash(
                    call.get("name") or "", call.get("arguments") or {}),
                "attempt_id": cid,
                "status": status, "outcome": outcome,
                "side_effect": ("performed" if status == "completed"
                                else "possible"),
                "error_code": (
                    "TOOL_TIMEOUT" if status in ("timeout", "unknown") else
                    (result.get("error_code")
                     if isinstance(result, dict) else None)),
            }, critical=True)
        except Exception:
            pass

    def _write_tool_timing(self, call_id: str, tool_name: str,
                           duration_ms: int, read_only: bool) -> None:
        """写统一工具执行耗时（唯一 canonical；不按 read_only 跳过）。

        非 critical：先写本事件，再由紧随的 critical tool_result turn
        的 fsync 一并落盘（D2——不为每个工具额外 fsync）。
        """
        try:
            self.context.append_control("sys_tool_timing", {
                "call_id": str(call_id or ""),
                "tool_name": str(tool_name or ""),
                "duration_ms": int(duration_ms),
                "read_only": bool(read_only),
            }, critical=False)
        except Exception:  # noqa: BLE001 —— 展示/审计元数据不阻断回合
            pass

    def _emit_provider_error(self, *, exc: BaseException | None = None,
                             event: Any = None) -> None:
        """在 sys_turn_end 前 durable 分类 provider error（不进 messages）。"""
        extra = getattr(event, "extra", None) or {}
        provider = (getattr(self.llm, "active_provider", None)
                    or getattr(getattr(self.llm, "adapter", None),
                               "provider", "")
                    or getattr(self.llm, "provider", "")
                    or "")
        payload = classify_provider_error(
            exc=exc,
            status=extra.get("status"),
            code=extra.get("error_code"),
            message=(getattr(event, "delta", None) if event is not None
                     else str(exc or "")),
            provider=str(provider or ""),
            request_id=extra.get("request_id"),
        )
        try:
            self.context.append_provider_error(payload)
        except Exception as write_exc:  # noqa: BLE001 —— 写入失败 fail-closed
            self.context.mark_degraded(
                f"provider error durable write failed: {write_exc}")
            warnings.warn(
                f"[provider-error] durable 写入失败: {write_exc}",
                RuntimeWarning)

    def cancel(self, reason: str = "user") -> None:
        """取消当前回合：token 首因 + 撤销 active CallGrant。

        不等待取消回调/流关闭/worker 完成；重复 cancel 幂等（token 首因保持）。
        已完成/已终止回合不重开取消（避免终态已 completed 后误报 cancelled；
        fresh loop 仍可取消初始 token）。
        """
        with self._turn_state_lock:
            txn = self._turn_txn
            if txn is not None and txn.state != "running":
                return
            self._turn_token.cancel(reason)
        try:
            reg = getattr(self.tools, "grant_registry", None)
            if reg is not None:
                reg.revoke_all("cancelled")
        except Exception:  # noqa: BLE001 —— 撤销失败仍必须取消
            pass

    @property
    def is_cancelled(self) -> bool:
        """是否已被取消（token 唯一读入口；无第二套布尔状态）。"""
        with self._turn_state_lock:
            return self._turn_token.cancelled

    @property
    def turn_token(self) -> TurnToken:
        """当前回合 token（子代理绑定 parent；工具只读传播）。"""
        with self._turn_state_lock:
            return self._turn_token

    def bind_parent_turn_token(self, token: TurnToken | None) -> None:
        """绑定父回合 token（子代理 run_stream 创建 child token）。"""
        with self._turn_state_lock:
            self._parent_turn_token = token

    @property
    def result_truncate_limit(self) -> int:
        """工具结果截断阈值（字节数）。

        2026-08-15（四层审计 P1-1）：公开读接口——此前 orch/subagent.py
        以 getattr(loop, "_result_truncate_limit", DEFAULT_RESULT_TRUNCATE_CHARS)
        私有兜底读取
        （core 重命名即静默回退默认值——隐性耦合）。构造参数同名
        （__init__ result_truncate_limit）。
        """
        return self._result_truncate_limit

    def _approval_port(self) -> Any:
        """返回本 loop 的审批端口（显式注入优先；context 绑定作为 resume 兜底）。"""
        port = getattr(self, "approval", None)
        if port is not None:
            return port
        return getattr(self.context, "approval_port", None)

    def resolve_confirm(self, decision: str, *, decider: str = "user") -> None:
        """响应确认请求：由 port 写唯一终态，loop 只消费 outcome。

        `decision` 保留 approve/remember/deny/timeout/cancelled 原始语义；
        port 负责状态映射与幂等。没有 port 时不派发（fail-closed）。
        """
        ticket = self._confirm_ticket
        if ticket is None or self._confirm_outcome is not None:
            return
        port = self._approval_port()
        if port is None:
            self._confirm_error = "审批端口不可用（fail-closed）"
            return
        try:
            self._confirm_outcome = port.resolve(
                ticket, decision, decider=decider)
        except Exception as exc:  # noqa: BLE001
            self._confirm_error = str(exc)

    def _bind_compaction_prefix(self) -> None:
        """幂等绑定本 loop 的会话前缀 provider（P1-1 0.43.1）。

        新 loop（`/new`、`/sessions resume`、子代理）必须绑定自己的 context/tools；
        `CompactionPolicy.clone()` 不继承旧 prefix_provider。
        """
        if self.compaction is None:
            return
        if getattr(self.compaction, "prefix_provider", None) is None:
            self.compaction.prefix_provider = self._compaction_prefix

    def _compaction_prefix(self) -> dict:
        """会话**真前缀**（注入式压缩用——D1 2026-10-16）。

        返回**当前请求**会发出的 system+消息（`context.build_messages()`）
        与工具面（`tools.list_schemas()`）——摘要请求复用它们 ⇒ 前缀字节
        不变 ⇒ 供应商缓存命中（修 B1 的"隔离请求 ⇒ 缓存零命中"）。

        依据：deepseek-harness `summarizer.ts:25-31`（真前缀论证）
        + codex `compact.rs`（复用会话窗口，"preserve cache"）。

        2026-10-21：使用 `mark_sent=False` 只读快照——摘要读取前缀不得推进
        主上下文的事件投影/发送边界（否则压缩后的主请求可能丢失 persistent 注入）。
        """
        tool_schemas = self.tools.list_schemas()
        epoch = self.context.ensure_epoch(
            self.context.system_message, tool_schemas)
        view = self.context.build_request(epoch=epoch, mark_sent=False)
        return {"messages": view.messages, "tools": view.tools}

    def set_compaction_observer(self, observer: Any) -> None:
        """注入实际压缩尝试观察者（产品层 T5 接线点；None = 关闭）。

        观察者实现 `on_compaction_start(attempt)` /
        `on_compaction_end(attempt, result)`（core.compaction.CompactionAttempt/
        CompactionAttemptResult）。观察者异常被隔离，不改变压缩 fail-closed；
        resume/copy_from 不继承（同 prefix_provider——绑定具体 loop 的生命周期）。
        """
        if self.compaction is not None:
            self.compaction.attempt_observer = observer

    def _finalize_compaction_attempt(
            self, *, status: str, stage: str = "", error_code: str = "",
            context_changed: bool = False,
            summary_event_id: str | None = None,
            tail_count: int | None = None) -> None:
        """Loop finalize：apply/persist/projection 结束后统一发 end（T2/D1）。

        无未决 actual attempt（未触发/soft/结构性跳过）时由 policy no-op；
        finalize/观察者异常被隔离——但原压缩结果/异常必须原样保留。
        """
        finalize = getattr(
            self.compaction, "finalize_compaction_attempt", None)
        if not callable(finalize):
            return
        try:
            finalize(status=status, stage=stage, error_code=error_code,
                     context_changed=context_changed,
                     summary_event_id=summary_event_id,
                     tail_count=tail_count)
        except Exception as exc:  # noqa: BLE001 —— 通知不得改变压缩结果
            warnings.warn(
                f"[loop] compaction attempt finalize 失败（已隔离——"
                f"不影响压缩结果）: {type(exc).__name__}: {exc}",
                RuntimeWarning)

    def _compaction_attempt_error_code(self) -> str:
        """摘要阶段失败码（由 policy 在失败时写回未决 attempt）。"""
        attempt = getattr(self.compaction, "pending_attempt", None)
        return str(getattr(attempt, "summary_error", "") or "summary_error")

    @staticmethod
    def _compaction_failure_stage(exc: BaseException) -> tuple[str, str]:
        """apply_compaction 异常 → (真实 stage, 稳定 error_code)（T2）。

        阶段标签由 `ContextManager.apply_compaction` 在真实事务边界附加；
        未标注（写入前校验失败）= apply。未知标签按 apply 处理（fail-visible
        仍由环境降级/re-raise 保留，不伪造更细的阶段）。
        """
        stage = str(getattr(exc, "compaction_stage", "") or
                    COMPACTION_STAGE_APPLY)
        if stage not in (COMPACTION_STAGE_APPLY, COMPACTION_STAGE_PERSIST,
                         COMPACTION_STAGE_PROJECTION):
            stage = COMPACTION_STAGE_APPLY
        return stage, f"{stage}_error"

    def _hook_ctx(self, turn: int) -> HookContext:
        """创建钩子上下文。

        Args:
            turn: 当前轮次

        Returns:
            钩子上下文对象（P2：metadata 填充——此前闲置）
        """
        tools_count = 0
        try:
            tools_count = len(self.tools.list_all())
        except Exception as exc:
            # 2026-08-15（维护批次 D3）：工具列表读取失败属内核状态异常——
            # 排障盲区（此前静默吞掉）——warn 暴露（压缩估算仍可用 0）
            warnings.warn(f"[loop] 工具列表读取失败: {exc}", RuntimeWarning)
        return HookContext(turn=turn, metadata={
            "max_turns": self.max_turns,
            "model": getattr(getattr(self.llm, "adapter", None), "model", ""),
            "tools_count": tools_count,
        })

    def _check_doom_loop(self, tool_history: list[tuple[str, str]]) -> str | None:
        """检查重复工具调用（Doom loop）。返回 "warn" / "force_end" / None。

        设计原理（参考 legacy _check_doom_loop）：
        - 检测标准：最近 N 次调用与第一次完全相同（名称 + 参数哈希）
        - 连续相同达到 warn 阈值 → 警告（提示模型换方法）
        - 连续相同达到 force_end 阈值 → 强制结束（防无限循环）
        - 阈值为 0 时禁用对应检测

        Args:
            tool_history: 工具调用历史 [(tool_name, args_hash), ...]

        Returns:
            "warn" / "force_end" / None
        """
        # force 独立判定（2026-09-14：此前 warn 阈值 0 直接短路——force 永不
        # 触发，与"0=禁用对应检测"语义矛盾）
        _force = self.doom_loop_force_end_threshold
        if _force > 0 and len(tool_history) >= _force:
            recent_n = tool_history[-_force:]
            if all(t == recent_n[0] for t in recent_n):
                return "force_end"
        _warn = self.doom_loop_warn_threshold
        if _warn <= 0 or len(tool_history) < _warn:
            return None
        recent = tool_history[-_warn:]
        if not all(t == recent[0] for t in recent):
            return None
        return "warn"

    @staticmethod
    def _tool_call_signature(arguments: dict) -> str:
        """生成工具参数签名（用于 doom loop 检测）。

        设计原理：
        - 参数按键排序后哈希，保证相同参数产生相同签名
        - 与 legacy 实现一致（MD5 足够用于检测，非安全用途）

        Args:
            arguments: 工具参数

        Returns:
            参数签名哈希
        """
        import hashlib
        args_str = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        return hashlib.md5(args_str.encode()).hexdigest()

    def _check_safety(
        self,
        tool_name: str,
        arguments: dict | str | None = None,
        tool_def: Any | None = None,
    ) -> tuple[str, str]:
        """检查工具安全决策（2026-08-26 最终精简——编排回调接线）。

        设计原理：
        - 参数可以是字典或原始 JSON 字符串
        - 工具声明的资源映射（ToolDef.resource_args——参数 → fs/net/cmd 资源）
          构建资源列表——传给编排注入的 safety_checker（规则匹配 + 未命中策略）
        - 审批记住缓存先行（ask 回传 remember 后同类调用直接放行）
        - 返回 (decision, reason)："allow"/"deny" 终态；"ask" = 调用方 yield
          confirm_request——审批交互由 loop 事件协议承担（resolve_confirm 回传）

        Args:
            tool_name: 工具名称
            arguments: 工具参数（字典或 JSON 字符串）
            tool_def: 工具定义（resource_args 读取——None = 无）

        Returns:
            (决策, 原因) 元组——决策为 "allow" | "deny" | "ask"
        """
        checker = self.safety_checker
        if checker is None:
            # 最小语义（2026-08-26——默认无审批——直接调用内核工具都能转）
            return "allow", "no checker"
        try:
            # tool_def 缺省时从注册表取（直接调用方兼容）
            if tool_def is None and self.tools is not None:
                tool_def = self.tools.get(tool_name)
            args_dict = arguments
            # B1：参数解析单源（`core.types.parse_tool_arguments`）
            args_dict = parse_tool_arguments(arguments)
            from deeparche.core.permission import build_resources
            resources = build_resources(tool_def, args_dict) if tool_def is not None else []
            # 审批记住缓存（会话级——**精确 args_hash**；不是工具名宽匹配）
            from deeparche.core.call_grant import canonical_args_hash
            key = canonical_args_hash(tool_name, args_dict)
            if key in self._remember_cache:
                return "allow", "remembered"
            decision, reason = checker(tool_name, resources)
            if decision == "ask":
                self._pending_remember_key = key
            return decision, reason
        except Exception as exc:
            warnings.warn(f"[loop] 安全决策失败（拒绝执行——安全保守）: {exc}", RuntimeWarning)
            return "deny", f"安全决策失败: {exc}"

    # ------------------------------------------------------------------
    # run_stream 内部分段（2026-08-26 审计任务A——行为等价拆分）：
    # 原 645 行单生成器按 LLM 流消费 / 工具门控 / 执行分派 / 结果发布四段
    # 提取，经 `yield from` 组合——事件产出顺序逐字节保留（锚定：
    # tests/test_run_stream_anchor.py 9 场景快照）。
    # _RunFrame 承载跨段共享累积量——方案共识豁免点之二。
    # ------------------------------------------------------------------

    def _save_cancelled_partial(self, reasoning: str, content: str, fr):
        """取消中断时把本轮已产出的思考/文本入库（取消数据保存语义）。

        Returns: durable assistant 事件（无部分产物时 None——不伪造事件）。
        """
        parts = []
        if reasoning:
            parts.append(Part(type="reasoning", text=reasoning))
        if content:
            parts.append(Part(type="text", text=content))
        if parts:
            # usage 与 assistant 事件同生共死（B++；不再独立 set_last_usage）
            # TG1（PLAN-000423）：取消 partial 也持久化**已知** turn 累计生成
            # 耗时（当前未完成调用的生成段不猜——0 = 未记录）；与终态同一
            # durable 事实（Usage.elapsed），不新增第二状态源。
            if fr.total_usage is not None:
                fr.total_usage.elapsed = float(fr.turn_gen_elapsed)
            return self.context.add_assistant(
                Turn(role="assistant", parts=parts),
                usage=fr.total_usage, step_usages=fr.step_usages,
                step_pricing=fr.step_pricing,
                step_reported_cost=fr.step_reported_cost,
                context_window=getattr(self.compaction, "max_tokens", None))
        return None

    def _step_ready_events(self, assistant_event, fr, *,
                           turn_id: str | None):
        """assistant 事件 durable 后产出的 step_ready 通知（只引用，不算成本）。

        仅通知该事件 ``step_usages`` 中**尚未通知的新 step**（累计列表——
        按 ``announced_steps`` 去重，不跨事件重复）。没有新 step 的终态/
        取消 partial 不发通知：结束/取消由 ``done`` 表达，
        不复制既有 step（避免同一 logical step 以新 step_id 重复计 usage）；
        未收到 done usage 的 step 永不生成（不伪造 pending）。
        """
        if assistant_event is None:
            return
        event_id = str(getattr(assistant_event, "event_id", "") or "")
        total = len(fr.step_usages)
        start = int(fr.announced_steps)
        for idx in range(start, total):
            usage = fr.step_usages[idx]
            if usage is None:
                continue
            yield StreamEvent(
                type="step_ready",
                usage=usage,
                extra={
                    "step_id": f"{event_id}:{idx}",
                    "step_index": int(idx),
                    "assistant_event_id": event_id,
                    "turn_id": turn_id,
                },
            )
        if total > start:
            fr.announced_steps = total

    def _reclaim_after_rejection(self, *, extra: dict,
                                 error_text: str) -> dict | None:
        """回收未送达载荷并组装失败说明（返回 None = 无可回收内容）。

        仅"可判定未送达"的拒绝进入本路径（分类知识在 llm 层——extra）。
        说明含原因/端点反馈/观测请求体大小/行动建议；模型重发后即可据此
        改参数重试（如缩小图片）。回收只剥离媒体、只改写未送达区——缓存
        红线安全（见 ContextManager.reclaim_undelivered）。
        """
        detail = (error_text or "").strip().splitlines()
        detail = detail[0][:160] if detail else ""
        try:
            est_bytes = _estimate_request_bytes(self.context.turns)
        except Exception:
            est_bytes = 0
        note = self._messages["recycle_note"].format(
            reason=extra.get("error_code", "request_rejected"),
            detail=(detail or "端点拒绝了本次请求"),
            size_kb=max(1, est_bytes // 1024))
        report = self.context.reclaim_undelivered(note=note)
        if not report or int(report.get("media", 0)) <= 0:
            return None
        return report

    def _messages_digest(self, messages: list[dict]) -> str:
        """实际请求消息的 canonical digest（append-only 增量；结构事件全量）。

        输出仍是完整 messages 的哈希；只是把“前缀未变”的部分复用，避免
        3000 轮长跑里每次 O(N) 重新 JSON 全量。
        """
        version = self.context.event_version
        events = self.context.events
        state = self._digest_state
        full = state is None or len(messages) < int(state["count"])
        if not full and state["version"] != version:
            delta = events[int(state["event_count"]):]
            full = any(e.kind in _DIGEST_STRUCTURAL_KINDS for e in delta)
        if not full and state["version"] == version:
            return str(state["digest"])
        if full:
            hasher = hashlib.sha256()
            start = 0
        else:
            hasher = state["hasher"]
            start = int(state["count"])
        for msg in messages[start:]:
            hasher.update(_canonical(msg).encode("utf-8"))
            hasher.update(b"\n")
        digest = hasher.hexdigest()
        self._digest_state = {
            "version": version, "event_count": len(events),
            "count": len(messages), "hasher": hasher, "digest": digest,
        }
        return digest

    def _request_intent(self, messages, tool_schemas, step_index: int) -> dict:
        """写 `sys_request`（发送前 durable）并返回审计载荷。"""
        adapter = getattr(self.llm, "adapter", None)
        thinking = getattr(adapter, "thinking", None)
        sampling = getattr(adapter, "sampling", None)
        generation = {
            "model": str(getattr(adapter, "model", "") or ""),
            "protocol": str(getattr(adapter, "protocol", "") or ""),
            "thinking": _config_dict(thinking),
            "sampling": _config_dict(sampling),
            "max_output_tokens": getattr(adapter, "max_output_tokens", None),
        }
        tools = list(tool_schemas or [])
        prompt = str(self.context.system_message or "")
        messages_digest = self._messages_digest(messages)
        payload = {
            "call_id": f"req-{uuid.uuid4().hex[:16]}",
            "request_digest": _sha16({
                "messages_digest": messages_digest,
                "tools": tools,
                "generation": generation,
                "serializer_epoch": SERIALIZER_EPOCH,
                "epoch_id": self.context.epoch_id,
            }),
            "serializer_epoch": SERIALIZER_EPOCH,
            "prompt_hash": _sha16(prompt),
            "config_hash": _sha16(generation),
            "tools_digest": _sha16(tools),
            "model": generation["model"],
            "step_index": int(step_index),
            "message_count": len(messages),
            "tool_count": len(tools),
            "epoch_id": self.context.epoch_id,
        }
        self.context.append_control("sys_request", payload, critical=True)
        # barrier：compaction/prune（以及刚写入的 request）必须在发送前 durable。
        self.context.ensure_action_barriers("llm_call")
        return payload

    def _stream_consume_llm(self, messages, tool_schemas, ctx, fr,
                            reasoning=()):
        """思考段：单次 LLM 流式调用消费（原 run_stream 552-667 搬移）。

        Yields: 规范化透传事件；error 终止路径补发 done。
        Returns: RESULT_ABORT（整回合终止）/ RESULT_RECLAIM（回收重发）/
            None（正常继续）。
        """
        content_parts = []
        reasoning_parts = []
        #: 当前 assistant 响应的 reasoning blocks（文本 + 可选签名）
        reasoning_blocks: list[dict] = []
        reasoning_open = False
        tool_calls = []
        usage = None
        call_start = time.time()
        call_start_mono: float | None = None
        call_first_token: float | None = None
        if self._turn_token.cancelled:
            # 取消已成为独立中止条件：尚未发起请求则不再落请求意图/发请求
            # （如压缩摘要期间被取消）；仍按既有取消语义合成 done。
            _partial_event = self._save_cancelled_partial("", "", fr)
            _partial_turn_id = (
                str(getattr(_partial_event, "event_id", "") or "") or None
                if _partial_event is not None else None)
            yield from self._step_ready_events(
                _partial_event, fr, turn_id=_partial_turn_id)
            self._notify_usage(fr)
            yield StreamEvent(type="done", content=CANCELLED_MARKER,
                              usage=fr.total_usage,
                              extra={"last_call_usage": fr.last_call_usage,
                                     "turn_elapsed": fr.turn_gen_elapsed})
            return RESULT_ABORT
        # A（B++）：请求意图必须在发送前 durable；写失败 ⇒ 不发送。
        try:
            self._request_intent(messages, tool_schemas,
                                 len(fr.step_usages))
        except Exception as exc:  # noqa: BLE001
            self.last_abort_reason = "request_intent_failed"
            yield StreamEvent(
                type="error",
                delta=f"[sys_request] 请求意图落盘失败，已中止发送: {exc}")
            yield StreamEvent(
                type="done", content=CANCELLED_MARKER,
                extra={"abort_reason": self.last_abort_reason})
            return RESULT_ABORT
        _cache_obs = self._cache_observer
        if _cache_obs is not None:
            try:
                _cache_obs.on_request_start()
            except Exception:              # noqa: BLE001
                pass
        # 崩溃回收（2026-09-14）：本次调用是否已被服务端接受（首个非 error
        # 事件 = 已接受 → 送达边界推进；未接受则其载荷可回收重写）
        delivered_this_call = False
        try:
            stream_kwargs = {
                "messages": messages,
                "tools": tool_schemas if tool_schemas else None,
                "capabilities": self.capabilities,
            }
            if reasoning:
                try:
                    _params = inspect.signature(self.llm.stream).parameters
                    _accepts = ("reasoning" in _params
                                or any(p.kind == p.VAR_KEYWORD
                                       for p in _params.values()))
                except (TypeError, ValueError):
                    _accepts = False
                if _accepts:
                    stream_kwargs["reasoning"] = reasoning
            # T1：LLM 取消契约——显式声明 cancel_token 的实现直接接收取消源
            # （LLMClient/ProtocolAdapter/协议层主动 close SDK 流）；未声明的
            # 替身由 loop 侧取消竞态包装兜底（同样立即退出、不等下一事件）。
            _llm_cancel_aware = accepts_cancel_token(self.llm.stream)
            if _llm_cancel_aware:
                stream_kwargs["cancel_token"] = self._turn_token
            # T1（PLAN-000454）：generation 计时的起点 = 真正发起模型调用
            # （不含 sys_request 落盘/参数准备；单调时钟，不与 wall 混用）。
            call_start_mono = time.monotonic()
            _llm_stream = self.llm.stream(**stream_kwargs)
            _stream_iter = (
                _llm_stream if _llm_cancel_aware
                else iter_with_cancel(_llm_stream, self._turn_token,
                                      thread_name="turn-loop-llm"))
            try:
                for event in _stream_iter:
                    # 取消即时中断：每事件检查——取消后不再消费 LLM 流
                    if self._turn_token.cancelled:
                        break
                    # 送达边界推进（服务端开始响应 = 模型见过本次请求）
                    if event.type != "error" and not delivered_this_call:
                        delivered_this_call = True
                        self.context.mark_delivered()
                    if event.type == "text":
                        if call_first_token is None:
                            call_first_token = time.time()
                        content_parts.append(event.delta or "")
                        yield StreamEvent(type="text", delta=event.delta)
                    elif event.type in ("reasoning", "thinking"):
                        # 术语约束（ARCHITECTURE.md）：统一 "reasoning"；兼容 "thinking"
                        if call_first_token is None:
                            call_first_token = time.time()
                        if not reasoning_open:
                            reasoning_blocks.append({"text": "", "signature": None})
                            reasoning_open = True
                        delta = event.delta or ""
                        reasoning_blocks[-1]["text"] += delta
                        reasoning_parts.append(delta)
                        yield StreamEvent(type="reasoning", delta=event.delta)
                    elif event.type == "reasoning_signature":
                        if not reasoning_open:
                            reasoning_blocks.append({"text": "", "signature": None})
                        reasoning_blocks[-1]["signature"] = (
                            event.thinking_signature or None)
                        reasoning_open = False
                        yield StreamEvent(
                            type="reasoning_signature",
                            thinking_signature=event.thinking_signature)
                    elif event.type == "tool_call" and event.tool_call:
                        tool_calls.append(event.tool_call)
                        args = event.tool_call.get("arguments", {})
                        # B1：单源
                        args = parse_tool_arguments(args)
                        yield StreamEvent(
                            type="tool_call",
                            tool_call_id=ensure_tool_call_id(event.tool_call),
                            tool_name=event.tool_call.get("name", ""),
                            tool_arguments=args,
                        )
                    elif event.type == "done":
                        if event.usage:
                            # 2026-10-20 cost 展示 v2：每次 done = 一次 API 请求
                            # （跨协议单点——解析器不各写一遍；聚合由 Usage.add 求和）
                            if not getattr(event.usage, "calls", 0):
                                event.usage.calls = 1
                            # 多工具循环每次调用产 done——跨调用累计到 total_usage
                            if fr.total_usage:
                                fr.total_usage.add(event.usage)
                            else:
                                fr.total_usage = event.usage
                            usage = fr.total_usage
                            fr.turn_usage = usage  # 单轮别名——与原局部 usage 语义一致
                            # 最后一次调用的单次 usage（展示层 ctx 口径）
                            fr.last_call_usage = event.usage
                            # 缓存保活快照（2026-10-21）：只在成功 done 时记录
                            # 实际发送的 messages/tools + 本次 usage；copy 防止
                            # 后续 total_usage.add 就地污染。
                            if _cache_obs is not None:
                                _provider = (getattr(self.llm, "active_provider", None)
                                             or self.llm)
                                try:
                                    _cache_obs.on_request_success(
                                        messages, tool_schemas,
                                        copy.copy(event.usage),
                                        provider=_provider)
                                except Exception:  # noqa: BLE001
                                    pass
                            # 逐次 usage 留档（2026-10-11 多轨计费——sink 第 4 参）。
                            # **必须存快照**：首次 done 时 total_usage 直接**别名**
                            # event.usage，其后 add 就地累加会把该对象改掉——存引用
                            # 会让 steps[0] 被后续调用污染（逐次算价虚高）。
                            _step_usage = copy.copy(event.usage)
                            fr.step_usages.append(_step_usage)
                            self._capture_step_pricing(fr, _step_usage)
                            # T1（PLAN-000454）：本 step 的 generation duration
                            # （模型调用开始→done；单调时钟实测）。只有真实
                            # usage 的完成 step 才记录——step 身份继续复用
                            # step_usages 下标；未知/失败不伪造。
                            fr.timing.add_step(
                                len(fr.step_usages) - 1,
                                (_elapsed_ms(call_start_mono)
                                 if call_start_mono is not None else None))
                            # W2（批 W12 2026-09-24）：**逐步 usage 透传**——step 级
                            # 成本/审计的单源信号（内核只透传实报值——不做成本业务；
                            # 展示层可忽略：orch StreamSession 消费为 WAL cost 记录）
                            yield StreamEvent(type="usage", usage=event.usage)
                            # 本轮累计生成耗时（首 token→done；无输出回退整轮）
                            gen = (time.time() - call_first_token
                                   if call_first_token is not None
                                   else time.time() - call_start)
                            fr.turn_gen_elapsed += gen
                            # 压缩回写（0.8.0 单轨闭环——**仅真实实计**入决策链；
                            # 估算 usage（端点不返回流式 usage 的兜底值）只做展示：
                            # 首次遇到时可见提示一次——不猜测、不污染压缩判定）
                            if self.compaction is not None:
                                if event.usage.is_real():
                                    self.compaction.api_input = event.usage.input_tokens
                                    self.compaction.input_source = "live"
                                elif not self._estimated_usage_warned:
                                    self._estimated_usage_warned = True
                                    yield StreamEvent(
                                        type="warn",
                                        delta=("[压缩] 服务端未返回真实 usage"
                                               "（当前为客户端估算）——压缩判定暂停；"
                                               "该端点的上下文管理以厂商硬限为准"))
                        if event.finish_reason:
                            self._last_finish_reason = event.finish_reason
                    elif event.type == "error":
                        if _cache_obs is not None:
                            try:
                                _cache_obs.on_request_error()
                            except Exception:      # noqa: BLE001
                                pass
                        # LLM 流中断 error 事件：透传 + usage 并入 + 未完成标记
                        if getattr(event, "usage", None):
                            if fr.total_usage:
                                fr.total_usage.add(event.usage)
                            else:
                                fr.total_usage = event.usage
                            # 逐次留档（与 total_usage 同口径——对账一致；快照
                            # 拷贝，理由同 done 分支：total_usage 可能别名该对象）
                            _step_usage = copy.copy(event.usage)
                            fr.step_usages.append(_step_usage)
                            self._capture_step_pricing(fr, _step_usage)
                        extra = dict(getattr(event, "extra", None) or {})
                        # 413 历史清理（PLAN-000073）：只在供应商 413 后触发；
                        # 本地测量只判断清理是否产生字节进展；每用户回合固定一次。
                        # 优先于 reclaim：若历史清理让请求体明显变小，重试新 body；
                        # 否则保留现有 reclaim 路径（未送达载荷）再失败可见。
                        _cleanup_enabled = getattr(
                            self.context, "cleanup_on_413_enabled",
                            lambda: False)()
                        if (extra.get("payload_too_large")
                                and not fr.cleanup_413_attempted
                                and not delivered_this_call
                                and _cleanup_enabled):
                            fr.cleanup_413_attempted = True
                            try:
                                _before = measure_serialized_payload_bytes({
                                    "tools": list(tool_schemas or []),
                                    "messages": messages,
                                })
                                _plan = self.context.cleanup_plan_on_413(_before)
                            except Exception as exc:  # noqa: BLE001
                                _plan = None
                                warnings.warn(
                                    f"[cleanup] 413 历史清理计划失败"
                                    f"（回退 reclaim）: {exc}", RuntimeWarning)
                            if _plan is not None and _plan.targets:
                                if (_plan.after_bytes
                                        < _plan.before_bytes * MIN_RETRY_REDUCTION):
                                    try:
                                        self.context.apply_cleanup_plan(_plan)
                                    except Exception as exc:  # noqa: BLE001
                                        warnings.warn(
                                            f"[cleanup] 413 清理事件落盘失败"
                                            f"（不重试同一 body）: {exc}",
                                            RuntimeWarning)
                                    else:
                                        yield StreamEvent(
                                            type="warn",
                                            delta=(
                                                f"🧹 请求体过大：已清理 "
                                                f"{len(_plan.targets)} 处历史内容"
                                                f"（{_plan.before_bytes}→"
                                                f"{_plan.after_bytes} bytes），"
                                                "重试一次"
                                            ),
                                            extra={
                                                "cleanup": True,
                                                "op_id": _plan.op_id,
                                                "before_bytes": _plan.before_bytes,
                                                "after_bytes": _plan.after_bytes,
                                                "cache_cold": _plan.cache_cold,
                                                "targets": len(_plan.targets),
                                            })
                                        return RESULT_CLEANUP
                                else:
                                    yield StreamEvent(
                                        type="warn",
                                        delta=(
                                            f"🧹 历史清理不足以明显降低请求体"
                                            f"（{_plan.before_bytes}→"
                                            f"{_plan.after_bytes} bytes），未应用"
                                        ),
                                        extra={
                                            "cleanup": True,
                                            "before_bytes": _plan.before_bytes,
                                            "after_bytes": _plan.after_bytes,
                                            "cache_cold": False,
                                            "targets": len(_plan.targets),
                                        })
                        # 崩溃回收（2026-09-14）：**未送达**（无任何事件）且分类
                        # 可回收（端点拒绝/body 超限等）→ 剥离未送达载荷 + 追加
                        # 失败说明 → 重发（模型可改参数重试）；已送达的流中断
                        # 绝不回收（不可判定——保护模型已见内容）
                        if (self.recycle_enabled and self.recycle_max_per_turn > 0
                                and extra.get("reclaimable")
                                and not delivered_this_call
                                and fr.reclaim_count < self.recycle_max_per_turn):
                            report = self._reclaim_after_rejection(
                                extra=extra, error_text=str(event.delta or ""))
                            if report is not None:
                                for _cid, _content in report["rewrites"]:
                                    yield StreamEvent(
                                        type="tool_result_rewrite",
                                        tool_call_id=_cid, delta=_content)
                                fr.reclaim_count += 1
                                # 提示紧跟回收时点（就地输出——不累计到回合末）；
                                # 展示层按 display 模式决定详略（默认仅首次一行；
                                # compact 静默；verbose 详细——2026-09-15 用户定稿）
                                yield StreamEvent(
                                    type="warn",
                                    delta="⟲ 已回收未送达内容并重试",
                                    extra={"recycle": True,
                                           "attempt": fr.reclaim_count,
                                           "max": self.recycle_max_per_turn,
                                           "bytes": int(report["bytes"])})
                                try:
                                    self.context.append_session_state(
                                        "retrying", "recycle",
                                        self._turn_token.turn_id)
                                except Exception as state_exc:  # noqa: BLE001
                                    self.context.mark_degraded(
                                        "session state retrying write failed: "
                                        f"{state_exc}")
                                    self.last_abort_reason = "session_state_error"
                                    yield StreamEvent(
                                        type="error",
                                        delta="session state retrying write "
                                              f"failed: {state_exc}")
                                    yield StreamEvent(
                                        type="done", content=CANCELLED_MARKER,
                                        extra={"abort_reason":
                                               self.last_abort_reason})
                                    return RESULT_ABORT
                                return RESULT_RECLAIM
                        # 不可回收 / 无可剥离 / 熔断 → 既有错误路径（error + done）
                        # 终止原因（与用户取消语义分离——会话仍可继续）
                        if not delivered_this_call and extra.get("reclaimable"):
                            self.last_abort_reason = (
                                "recycle_exhausted"
                                if fr.reclaim_count >= self.recycle_max_per_turn
                                else ("recycle_disabled" if not self.recycle_enabled
                                      else "recycle_no_payload"))
                        else:
                            self.last_abort_reason = "llm_error"
                        # OUT-000254：provider error durable（先于 done/sys_turn_end）
                        self._emit_provider_error(event=event)
                        yield event
                        self._notify_usage(fr)
                        yield StreamEvent(
                            type="done", content=CANCELLED_MARKER,
                            usage=fr.total_usage,
                            extra={"last_call_usage": fr.last_call_usage,
                                   "turn_elapsed": fr.turn_gen_elapsed,
                                   "abort_reason": self.last_abort_reason})
                        return RESULT_ABORT
            finally:
                # T1：关闭消费侧迭代器（取消竞态包装的关闭由 helper 自己
                # 停止 reader 并安全关闭底层源；已取消的 adapter 生成器已
                # 返回，close 为无阻塞 no-op）。不 join reader 线程。
                close = getattr(_stream_iter, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception as close_exc:  # noqa: BLE001
                        warnings.warn(
                            f"[loop] llm stream close failed: "
                            f"{type(close_exc).__name__}: {close_exc}",
                            RuntimeWarning)
        except Exception as exc:
            if self._turn_token.cancelled:
                # 取消触发的流关闭/中断异常：归为取消（走下方取消收口分支），
                # 不写 provider error、不产 error 事件、不触发 hook fallback。
                pass
            else:
                if _cache_obs is not None:
                    try:
                        _cache_obs.on_request_error()
                    except Exception:          # noqa: BLE001
                        pass
                # Provider error 先 durable（即使 hook fallback 接管）
                self._emit_provider_error(exc=exc)
                # Hook：on_llm_error（fallback 可接管回复）
                fallback = None
                for hook in self.hooks:
                    try:
                        fallback = hook.on_llm_error(ctx, exc)
                        if fallback is not None:
                            break
                    except Exception:
                        pass
                if fallback is not None:
                    yield StreamEvent(type="text", delta=fallback)
                    yield StreamEvent(type="done", content=fallback)
                    return RESULT_ABORT
                # 异常路径与 error 事件路径一致——未完成不入库
                self.last_abort_reason = "llm_error"
                yield StreamEvent(type="error", delta=f"LLM error: {exc}\n{traceback.format_exc()}")
                self._notify_usage(fr)
                yield StreamEvent(type="done", content=CANCELLED_MARKER,
                                  usage=fr.total_usage,
                                  extra={"last_call_usage": fr.last_call_usage,
                                         "turn_elapsed": fr.turn_gen_elapsed,
                                         "abort_reason": self.last_abort_reason})
                return RESULT_ABORT

        # 取消即时中断后的合成完成（部分产物入库）
        if self._turn_token.cancelled:
            _partial_event = self._save_cancelled_partial(
                "".join(reasoning_parts), "".join(content_parts), fr)
            _partial_turn_id = (
                str(getattr(_partial_event, "event_id", "") or "") or None
                if _partial_event is not None else None)
            yield from self._step_ready_events(
                _partial_event, fr, turn_id=_partial_turn_id)
            self._notify_usage(fr)
            yield StreamEvent(type="done", content=CANCELLED_MARKER,
                              usage=fr.total_usage,
                              extra={"last_call_usage": fr.last_call_usage,
                                     "turn_elapsed": fr.turn_gen_elapsed})
            return RESULT_ABORT

        fr.content = "".join(content_parts)
        fr.reasoning = "".join(reasoning_parts)
        fr.reasoning_blocks = reasoning_blocks
        fr.tool_calls = tool_calls
        return None

    def _build_assistant_turn(self, reasoning: str, content: str,
                              tool_calls: list,
                              reasoning_blocks: list | None = None) -> Turn:
        """构建 assistant 轮次（原 run_stream 715-739 搬移——纯函数）。"""
        parts = []
        blocks = reasoning_blocks
        if blocks is None:
            if reasoning:
                parts.append(Part(type="reasoning", text=reasoning))
        else:
            for block in blocks:
                text = str(block.get("text") or "")
                sig = block.get("signature") or None
                if text or sig:
                    parts.append(Part(type="reasoning", text=text,
                                      thinking_signature=sig))
        if content:
            parts.append(Part(type="text", text=content))
        # 添加 tool_call 片段
        for tc in tool_calls:
            tc_id = ensure_tool_call_id(tc)
            args = tc.get("arguments", {})
            # B1：单源
            args = parse_tool_arguments(args)
            parts.append(Part(
                type="tool_call",
                tool_call_id=tc_id,
                tool_name=tc.get("name", ""),
                tool_arguments=args,
            ))
        return Turn(role="assistant", parts=parts)

    def _gate_parsed_calls(self, tool_calls, ctx, fr):
        """行动段前半：解析校验每个工具调用（hooks+安全策略+审批交互）

        （原 run_stream 743-830 搬移）。
        Yields: deny 的 tool_result(error) / ask 的 confirm_request /
                SkipToolExecution 旁路结果事件。
        Returns: RESULT_ABORT | None。放行集合写入 fr.parsed_calls。
        """
        parsed_calls = []
        for tc in tool_calls:
            name = tc.get("name", "")
            args_raw = tc.get("arguments", {})
            call_id = ensure_tool_call_id(tc)

            # 安全决策检查（编排 checker 回调——loop 只做 ask 事件协议）
            args_for_check = args_raw if isinstance(args_raw, str) else json.dumps(args_raw, ensure_ascii=False)
            _tool_def = self.tools.get(name) if self.tools else None
            decision, reason = self._check_safety(
                name, args_for_check, _tool_def)
            if decision == "deny":
                from deeparche.core.errors import PERMISSION_DENIED
                # C0（2026-08-26）：loop 自产文本去 "Error:" 前缀——
                # 失败态由 tool_status/error_code 结构化旁路承载；
                # 前缀契约仅为第三方工具返回字符串保留（C2 后降级回退）
                # D2（2026-10-16）：文案经 `[prompts].inject_messages.deny_safety`
                # 可覆盖（占位符 `{name}` / `{reason}`）；未配置 = 内置默认逐字节同
                result = inject_text(
                    self._inject_messages, "deny_safety",
                    "Tool '{name}' denied by safety policy ({reason})",
                ).format(name=name, reason=reason)
                call_id = ensure_tool_call_id(tc)
                self.context.add_tool_result(call_id, name, result)
                yield StreamEvent(type="tool_result", tool_call_id=call_id, tool_name=name,
                                  tool_result=result, tool_status="error",
                                  error_code=PERMISSION_DENIED)
                continue
            elif decision == "ask":
                # 审批交互：port 写 requested/terminal；loop 只消费 outcome。
                call_id = ensure_tool_call_id(tc)
                args_dict = parse_tool_arguments(args_raw)
                port = self._approval_port()
                if port is None:
                    from deeparche.core.errors import PERMISSION_DENIED
                    result = inject_text(
                        self._inject_messages, "deny_user",
                        "Tool '{name}' denied by user confirmation",
                    ).format(name=name)
                    self.context.add_tool_result(
                        call_id, name, result, error_code=PERMISSION_DENIED)
                    yield StreamEvent(
                        type="tool_result", tool_call_id=call_id, tool_name=name,
                        tool_result=result, tool_status="error",
                        error_code=PERMISSION_DENIED)
                    continue
                _approval_wait_started: float | None = None
                try:
                    ticket = port.request(
                        session_id=self.context.session_id, call_id=call_id,
                        tool_name=name, args=args_dict,
                        requester=self.approval_requester, reason=reason,
                        kind="tool")
                    # T1（PLAN-000454）：approval_wait 起点 = 审批请求已
                    # 建立（ticket 可见）；终点 = 决策 outcome 到达。
                    _approval_wait_started = time.monotonic()
                except Exception as exc:  # noqa: BLE001
                    from deeparche.core.errors import PERMISSION_DENIED
                    result = f"Error: 审批请求落盘失败，拒绝执行（{exc}）"
                    self.context.add_tool_result(
                        call_id, name, result, error_code=PERMISSION_DENIED)
                    yield StreamEvent(
                        type="tool_result", tool_call_id=call_id, tool_name=name,
                        tool_result=result, tool_status="error",
                        error_code=PERMISSION_DENIED)
                    continue
                self._confirm_ticket = ticket
                self._confirm_outcome = None
                self._confirm_error = None
                # T1：审批已建立、等待决策——取消/中断时保持 incomplete。
                fr.timing.mark_approval_pending()
                yield StreamEvent(
                    type="confirm_request",
                    tool_name=name,
                    tool_arguments=(args_for_check
                                    if isinstance(args_raw, str) else args_raw),
                    tool_call_id=call_id,
                    request_id=ticket.request_id,
                    args_hash=ticket.args_hash,
                    reason=reason,
                )
                outcome = self._confirm_outcome
                error = self._confirm_error
                self._confirm_ticket = None
                self._confirm_outcome = None
                self._confirm_error = None
                # T1：只在**真实决策**（outcome 到达且无错误）时记录等待；
                # 请求失败/无决策/中断 => unknown（不补 0、不估计）。
                if (_approval_wait_started is not None
                        and outcome is not None and not error):
                    fr.timing.add_approval_wait(
                        _elapsed_ms(_approval_wait_started))
                    fr.timing.mark_approval_resolved()
                if outcome is None or error:
                    from deeparche.core.errors import PERMISSION_DENIED
                    result = (f"Error: 审批决策落盘失败，拒绝执行"
                              f"（{error or 'no decision'}）")
                    self.context.add_tool_result(
                        call_id, name, result, error_code=PERMISSION_DENIED)
                    yield StreamEvent(
                        type="tool_result", tool_call_id=call_id, tool_name=name,
                        tool_result=result, tool_status="error",
                        error_code=PERMISSION_DENIED)
                    continue
                if outcome.status != APPROVAL_APPROVED:
                    from deeparche.core.errors import (
                        PERMISSION_DENIED, TOOL_CANCELLED)
                    code = (TOOL_CANCELLED
                            if outcome.status == APPROVAL_CANCELLED
                            else PERMISSION_DENIED)
                    result = inject_text(
                        self._inject_messages, "deny_user",
                        "Tool '{name}' denied by user confirmation",
                    ).format(name=name)
                    self.context.add_tool_result(
                        call_id, name, result, error_code=code)
                    yield StreamEvent(
                        type="tool_result", tool_call_id=call_id, tool_name=name,
                        tool_result=result, tool_status="error",
                        error_code=code)
                    continue
                if outcome.remembered:
                    # 记住（会话级缓存——精确 args_hash；本次也放行）
                    if self._pending_remember_key is not None:
                        self._remember_cache.add(self._pending_remember_key)
                        self._pending_remember_key = None

            # 解析参数
            # B1：单源（非 str 由函数原样返回）
            args = parse_tool_arguments(args_raw)

            # Hook：before_tool_call
            skip = False
            for hook in self.hooks:
                try:
                    modified = hook.before_tool_call(ctx, name, args)
                    if modified is not None:
                        name, args = modified
                except SkipToolExecution as exc:
                    result = exc.result
                    call_id = ensure_tool_call_id(tc)
                    self.context.add_tool_result(call_id, name, result)
                    yield StreamEvent(type="tool_result", tool_call_id=call_id, tool_name=name, tool_result=result, tool_status="ok")
                    skip = True
                    break
                except HookAbortRun as exc:
                    yield StreamEvent(type="error", delta=f"Aborted: {exc}")
                    self._notify_usage(fr)
                    yield StreamEvent(type="done", content=CANCELLED_MARKER,
                                       usage=fr.total_usage)
                    return RESULT_ABORT
            if skip:
                continue

            parsed_calls.append({
                "id": call_id,
                "name": name,
                "arguments": args,
            })
        fr.parsed_calls = parsed_calls
        return None

    def _check_doom_history(self, parsed_calls) -> str | None:
        """记录调用历史并检测 doom loop（原 833-847 判定部分搬移）。"""
        for c in parsed_calls:
            self._tool_history.append((c["name"], self._tool_call_signature(c["arguments"])))
        # 有界化：doom 检测只读窗口内条目；阈值为 0 时仍保留小窗口
        bound = max(self.doom_loop_warn_threshold,
                    self.doom_loop_force_end_threshold)
        if bound <= 0:
            bound = 50
        if len(self._tool_history) > bound:
            self._tool_history[:] = self._tool_history[-bound:]
        return self._check_doom_loop(self._tool_history)

    def _apply_media_gating(self, result: str, media_items: list):
        """媒体门控（主丢弃点——对齐 QwenPaw memory 层媒体剥离）。

        Returns: (result, media_parts)——不支持的媒体丢弃编码并追加路径提示。
        """
        media_parts = []
        if not media_items:
            return result, media_parts
        from deeparche.core.media import modality_of
        modalities = (self.capabilities or {}).get("modalities") or ("text",)
        path_hints: list[str] = []
        for m in media_items:
            if not isinstance(m, dict) or not (m.get("media_url") or m.get("media_base64")):
                continue
            modality = modality_of(m.get("mime_type"))
            if modality and modality in modalities:
                media_parts.append(Part(
                    type="media",
                    media_url=m.get("media_url"),
                    media_base64=m.get("media_base64"),
                    media_path=m.get("media_path"),
                    mime_type=m.get("mime_type"),
                ))
            elif m.get("media_path"):
                path_hints.append(m["media_path"])
            else:
                # M4：URL 媒体（无 media_path）静默丢弃——追加提示可知情
                path_hints.append(m.get("media_url") or "（内联媒体）")
        if path_hints:
            hint = ("（媒体文件: " + "、".join(path_hints)
                    + "——当前模型不支持媒体输入，可使用该路径调用 MCP/skills 或告知用户）")
            result = (result + "\n" + hint) if result else hint
        return result, media_parts

    def _dispatch_tool_execution(self, parsed_calls, ctx, fr):
        """执行分派（后台分类/并行执行/后台占位/配对不变量）（原 867-927）。"""
        # 构建 call_id → arguments 映射（供 after_tool_call hook 使用）
        args_by_id = {c["id"]: c["arguments"] for c in parsed_calls}
        fr.args_by_id = args_by_id

        # 异步执行判定：工具级显式 > 全局默认 > 内置同步
        bg_flags: dict[str, bool] = {}
        for c in parsed_calls:
            tool_def = self.tools.get(c["name"])
            flag = tool_def.background if tool_def is not None else None
            bg_flags[c["id"]] = flag if flag is not None else self._default_async

        # 分离：同步调用走线程池并行；后台调用 submit 立即返回
        sync_calls = [c for c in parsed_calls if not bg_flags.get(c["id"])]
        bg_calls = [c for c in parsed_calls if bg_flags.get(c["id"])]

        results: list[tuple[str, str, str, bool]] = []

        def _timing_sink(call_id: str, name: str, duration_ms: int,
                         read_only: bool) -> None:
            """同步/降级执行：记录展示耗时并写 sys_tool_timing（同源）。"""
            fr.tool_timings[call_id] = duration_ms
            self._write_tool_timing(call_id, name, duration_ms, read_only)

        if sync_calls:
            # 等待期 tick：父线程等待期间回调——子代理待决审批可弹窗
            tick_cb = None
            if self.background_runner is not None:
                tick_cb = self.background_runner.tick
            results.extend(self.tools.execute_parallel(
                sync_calls, self.max_parallel_tools, tick=tick_cb,
                cancel_check=lambda: self._turn_token.cancelled,
                lifecycle=self._tool_lifecycle,
                turn_token=self._turn_token.child(),
                timing=_timing_sink))
        for c in bg_calls:
            tool_def = self.tools.get(c["name"])
            if tool_def is None or self.background_runner is None:
                # 无后台能力 → 降级同步执行（行为一致，不丢任务）
                results.extend(self.tools.execute_parallel(
                    [c], 1, turn_token=self._turn_token.child(),
                    timing=_timing_sink))
                continue
            # F8/S2（2026-09-19）：声明式取消——工厂在 submit 时求值；返回
            # 槽作级联回调（取消/停滞超时）；执行期经 bind_cancel_slot 协作
            # 交换句柄（工具经 get_active_cancel_slot 取槽 bind 终止器）。
            # 未声明 = 行为与先前一致（无级联取消）。
            # M1.3a+：后台工具与同步工具共用所属 scope 的 grant registry。
            # M1.3b：同一 call 还绑定 lease；start/end 使用 M1.2 同一 schema。
            from deeparche.core.call_grant import CallGrantError
            from deeparche.core.tools import bind_call_grant
            try:
                _grant = self.tools.grant_registry.issue(
                    c["name"], c["arguments"])
                _lease = self.tools.lease_registry.create(
                    _grant,
                    timeout_s=getattr(self.tools, "lease_timeout_s", None))
            except Exception as exc:  # noqa: BLE001
                from deeparche.core.errors import TOOL_CANCELLED
                results.append((
                    c["id"], c["name"],
                    {"text": f"Error: 后台任务未启动（{exc}）",
                     "error_code": TOOL_CANCELLED}, True))
                continue
            try:
                self._tool_lifecycle("start", c, _grant, tool_def)
            except Exception as exc:  # noqa: BLE001
                from deeparche.core.errors import TOOL_CANCELLED
                _grant.revoke("start_failed")
                _lease.close("start_failed")
                results.append((
                    c["id"], c["name"],
                    {"text": f"Error: 后台任务未启动（{exc}）",
                     "error_code": TOOL_CANCELLED}, True))
                continue

            def _bg_end(task, _c=c, _g=_grant, _t=tool_def):
                err = task.status == "error"
                res = task.result if task.status == "done" else (
                    task.error or "")
                self._tool_lifecycle("end", _c, _g, _t, res, err,
                                     outcome=task.outcome)

            def _run_tool(_c=c, _t=tool_def, **_ignored):
                return self.tools.execute(
                    _c["name"], _c["arguments"],
                    timing=lambda ms: self._write_tool_timing(
                        _c["id"], _c["name"], ms,
                        bool(getattr(_t, "read_only", False))))

            task_fn = bind_call_grant(_run_tool, _grant, _lease)
            cancel_cb = None
            if tool_def.cancel_factory is not None:
                from deeparche.core.tools import bind_cancel_slot
                cancel_cb = tool_def.cancel_factory(dict(c["arguments"]))
                if cancel_cb is not None:
                    task_fn = bind_cancel_slot(task_fn, cancel_cb)
            try:
                task_id = self.background_runner.submit(
                    task_fn, c["arguments"], cancel_callback=cancel_cb,
                    grant=_grant, lease=_lease, on_done=_bg_end)
            except Exception as exc:  # noqa: BLE001
                from deeparche.core.errors import TOOL_CANCELLED
                _grant.revoke("submit_failed")
                _lease.close("submit_failed")
                self._tool_lifecycle("end", c, _grant, tool_def,
                                     str(exc), True)
                results.append((
                    c["id"], c["name"],
                    {"text": f"Error: 后台任务提交失败（{exc}）",
                     "error_code": TOOL_CANCELLED}, True))
                continue
            placeholder = (
                f'<background_task id="{task_id}">后台执行中——'
                f"完成后将自动注入结果，不要轮询或重复此任务</background_task>"
            )
            results.append((c["id"], c["name"], placeholder, False))

        # 不变量：tool_call ↔ tool_result 1:1 配对（悬挂调用 = 模型上下文失真）
        result_ids = {r[0] for r in results}
        parsed_ids = {c["id"] for c in parsed_calls}
        from deeparche.core.invariants import invariant
        invariant(
            result_ids == parsed_ids,
            f"tool_call↔tool_result 配对破裂：解析 {sorted(parsed_ids)}，"
            f"结果 {sorted(result_ids)}",
            package="loop",
        )
        return results

    def _emit_tool_results(self, results, args_by_id, ctx, fr):
        """结果发布（媒体拆分/截断/after hooks/门控全链）（原 929-1023）。"""
        for call_id, tool_name, result, is_error in results:
            # 媒体工具结果拆分（dict 结果支持 media/error_code 旁路——码不走模型字节）
            media_items: list[dict] = []
            error_code = None
            if isinstance(result, dict):
                media_items = list(result.get("media") or [])
                error_code = result.get("error_code")
                result = str(result.get("text", ""))

            # 截断过长的结果（阈值可配置——P0-7；单源 truncate_result）
            result = truncate_result(result, self._result_truncate_limit)

            # Hook：after_tool_call
            for hook in self.hooks:
                try:
                    modified = hook.after_tool_call(ctx, tool_name, args_by_id.get(call_id, {}), result)
                    if modified is not None:
                        result = modified
                except SkipToolExecution as exc:
                    result = exc.result
                except HookAbortRun as exc:
                    yield StreamEvent(type="error", delta=f"Aborted: {exc}")
                    self._notify_usage(fr)
                    yield StreamEvent(type="done", content=CANCELLED_MARKER,
                                      usage=fr.total_usage)
                    return RESULT_ABORT
                except Exception as exc:
                    # after_tool_call 抛异常时调用 on_tool_error
                    for error_hook in self.hooks:
                        try:
                            fallback = error_hook.on_tool_error(ctx, tool_name, args_by_id.get(call_id, {}), exc)
                            if fallback is not None:
                                result = fallback
                                break
                        except Exception:
                            pass

            # 媒体门控（主丢弃点）
            result, media_parts = self._apply_media_gating(result, media_items)

            # M9：错误状态判定——执行异常才算 error；"Error:" 前缀是内容不是状态
            status = "ok" if not is_error else "error"
            # 无更具体码的执行异常兜底 TOOL_CRASH
            if is_error and not error_code:
                from deeparche.core.errors import TOOL_CRASH
                error_code = TOOL_CRASH
            # P4 复核：错误码随事件持久化（旁路字段——不进模型字节；
            # UI/审计投影回填，见 orch/session._ui_messages_from_events）
            self.context.add_tool_result(call_id, tool_name, result,
                                         media_parts=media_parts or None,
                                         error_code=error_code)
            yield StreamEvent(
                type="tool_result",
                tool_call_id=call_id,
                tool_name=tool_name,
                tool_result=result,
                tool_status=status,
                error_code=error_code,
                duration_ms=fr.tool_timings.pop(call_id, None),
            )
        return None
    def set_cache_observer(self, observer: Any) -> None:
        """注入缓存保活观察者（产品层；None = 关闭）。"""
        self._cache_observer = observer

    def run_stream(self, user_input: str, media_parts: list[Part] | None = None) -> Generator[StreamEvent, None, None]:
        """回合入口：同一实例不可重入（fail-fast；orch 负责排队）。"""
        if not self._run_guard.acquire(blocking=False):
            raise TurnBusyError("AgentLoop 已有 active run（不可重入）")
        try:
            yield from self._run_stream_body(user_input, media_parts)
        finally:
            self._run_guard.release()

    def _run_stream_body(self, user_input: str, media_parts: list[Part] | None = None) -> Generator[StreamEvent, None, None]:
        """回合外壳：维护 CacheKeeper 的 busy 边界（内部实现见 _run_stream_impl）。"""
        observer = self._cache_observer
        if observer is not None:
            try:
                observer.on_turn_start()
            except Exception:              # noqa: BLE001 —— 保活不得影响主流程
                pass
        with self._turn_state_lock:
            parent_token = self._parent_turn_token
            token = parent_token.child() if parent_token is not None else TurnToken()
            # 首回合尚未启动时对 loop 的取消由初始 token 承载：发布新 token
            # 前继承该取消（仅首回合；已终止/已完成回合不污染后续回合）。
            if self._turn_txn is None and self._turn_token.cancelled:
                token.cancel(self._turn_token.reason or "user")
            token.turn_id = f"turn-{uuid.uuid4().hex[:12]}"
            self._turn_token = token
            # T1：每个用户回合一份新的计时事实（取消/异常保留已测得部分——
            # 不残留上一回合、不用 0/占位伪造未知）。
            self.last_timing = LoopTiming()
            txn = TurnTransaction(token.turn_id, token, self.context)
            self._turn_txn = txn
        try:
            for ev in self._run_stream_impl(user_input, media_parts):
                if ev.type == "done":
                    # S2（OUT-000252）：done 是业务终态——先显式落终态，
                    # 再让消费者看到 done；之后 break/GeneratorExit 不再改判。
                    with self._turn_state_lock:
                        if txn.state == "running":
                            if token.cancelled:
                                txn.cancel(token.reason or "user")
                            elif self.last_abort_reason:
                                txn.fail(str(self.last_abort_reason))
                            elif ev.content == CANCELLED_MARKER:
                                txn.fail("aborted")
                            else:
                                txn.complete("completed")
                    txn.finish()
                yield ev
        finally:
            # S3：只处理仍 running 的未决终态；terminal 不可逆。
            import sys as _sys

            _exc_type = _sys.exc_info()[0]
            with self._turn_state_lock:
                if txn.state == "running":
                    if token.cancelled:
                        txn.cancel(token.reason or "user")
                    elif _exc_type is GeneratorExit:
                        txn.consumer_close()
                    elif _exc_type is not None:
                        txn.fail("error")
                    else:
                        txn.fail("unknown-exit")
            try:
                txn.finish()
            except Exception as exc:  # noqa: BLE001 —— 收口失败不掩盖原异常
                warnings.warn(
                    f"[tool-pairing] 终止收口失败: {exc}", RuntimeWarning)
            if observer is not None:
                try:
                    observer.on_turn_end()
                except Exception:          # noqa: BLE001
                    pass

    def _run_stream_impl(self, user_input: str, media_parts: list[Part] | None = None) -> Generator[StreamEvent, None, None]:
        """运行 Agent，实时生成流式事件。显示层订阅此生成器。

        设计原理：
        - 使用生成器模式实现流式输出；Think-Act-Observe 循环
        - 钩子系统提供可观测性与控制流；安全策略检查工具权限
        - 支持并行工具执行与上下文压缩

        执行流程：
        1. 添加用户输入到上下文
        2. 循环执行（最大轮次限制）：
           - 检查取消状态 → 轮次警告 → 压缩检查（事件成对）
           - 调用 LLM（_stream_consume_llm 分段——before_llm_call hook 在前）
           - 工具解析/安全决策/审批（_gate_parsed_calls）
           - doom 检测（_check_doom_history）→ 执行分派（_dispatch_tool_execution）
             → 结果发布（_emit_tool_results）
           - 无工具调用 → 后台等待/wait_all 注入 → done 收敛
        3. H4：最大轮次自然耗尽时显式 done(max_turns_reached)

        Args:
            user_input: 用户输入
            media_parts: 媒体 Part 列表（多模态附件，可选）

        Yields:
            StreamEvent：流式事件（reasoning/text/tool_call/tool_result/
            compaction/done/error）

        注意事项：
        - 显示层订阅此生成器以实时显示输出
        - 钩子系统可以控制执行流程；安全策略检查工具权限
        - 最大轮次限制防止无限循环
        - （2026-08-26 任务A）分段实现见上方方法组——本方法是薄壳调度；
          行为等价由 tests/test_run_stream_anchor.py 锚定
        """
        # M1.3a+：每回合恢复 grant registry 接受态（取消后不跨回合复活）。
        _grants = getattr(self.tools, "grant_registry", None)
        if _grants is not None:
            _grants.begin_turn()
        token = self._turn_token
        if token.cancelled:
            # 父回合已取消：不得启动新的 LLM/工具副作用
            yield StreamEvent(type="done", content=CANCELLED_MARKER)
            return
        try:
            self.context.append_session_state(
                "busy", "turn_start", token.turn_id)
        except Exception as state_exc:  # noqa: BLE001 —— 状态写失败 fail-closed
            self.context.mark_degraded(
                f"session state busy write failed: {state_exc}")
            self.last_abort_reason = "session_state_error"
            yield StreamEvent(
                type="error",
                delta=f"session state busy write failed: {state_exc}")
            yield StreamEvent(
                type="done", content=CANCELLED_MARKER,
                extra={"abort_reason": self.last_abort_reason})
            return
        self.context.add_user(user_input, media_parts)
        self.context.begin_turn(token.turn_id)

        # 回合边界自动清理（older_than_turns；默认 off）——只清当前用户回合
        # 之前、超过 N 个完整回合的历史媒体/工具结果。规则以事件持久化；
        # 清理只作用于请求投影（EventLog 原文保留）。
        _maybe_cleanup = getattr(
            self.context, "maybe_auto_cleanup_older_than_turns", None)
        _cleanup_plan = None
        if callable(_maybe_cleanup):
            try:
                _cleanup_plan = _maybe_cleanup()
            except Exception as exc:  # noqa: BLE001 —— 清理失败不阻断正常回合
                _cleanup_plan = None
                warnings.warn(
                    f"[cleanup] 回合边界自动清理失败（不影响本轮）: {exc}",
                    RuntimeWarning)
            if _cleanup_plan is not None and getattr(
                    _cleanup_plan, "targets", None):
                yield StreamEvent(
                    type="warn",
                    delta=(
                        f"🧹 已清理 {len(_cleanup_plan.targets)} 处历史内容"
                        f"（请求体 {_cleanup_plan.before_bytes}→"
                        f"{_cleanup_plan.after_bytes} bytes；"
                        "历史前缀缓存将失效）"
                    ),
                    extra={
                        "cleanup": True,
                        "op_id": _cleanup_plan.op_id,
                        "before_bytes": _cleanup_plan.before_bytes,
                        "after_bytes": _cleanup_plan.after_bytes,
                        "cache_cold": _cleanup_plan.cache_cold,
                        "targets": len(_cleanup_plan.targets),
                    },
                )

        # 跨 LLM 调用累积容器（多轮工具循环）——_RunFrame 单载体
        timing = self.last_timing
        if timing is None:
            timing = LoopTiming()
            self.last_timing = timing
        fr = _RunFrame(timing=timing)
        self.last_abort_reason = None  # 回合终止原因（崩溃回收语义分离）

        for turn in count():
            # 上限模式：达到上限 → 显式 done（H4 原位置迁移至此——
            # 对照 smolagents AgentMaxIterationsError；0/负数 = 不限制）
            if self.max_turns > 0 and turn >= self.max_turns:
                self._notify_usage(fr)
                yield StreamEvent(
                    type="done",
                    content=self._messages["max_turns_reached"].format(
                        max_turns=self.max_turns),
                    usage=fr.total_usage,
                )
                return

            if self._turn_token.cancelled:
                self._notify_usage(fr)
                yield StreamEvent(type="done", content=CANCELLED_MARKER,
                                  usage=fr.total_usage)
                return

            # 轮次警告（提前量可配置——P0-7；仅上限模式）
            # B2 2026-09-12（事件分级）：非致命提醒走 "warn"（此前混入
            # error——消费方无法区分警告与错误）
            if (self.max_turns > 0
                    and turn == self.max_turns - self._max_turns_warn_ahead):
                yield StreamEvent(
                    type="warn",
                    delta=self._messages["max_turns_warning"].format(max_turns=self.max_turns)
                )

            # 无上限进度提示（路线 A——可见性不打断；0=关闭；仅不限模式）
            if (self.max_turns <= 0 and self._turn_notice_every > 0
                    and turn > 0 and turn % self._turn_notice_every == 0):
                yield StreamEvent(
                    type="warn",
                    delta=self._messages["turns_progress"].format(turn=turn))

            # 上下文压缩（调用 LLM 前检查）
            # C1 压缩事件成对 yield——无论是否触发（未触发瞬间无感知）；不落消息字节
            # T2（PLAN-000454）：check 脉冲（下面两个 StreamEvent）不是 actual
            # attempt；actual start/summary 事实由 policy 经 observer 发出，end
            # 必须在本 Loop 完成 apply_compaction（sys_compaction durable +
            # evict + projection）后 finalize——不得提前 success。
            if self.compaction and hasattr(self.context, 'turns'):
                # D1 注入式压缩（2026-10-16）：把**会话真前缀**提供给压缩
                # 策略（幂等——每次压缩前确保已绑定；policy 可能被替换）。
                self._bind_compaction_prefix()
                yield StreamEvent(type="compaction", delta="start")
                # P0-4：首次跨过软阈值 ⇒ 可见提示（消费 `soft_exceeded`）
                _soft_before = getattr(self.compaction, "soft_exceeded", False)
                _stuck_before = getattr(self.compaction, "stuck_reason", "")
                try:
                    compacted = self.compaction.maybe_compact(self.context.turns)
                except BaseException:
                    # 摘要阶段异常/中断：先 finalize 再原样抛出——不得悬挂 start。
                    self._finalize_compaction_attempt(
                        status="failed", stage=COMPACTION_STAGE_SUMMARY,
                        error_code=self._compaction_attempt_error_code())
                    raise
                try:
                    if (not _soft_before
                            and getattr(self.compaction, "soft_exceeded", False)):
                        _mx = getattr(self.compaction, "max_tokens", 0) or 0
                        _api = getattr(self.compaction, "api_input", None) or 0
                        _sr = getattr(self.compaction, "soft_ratio", 0.0) or 0.0
                        _pct = int(_api * 100 / _mx) if _mx > 0 else 0
                        yield StreamEvent(
                            type="warn",
                            delta=self._messages[
                                "compaction_soft_notice"].format(
                                    percent=_pct, soft=int(_sr * 100)))
                    # 结构性放弃告警（2026-10-18）：实计**已越 hard** 却压不动
                    # （`nothing_older` / `nothing_foldable` / `below_economy`）——
                    # 此前**完全静默** ⇒ "压缩永久失效"无人察觉（实测 40 轮长跑
                    # ctx 涨到 194.3K/262.1K、0 次压缩）。原因**变化时**上报一次
                    # （同一原因不重复刷屏；回落/成功即清空 ⇒ 再越阈会再报）。
                    # 事件流——不进消息字节 ⇒ 缓存零影响。
                    _stuck_now = getattr(self.compaction, "stuck_reason", "")
                    if _stuck_now and _stuck_now != _stuck_before:
                        yield StreamEvent(
                            type="warn",
                            delta=self._messages[
                                "compaction_stuck_notice"].format(
                                    reason=COMPACT_SKIP_TEXT.get(
                                        _stuck_now, _stuck_now)))
                    # CMP-2A：摘要/来源/序号全部来自 typed `last_compaction`
                    # （成功压缩才读取——未触发时不得复用上一次的旧摘要）。
                    _lc = (getattr(self.compaction, "last_compaction", None) or {}
                           if compacted is not None else {})
                    # 压缩元信息（**视图锚点** 2026-10-19）：`tail_count` = 逐字保留
                    # 的 recent 条数——消费方以"标记自身位置 + 本回数"装配视图
                    # （typed CompactionEvent 的 event_id 锚点）。不再有 `tail_start` /
                    # `view_len`（视图坐标与消息流坐标不同基准——已删）。
                    _extra: dict = {"summary": _lc.get("summary"),
                                    "source": _lc.get("source", "unknown"),
                                    "index": _lc.get("index", 0),
                                    "schema_status": _lc.get(
                                        "schema_status", ""),
                                    "tail_count": _lc.get("tail_count", 0),
                                    "pinned_msgs": _lc.get("pinned_msgs", []),
                                    "max_tokens": int(getattr(
                                        self.compaction, "max_tokens", 0) or 0),
                                    "api_input": getattr(
                                        self.compaction, "api_input", None),
                                    "input_source": getattr(
                                        self.compaction, "input_source", "none")}
                    yield StreamEvent(
                        type="compaction", delta="end", extra=_extra)
                    if compacted is not None:
                        # D1：apply/persist/evict/projection 的事务边界在 Loop——
                        # 只有全部成功才 succeeded；失败按真实 stage 进 end 后原样抛出
                        # （fail-closed/异常类型不变）。
                        try:
                            _summary_event_id = self.context.apply_compaction(_lc)
                        except BaseException as exc:
                            _stage, _error_code = (
                                self._compaction_failure_stage(exc))
                            _event_id = getattr(
                                exc, "compaction_event_id", None)
                            self._finalize_compaction_attempt(
                                status="failed", stage=_stage,
                                error_code=_error_code,
                                context_changed=bool(_event_id),
                                summary_event_id=(str(_event_id)
                                                  if _event_id else None))
                            raise
                        self._finalize_compaction_attempt(
                            status="succeeded", context_changed=True,
                            summary_event_id=(str(_summary_event_id)
                                              if _summary_event_id else None),
                            tail_count=int(_lc.get("tail_count") or 0))
                        # PLAN-000466：压缩成功 ⇒ 旧 api_input/阈值临时状态
                        # 失效；下一次自动判定只接受新窗口之后的真实 usage
                        # （失败路径不 reset——不得伪造成功）。
                        _reset_compaction = getattr(
                            self.compaction, "reset_after_compaction", None)
                        if callable(_reset_compaction):
                            _reset_compaction()
                    else:
                        # 实际摘要已开始但未产出压缩结果（summary 失败）——
                        # 无未决 attempt 时 policy no-op（结构性跳过不得伪造 end）。
                        self._finalize_compaction_attempt(
                            status="failed", stage=COMPACTION_STAGE_SUMMARY,
                            error_code=self._compaction_attempt_error_code())
                finally:
                    # 消费方在 start/end 之间关闭/中断（GeneratorExit）且未走
                    # 上述 finalize ⇒ 按 cancelled 收口，不得留下悬挂 start；
                    # context_changed=false（apply 未发生）。
                    if getattr(
                            self.compaction, "pending_attempt", None) is not None:
                        self._finalize_compaction_attempt(
                            status="cancelled")

            # 思考：流式调用 LLM（分段一）——R1：system/tools/messages 同源
            tool_schemas = self.tools.list_schemas()
            epoch = self.context.ensure_epoch(
                self.context.system_message, tool_schemas)
            view = self.context.build_request(epoch=epoch)
            messages = view.messages
            reasoning_attachments = view.reasoning
            tool_schemas = view.tools
            ctx = self._hook_ctx(turn)

            # Hook：before_llm_call
            for hook in self.hooks:
                try:
                    modified = hook.before_llm_call(ctx, messages)
                    if modified is not None:
                        messages = modified
                except SkipLLMCall as exc:
                    yield StreamEvent(type="text", delta=exc.content)
                    yield StreamEvent(type="done", content=exc.content)
                    return
                except HookAbortRun as exc:
                    yield StreamEvent(type="error", delta=f"Aborted: {exc}")
                    self._notify_usage(fr)
                    yield StreamEvent(type="done", content=CANCELLED_MARKER,
                                      usage=fr.total_usage)
                    return

            fr.begin_turn()
            _llm_outcome = yield from self._stream_consume_llm(
                messages, tool_schemas, ctx, fr,
                reasoning=reasoning_attachments)
            if _llm_outcome == RESULT_ABORT:
                return
            if _llm_outcome in (RESULT_RECLAIM, RESULT_CLEANUP):
                # 崩溃回收（未送达载荷）或 413 历史清理后，重建请求重发一次
                continue
            content = fr.content
            reasoning = fr.reasoning
            tool_calls = fr.tool_calls

            # Hook：after_llm_call
            for hook in self.hooks:
                try:
                    modified = hook.after_llm_call(ctx, messages, content)
                    if modified is not None:
                        content = modified
                except SkipLLMCall as exc:
                    content = exc.content
                except HookAbortRun as exc:
                    yield StreamEvent(type="error", delta=f"Aborted: {exc}")
                    self._notify_usage(fr)
                    yield StreamEvent(type="done", content=CANCELLED_MARKER,
                                      usage=fr.total_usage)
                    return

            # 构建 assistant 轮次并入库（分段二·纯函数）
            assistant_turn = self._build_assistant_turn(
                reasoning, content, tool_calls, fr.reasoning_blocks)
            # 中间 assistant（带 tool_calls）挂**单次** usage；终态挂本轮累计，
            # 使每条 assistant 事件都可独立解释，终态仍等于 turn 总账。
            # TG1（PLAN-000423）：仅终态持久化 turn 级生成耗时（累计生成
            # 阶段——排除工具等待；不是最后一步、不是 step 相加）。
            if not tool_calls and fr.total_usage is not None:
                fr.total_usage.elapsed = float(fr.turn_gen_elapsed)
            _usage = (fr.last_call_usage if tool_calls
                      else fr.total_usage)
            _assistant_event = self.context.add_assistant(
                assistant_turn, usage=_usage, step_usages=fr.step_usages,
                step_pricing=fr.step_pricing,
                step_reported_cost=fr.step_reported_cost,
                context_window=getattr(self.compaction, "max_tokens", None))
            # G1-G3（2026-12-13）：assistant 事件 durable 后发 step_ready
            # ——只引用 event_id/step_index + 单次 usage，不在 core 算成本。
            # 中间 tool_calls 轮的 turn_id=None；终态轮 turn_id=本事件 id。
            # 只发**新 step**：无新 step 的终态不发（结束由 done 表达）。
            _step_turn_id = None
            if not tool_calls:
                _step_turn_id = str(
                    getattr(_assistant_event, "event_id", "") or "") or None
            yield from self._step_ready_events(
                _assistant_event, fr, turn_id=_step_turn_id)

            # 行动：执行工具
            if tool_calls:
                # 解析校验 + 安全决策 + 审批交互（分段三）
                if (yield from self._gate_parsed_calls(tool_calls, ctx, fr)):
                    return

                if fr.parsed_calls:
                    # Doom loop：连续相同调用防护（force 合成结果保证配对完整）
                    doom_action = self._check_doom_history(fr.parsed_calls)
                    if doom_action == "force_end":
                        last_name = self._tool_history[-1][0]
                        result_msg = self._messages["doom_loop_force"].format(
                            name=last_name, count=self.doom_loop_force_end_threshold,
                        )
                        for c in fr.parsed_calls:
                            self.context.add_tool_result(c["id"], c["name"], result_msg)
                            yield StreamEvent(type="tool_result", tool_call_id=c["id"],
                                              tool_name=c["name"], tool_result=result_msg, tool_status="error")
                        yield StreamEvent(type="text", delta=self._messages["doom_loop_stopped"])
                        self._notify_usage(fr)
                        yield StreamEvent(type="done", content=result_msg, usage=fr.turn_usage)
                        return
                    elif doom_action == "warn":
                        yield StreamEvent(type="text", delta=self._messages["doom_loop_warning"].format(
                            name=self._tool_history[-1][0],
                            count=self.doom_loop_warn_threshold,
                            limit=self.doom_loop_force_end_threshold,
                        ))

                    # 执行分派（分段四·并发/后台/不变量）
                    results = self._dispatch_tool_execution(fr.parsed_calls, ctx, fr)

                    # 结果发布（分段五·媒体/hooks/截断/门控全链）
                    if (yield from self._emit_tool_results(results, fr.args_by_id, ctx, fr)):
                        return
                    # R4：工具批次完全结束后才允许 notice 落事件
                    self.context.flush_pending_notices()

                # 继续循环，进入下一轮 LLM 调用（全部被拒/跳过时同样继续——
                # 给模型纠错机会，对齐 smolagents 语义）
                continue
            else:
                # 后台任务等待语义：wait_all 默认等待注入 / detach 直接完成
                if self.background_runner is not None and \
                        self.wait_policy == "wait_all":
                    completed = self.background_runner.wait_all(
                        cancel_check=lambda: self._turn_token.cancelled)
                    if completed:
                        # 结果注入（尾部追加——缓存安全：已发送历史零触碰）后
                        # continue 让模型收敛
                        self.context.inject("\n".join(completed))
                        continue
                    # 等待被取消：正常结束（[Cancelled] 由取消分支处理）
                # 无工具调用，完成（usage 已随 assistant 事件内聚）
                self._notify_usage(fr)
                yield StreamEvent(type="done", content=content, usage=fr.turn_usage,
                                  finish_reason=self._last_finish_reason,
                                  extra={"last_call_usage": fr.last_call_usage,
                                         "turn_elapsed": fr.turn_gen_elapsed})
                return

    def run(self, user_input: str) -> str:
        """非流式运行方法——返回最终结果字符串。

        设计原理：
        - 便捷方法，封装 run_stream() 用于简单嵌入场景
        - 收集所有流式事件，返回最终结果
        - 适用于不需要实时更新的场景

        使用场景：
        - 简单嵌入场景（第三方/脚本）
        - 不需要实时更新的场景
        - 测试和调试

        Args:
            user_input: 用户输入消息

        Returns:
            最终响应文本或错误消息

        注意事项：
        - 对于完整控制和实时更新，使用 run_stream() 代替
        - 此方法会阻塞直到完成
        """
        events = list(self.run_stream(user_input))

        # 收集所有文本内容
        content_parts = []
        for event in events:
            if event.type == "text":
                content_parts.append(event.delta or "")
            elif event.type == "done":
                if event.content:
                    return event.content
                return "".join(content_parts)
            elif event.type == "error":
                return f"[Error: {event.delta}]"

        # 回退：返回收集的内容
        return "".join(content_parts) if content_parts else "[No response]"
