"""
上下文压缩模块，支持基于 LLM 的摘要

本模块提供上下文压缩功能，通过 LLM 摘要减少 Token 使用量；hard invalid 时
fail-closed，结构偏差按 soft_fallback 保留原文接受（DEC-000150）。

设计原理：
- 智能压缩策略：保留系统消息、小用户消息、最近尾部
- LLM 摘要：使用 LLM 生成结构化摘要
- hard invalid：摘要失败/输出不可用时本次不压缩、不改上下文
- soft 结构：缺段/额外段/顺序/标题偏差保留原文，不自动补段
- 缓存诊断：分析缓存命中/未命中原因

核心组件：
- （缓存诊断工具未实现——2026-08-19 标注：历史设计残留，勿引用）
- Summarizer：摘要协议，支持自定义摘要策略
- LLMSummarizer：基于 LLM 的摘要实现
- CompactionPolicy：上下文压缩策略

压缩触发级别：
- 50% 软压缩：置软压缩标志（防重复）——不执行压缩（无对外报告事件——
    2026-08-19 注释修正）
- 80% 硬压缩：执行 LLM 摘要，hard invalid 时本次不压缩（fail-closed）
- 90% 强制压缩：跳过经济性检查

保留策略（参考 Reasonix pinnedPrefixLen）：
- 系统消息：始终保留
- 小用户消息（≤1500 tokens）：逐字保留（用户事实不会因摘要丢失）
    - 之前的摘要：作为 previous summary 送入新摘要（活动视图只保留最新摘要；
      旧事件保留可回放/回滚）
- 最近尾部：逐字保留

使用场景：
- 长对话的上下文压缩
- Token 使用量控制
- 缓存命中率分析
- 自定义摘要策略

注意事项：
- 压缩策略会修改上下文，可能影响 Agent 行为
- LLM 摘要可能失败，需要回退方案
- hard 失败由用户手动重试；soft 结构保留原文，不伪装 exact
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import re
import time
import uuid
import warnings
from datetime import datetime, timezone
from typing import Any, Iterable

from deeparche.core.inject_texts import inject_text
from deeparche.core.request_cleanup import (
    CleanupPlan,
    CleanupRule,
    CleanupSettings,
    ContextCleanupService,
    apply_cleanup_overlay,
)
from deeparche.core.token_estimate import estimate_tokens, estimate_turn_tokens
from deeparche.core.types import Part, StreamEvent, Turn


# ============================================================
# 侧调用流式收集 + 无响应/连接挂起失败语义（0.44.4 CMP-2B）
# ============================================================

#: 供应商无响应/连接挂起阈值（秒）——单源。semantics = inactivity：
#: 每收到任意 token/数据块重置，不累计总时长。摘要（LLMSummarizer /
#: SystemModelSummarizer）、标题、审批 reviewer 共用。
DEFAULT_NO_RESPONSE_TIMEOUT_S = 180.0


class NoResponseTimeout(TimeoutError):
    """供应商在 `no_response_timeout_s` 内没有返回任何数据块。"""


class LLMStreamError(RuntimeError):
    """LLM 流以 error 事件结束，或缺少 done 终态。"""


def collect_stream(
    events: Iterable[StreamEvent],
    *,
    reject_unknown_types: bool = False,
    unknown_types: list[str] | None = None,
) -> tuple[str, list[dict], Any, str, str]:
    """同步收集事件 → `(content, tool_calls, usage, reasoning, finish_reason)`。

    与 `LLMClient.complete()` 返回形状一致（侧调用可直接替换）。

    `reject_unknown_types`（PLAN-000428 C3）：摘要 text 契约使用——收到
    未知流事件类型即 `LLMStreamError`（不静默吞掉未知内容）。默认 False，
    主对话/既有调用零变化；已知的非文本事件（reasoning_signature）不报错。
    `unknown_types`：提供列表时，未知类型**记录**到列表而不是抛错——供
    调用方在流完成后按语义失败 fail-closed（不切换备用目标/不重试）。

    inactivity 计时的**执行点**在传输层：`llm` 层把
    `no_response_timeout_s` 作为**本次请求**的 SDK/httpx `timeout` 下发；
    httpx 的 read timeout 是**每次 socket read** 的超时（收到任意 token/
    数据块即重置），不是总 wall-clock ⇒ 持续返回 token 的长响应不会被
    截断，连续无任何数据超过阈值才中止。本函数不自建事件级计时器（SSE
    解析/缓冲会把“原始数据已到达”与“完整事件可见”分开；以事件时间判
    无响应会产生假阳性），只负责失败映射与同步关闭。

    Raises:
        NoResponseTimeout: LLM 层把传输超时归类为 `no_response` error。
        LLMStreamError: 其它 error 事件，或流结束但无 done 终态。
    """
    text: list[str] = []
    reasoning: list[str] = []
    tool_calls: list[dict] = []
    usage: Any = None
    finish_reason = ""
    done = False
    try:
        for ev in events:
            etype = getattr(ev, "type", "")
            if etype == "text":
                text.append(ev.delta or "")
            elif etype in ("reasoning", "thinking"):
                reasoning.append(ev.delta or "")
            elif etype == "reasoning_signature":
                # 已知的非文本事件（思考签名）：摘要不消费，但不得视为未知。
                continue
            elif etype == "tool_call" and ev.tool_call:
                tool_calls.append(ev.tool_call)
            elif etype == "done":
                usage = ev.usage
                finish_reason = ev.finish_reason or ""
                done = True
                break
            elif etype == "error":
                extra = ev.extra or {}
                if extra.get("no_response"):
                    raise NoResponseTimeout(
                        "供应商无响应/连接挂起——已中止请求"
                        f"（{ev.delta or 'timeout'}）")
                raise LLMStreamError(ev.delta or "LLM 流错误")
            elif reject_unknown_types:
                if unknown_types is not None:
                    unknown_types.append(str(etype or ""))
                    continue
                raise LLMStreamError(
                    f"未知流事件类型: {etype!r}——摘要 text 契约 fail-closed")
        if not done:
            raise LLMStreamError("LLM 流结束但缺少 done 终态")
    finally:
        # 同步中止：关闭事件源（LLMClient.stream → adapter stream →
        # SDK stream.close()）——不留下后台继续读取/写事件的路径。
        close = getattr(events, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 —— close 失败不掩盖原始异常
                pass
    return "".join(text), tool_calls, usage, "".join(reasoning), finish_reason


# ============================================================
# 缓存诊断（2026-08-19：历史设计残留——未实现——删除预留节）
# ============================================================

# ============================================================
# 摘要配置
# ============================================================

#: 压缩摘要轮的 **typed 标记**（CMP-2A）：存于 `Turn.kind` / 存储消息
#: `kind`。识别不依赖任何文本标签；`build_messages` 只序列化 role/parts，
#: 标记不进模型字节。
COMPACTION_KIND = "compaction"

#: 压缩摘要的结构化字段名（存储/展示共用——单源）。
COMPACTION_FIELD = "compaction"

#: 压缩来源枚举：新生成只允许 `model`；缺失/历史值统一显示 `unknown`。
#: 不再生成或伪造 `auto` / `mechanical`。
COMPACTION_SOURCES = frozenset({"model", "unknown"})


def normalize_compaction_source(value: Any) -> str:
    """来源归一（`model` / `unknown`）——生成、事件、展示共用单源。"""
    return "model" if str(value or "") == "model" else "unknown"


# ============================================================
# 实际压缩尝试（actual attempt）事实（PLAN-000454 T2）
# ============================================================
#
# 语义（CONTRACT.md 「自动压缩 actual attempt 生命周期」）：
# - check 脉冲（loop 的 StreamEvent(type="compaction")）不是 actual attempt；
# - 只有 policy 完成 hard/force/经济性/结构性判定、**真正进入摘要**时才发
#   start，并由 Loop 在 apply_compaction（sys_compaction durable + evict +
#   projection）全部结束后 finalize end；
# - 未触发/soft/结构性跳过 ⇒ 无 start、无 end；
# - policy 不得提前发 success end；status/stage/context_changed 由 Loop 的
#   真实事务结果决定。

#: start 事实的状态（end 之前恒为 running；不是 durable 事件）。
COMPACTION_ATTEMPT_STATUS_RUNNING = "running"
#: Loop finalize 可产出的 end 状态。`interrupted` 只属于读取/恢复投影
#: （起点无 end ⇒ T6 显示 interrupted/unknown），不是 T2 的 live 结果。
COMPACTION_ATTEMPT_LIVE_END_STATUSES = ("succeeded", "failed", "cancelled")
#: 失败阶段（CONTRACT §4）：summary 由 policy 判定；apply/persist/projection
#: 由 ContextManager.apply_compaction 的真实事务阶段打标，由 Loop 读取。
COMPACTION_STAGE_SUMMARY = "summary"
COMPACTION_STAGE_APPLY = "apply"
COMPACTION_STAGE_PERSIST = "persist"
COMPACTION_STAGE_PROJECTION = "projection"
COMPACTION_ATTEMPT_STAGES = (
    COMPACTION_STAGE_SUMMARY, COMPACTION_STAGE_APPLY,
    COMPACTION_STAGE_PERSIST, COMPACTION_STAGE_PROJECTION,
)


def _utc_now_iso() -> str:
    """当前 UTC 时刻（ISO8601，显式 Z）——与 orch.messages 同一展示格式。

    core 不 import orch（分层纯净）；该 3 行格式器只服务 attempt 事实，
    不参与任何 duration 计算（duration 只用 monotonic）。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


@dataclasses.dataclass
class CompactionAttempt:
    """一次**实际摘要尝试**的 start 事实（operation 身份 + 摘要前后上下文）。

    生命周期：policy 真正进入摘要前创建并同步观察（start）；摘要结果
    （成功/失败码）写回本对象；Loop 在 apply/persist/projection 结束后
    调用 `CompactionPolicy.finalize_compaction_attempt(...)` 产出 end。
    该对象不是 durable 事件——持久化由产品层（T5 sys_internal）决定。
    """

    operation_id: str           # 会话内唯一；start/end 严格配对
    started_at: str             # ISO8601 UTC（Z）
    started_mono: float         # time.monotonic()——duration 唯一测量时钟
    index: int                  # 本次尝试对应的压缩序号（成功后的 index）
    max_tokens: int             # 压缩判定窗口
    api_input: int | None       # 最近一次主调用真实 input（无实计 = None）
    input_source: str           # live / seed / none（既有审计口径）
    status: str = COMPACTION_ATTEMPT_STATUS_RUNNING
    summary_error: str = ""     # 摘要阶段失败码（summary_timeout/summary_error）


@dataclasses.dataclass(frozen=True)
class CompactionAttemptResult:
    """一次实际尝试的 end 事实（Loop 按真实 apply/persist/projection 结果给出）。"""

    status: str                 # succeeded / failed / cancelled
    stage: str                  # 成功为空；失败 ∈ COMPACTION_ATTEMPT_STAGES
    error_code: str             # 稳定错误码（summary_timeout/apply_error/...）
    context_changed: bool       # True ⇔ durable sys_compaction 已写入
    summary_event_id: str | None  # 只引用 durable sys_compaction（不复制正文）
    tail_count: int | None      # 成功时为逐字保留条数；未知省略
    duration_ms: int            # start → end 的单调时钟实测（非估算）
    finished_at: str            # ISO8601 UTC（Z）


#: 压缩**结构性阻塞**的原因集（`_compact` 返回的第二元素——成功为空串）。
#: **单源**：命令层文案表（`_COMPACT_SKIP_TEXT`）与它对齐（测试断言完整性），
#: 避免"新增原因 ⇒ 静默落进兜底文案"。
COMPACT_SKIP_REASONS = (
    "no_turns",          # 轮次不足（< 2 条）
    "nothing_older",     # 没有更早的内容可折叠（尾部覆盖全部）
    "nothing_foldable",  # 可折叠内容为空（余下都是固定保留）
    "below_economy",     # 可折叠内容过少（仅自动路径的经济性判断）
    "unclosed_batch",    # 未闭合/损坏工具批次——请求摘要前结构拒绝
    "summary_failed",    # 摘要器失败/输出不可用（fail-closed，不改上下文）
)

#: 原因 → **事实陈述**文案（**单源**——2026-10-18 自产品下沉 core）。
#: 为什么在 core：原因是**本模块的枚举**（`COMPACT_SKIP_REASONS`），其标签
#: 属本模块的契约；两处消费方（`/compact` 命令面 + 自动路径的越阈告警）
#: 各写一份即漂移起点。措辞**中性、无前缀**（"未压缩："等前缀由消费方按
#: 自己的语境加——命令面说"未压缩"、自动路径说"无法压缩"）。
#: 判据（2026-10-16 用户裁定）：这是**事实陈述**，不是"你不需要压"的判断。
COMPACT_SKIP_TEXT = {
    "no_turns": "会话轮次不足 2 条（无内容可压）",
    "nothing_older": "没有更早的内容可折叠（最后两条始终逐字保留）",
    "nothing_foldable": "可折叠内容为空（余下的都是固定保留——小用户消息/既有摘要）",
    "below_economy": "可折叠内容过少（仅自动路径的经济性判断；本命令不适用）",
    "unclosed_batch": "存在未闭合/损坏的工具批次——无法建立压缩窗口，本次未压缩，上下文未改动",
    "summary_failed": "摘要生成失败（模型未启用/异常/输出不可用）——本次未压缩，上下文未改动；可手动重试",
}

#: 摘要请求里**工具结果**的字符截断（`LLMSummarizer.summarize` 用）。
#: 机制依据（为什么是 500）：工具结果动辄整文件/整日志（数十万字符），全量
#: 进摘要请求会让"为了省上下文而发的摘要调用"自己先触顶；而摘要只需要结论
#: ——500 字符 ≈ 十余行，足够容纳命令输出摘要、错误信息与关键片段。
#: 2026-10-19（用户裁定）：500 → 4000——摘要质量直接依赖它看到多少原文；
#: 500 字符过短会把"关键片段"也切掉（摘要在后续所有回合复用，损失被放大）。
SUMMARY_TOOL_RESULT_MAX_CHARS = 4000

#: 摘要请求里**文本消息**（assistant 最终文本、user 正文）的字符截断。
#: 机制依据（为什么是 1000）：与工具结果保持 1:2——工具原文冗余度高（重复
#: 内容、进度行、日志），助手最终文本与用户原话信息密度更高；1000 字符 ≈
#: 一段完整推理或一个较长的问题描述，超出部分多为粘贴的代码/日志（摘要的
#: 价值在于要点而非原文）。
#: 2026-10-19（用户裁定）：1000 → 8000（与工具结果保持 1:2）。
SUMMARY_TEXT_MAX_CHARS = 8000

#: 摘要请求里**工具调用参数**的字符截断（只保留 name + 参数摘要——完整
#: write/patch 参数可能与本任务无关且动辄数万字符）。
SUMMARY_TOOL_ARGS_MAX_CHARS = 2000

#: 上下文预算裁剪标记（PLAN-000428 C2）。**不是固定字符上限**：只有输入
#: 超出模型上下文/输出预算时才在**中间**裁剪，首尾（Goal/约束/最近状态）
#: 保留。
SUMMARY_BUDGET_MARKER = "（中间内容因上下文预算省略：{count} 条）"

#: 摘要**输出**预算的上下文安全余量（token；PLAN-000428 C3）。
#: 用于 `min(model_max_output, context_window - estimated_input - 本余量)`
#: ——**不是**摘要输出上限，也不是固定 4K；保留给消息框架/估算误差。
SUMMARY_OUTPUT_SAFETY_TOKENS = 1024

#: checkpoint 摘要的 8 段 heading（顺序固定；PLAN-000428 C2/C3）。
#: exact 8 段是首选结构；非 exact 由 `validate_summary_output` 归为
#: `soft_fallback` 接受（DEC-000150），不再 fail-closed。
SUMMARY_HEADINGS: tuple[str, ...] = (
    "## Goal",
    "## Constraints & Preferences",
    "## Completed Work",
    "## Current State",
    "## Blockers",
    "## Key Decisions",
    "## Pending User Asks",
    "## Critical Context & Files",
)

#: 摘要结构状态（C1 分类结果；C2 写入 CompactionEvent / 下一上下文）。
SCHEMA_STATUS_EXACT = "exact"
SCHEMA_STATUS_SOFT_FALLBACK = "soft_fallback"


def _summary_heading_key(title: str) -> str:
    """heading 比较键：折叠空白 + casefold（只用于已知标题匹配）。"""
    return " ".join(str(title or "").split()).casefold()


#: 已知 heading 的固定本地化别名（单源；只归一标题，不改正文）。
_SUMMARY_HEADING_ALIASES: dict[str, str] = {
    "目标": "## Goal",
    "约束与偏好": "## Constraints & Preferences",
    "约束和偏好": "## Constraints & Preferences",
    "约束": "## Constraints & Preferences",
    "已完成工作": "## Completed Work",
    "已完成": "## Completed Work",
    "当前状态": "## Current State",
    "现状": "## Current State",
    "阻塞": "## Blockers",
    "阻塞项": "## Blockers",
    "关键决策": "## Key Decisions",
    "重要决策": "## Key Decisions",
    "待处理的用户请求": "## Pending User Asks",
    "待处理用户请求": "## Pending User Asks",
    "待办用户请求": "## Pending User Asks",
    "待处理的用户询问": "## Pending User Asks",
    "关键上下文与文件": "## Critical Context & Files",
    "关键上下文和文件": "## Critical Context & Files",
}

_SUMMARY_HEADING_BY_KEY: dict[str, str] = {
    _summary_heading_key(heading[3:]): heading for heading in SUMMARY_HEADINGS
}
_SUMMARY_HEADING_BY_KEY.update({
    _summary_heading_key(alias): heading
    for alias, heading in _SUMMARY_HEADING_ALIASES.items()
})

#: Markdown ATX heading（只认行首；标题至少一个非空字符）。
_SUMMARY_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")

#: text 模式摘要输出中不允许出现的 tool-call 标记（模型把工具调用
#: 误写成文本时 fail-closed；正常摘要不会以这些标记开头）。
_SUMMARY_TOOLCALL_MARKERS: tuple[str, ...] = (
    "<tool_call", "</tool_call>", "<tool_use", "</tool_use>",
    "<function_call", "</function_call>",
)

#: 允许的**正常终止**（按协议归一）：compatible=stop/length；
#: claude=end_turn/stop_sequence/max_tokens。其它终止（tool_calls/
#: content_filter/未知）为 hard invalid（DEC-000150）。
_SUMMARY_VALID_FINISH_REASONS = frozenset({
    "stop", "length", "max_tokens", "end_turn", "stop_sequence",
})

#: `_compact` 传给摘要器的旧摘要标记（previous summary 采用 A：旧摘要进入
#: 新摘要输入；活动视图仍只保留新 marker）。保持 `role="user"` 以兼容
#: 自定义 Summarizer（避免引入非标准 role 被原样发给供应商），用显式键
#: 区分“旧摘要”与普通用户消息。`_turn_to_dict` 不产生该键。
SUMMARY_PREVIOUS_FLAG = "previous_summary"
SUMMARY_PREVIOUS_LABEL = "[Previous summary]"


def _summary_media_marker(part: Part) -> str:
    """媒体只留 mime + 路径/URL 占位（base64 永不进入摘要）。

    `media_url` 允许 data URL（`data:{mime};base64,...`）——其内容就是媒体
    编码，不能作为“URL 占位”带入摘要；一律折叠为 `inline`。普通路径/URL
    保持原语义（路径优先）。
    """
    target = part.media_path or part.media_url or "inline"
    if str(target).lower().startswith("data:"):
        target = "inline"
    return f"[Attached {part.mime_type or 'media'}: {target}]"


def _estimate_block_tokens(label: str, body: str) -> int:
    """单个条目的估算 token（标签 + 正文 + 分隔开销）。"""
    return estimate_tokens(label) + estimate_tokens(body) + 2


def _slice_to_tokens(text: str, tokens: int, *, from_end: bool = False) -> str:
    """按估算 token 截取 text 的前缀/后缀（二分；只用单源估算器）。"""
    if tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        probe = text[-mid:] if from_end else text[:mid]
        if estimate_tokens(probe) <= tokens:
            lo = mid
        else:
            hi = mid - 1
    if lo <= 0:
        return ""
    return text[-lo:] if from_end else text[:lo]


def _trim_text_middle(text: str, tokens: int) -> str:
    """把单块文本裁剪到 token 预算内——保留首尾，裁中间。"""
    if tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= tokens:
        return text
    head_tokens = max(1, tokens // 2)
    tail_tokens = max(1, tokens - head_tokens)
    head = _slice_to_tokens(text, head_tokens)
    tail = _slice_to_tokens(text, tail_tokens, from_end=True)
    return f"{head}\n…[truncated]…\n{tail}"


def _render_budgeted_blocks(blocks: list[tuple[str, str, bool]],
                            max_tokens: int | None) -> str:
    """条目列表 → 单块文本；超预算时保留首尾、裁中间。

    `blocks` 元素 = `(label, body, pinned)`。pinned（旧摘要）优先保留，
    最多占预算一半；其余条目从首尾两端按预算纳入，中间被省略的条数以
    `SUMMARY_BUDGET_MARKER` 显式标记（不静默丢早期 Goal/约束）。
    """
    if not blocks:
        return ""

    def _join(items: list[tuple[str, str, bool]]) -> str:
        return "\n".join(
            f"{label} {body}".rstrip() for label, body, _ in items)

    if max_tokens is None or max_tokens <= 0:
        return _join(blocks)
    total = sum(_estimate_block_tokens(label, body) + 1
                for label, body, _ in blocks)
    if total <= max_tokens:
        return _join(blocks)

    pinned = [b for b in blocks if b[2]]
    rest = [b for b in blocks if not b[2]]
    pinned_text = _join(pinned)
    if pinned_text:
        pinned_cap = max(1, max_tokens // 2)
        pinned_text = _trim_text_middle(pinned_text, pinned_cap)
    pinned_tokens = 0
    if pinned_text:
        pinned_tokens = estimate_tokens(pinned_text) + 1
    remaining = max_tokens - pinned_tokens
    if remaining <= 0:
        return pinned_text

    head_budget = remaining // 2
    tail_budget = remaining - head_budget
    head_texts: list[str] = []
    used = 0
    i = 0
    while i < len(rest) and used < head_budget:
        label, body, _ = rest[i]
        text = f"{label} {body}".rstrip()
        cost = estimate_tokens(text) + 1
        if used + cost <= head_budget:
            head_texts.append(text)
            used += cost
            i += 1
            continue
        label_cost = estimate_tokens(label) + 2
        piece = _slice_to_tokens(
            body, max(0, head_budget - used - label_cost))
        if piece:
            head_texts.append(f"{label} {piece} …[truncated]")
        i += 1                          # 已部分消费，tail 不得重复同一块
        used = head_budget
        break

    tail_texts: list[str] = []
    j = len(rest) - 1
    used_tail = 0
    while j >= i and used_tail < tail_budget:
        label, body, _ = rest[j]
        text = f"{label} {body}".rstrip()
        cost = estimate_tokens(text) + 1
        if used_tail + cost <= tail_budget:
            tail_texts.append(text)
            used_tail += cost
            j -= 1
            continue
        label_cost = estimate_tokens(label) + 2
        piece = _slice_to_tokens(
            body, max(0, tail_budget - used_tail - label_cost), from_end=True)
        if piece:
            tail_texts.append(f"{label} …[truncated] {piece}")
        j -= 1                          # 已部分消费，不重复计入省略数
        used_tail = tail_budget
        break

    omitted = j - i + 1 if j >= i else 0
    parts: list[str] = []
    if pinned_text:
        parts.append(pinned_text)
    parts.extend(head_texts)
    if omitted > 0:
        parts.append(SUMMARY_BUDGET_MARKER.format(count=omitted))
    parts.extend(reversed(tail_texts))
    return "\n".join(parts)


def render_fold_turns(messages: list[dict], instructions: str = "",
                      *, max_tokens: int | None = None) -> str:
    """待折叠轮次 → 摘要输入文本。

    输入边界（PLAN-000428 C2）：
    - 只含传入的待折叠条目（selected head；调用方不传 recent tail）；
    - assistant 显式序列化 **tool_calls**（name + 参数摘要）；
    - tool 轮**全部** tool_result part 都保留（各自截断）；
    - reasoning 默认不注入（`_turn_to_dict` 已不产出）；
    - 媒体只留 mime + 路径/URL 占位，base64 永不进入；
    - 有 `max_tokens` 时按 token 预算裁剪**中间**，保留首尾（早期 Goal/
      约束与最近状态）；`None` = 不设固定字符上限。

    Args:
        messages: `CompactionPolicy._turn_to_dict` 产物列表；可含
            `{"role": "previous_summary", ...}`（旧摘要，优先保留）。
        instructions: 额外指令（Summarizer 协议参数——非空则附在末尾）
        max_tokens: 输入 token 预算（None = 不裁剪）

    Returns:
        单块文本
    """
    blocks: list[tuple[str, str, bool]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = str(msg.get("content") or "")
        if msg.get(SUMMARY_PREVIOUS_FLAG):
            blocks.append((SUMMARY_PREVIOUS_LABEL, content, True))
            continue
        if role == "tool":
            results = msg.get("tool_results")
            if isinstance(results, list) and results:
                for tr in results:
                    if not isinstance(tr, dict):
                        continue
                    name = str(tr.get("name") or "tool")
                    cid = str(tr.get("id") or "")
                    label = (f"[Tool: {name} ({cid})]" if cid
                             else f"[Tool: {name}]")
                    body = str(tr.get("content") or "")[
                        :SUMMARY_TOOL_RESULT_MAX_CHARS]
                    blocks.append((label, body, False))
                if content:
                    blocks.append(("[Tool output]",
                                   content[:SUMMARY_TEXT_MAX_CHARS], False))
            else:
                name = str(msg.get("name") or "tool")
                blocks.append((f"[Tool: {name}]",
                               content[:SUMMARY_TOOL_RESULT_MAX_CHARS], False))
            continue
        if role == "assistant":
            if content:
                blocks.append(
                    ("[Assistant]", content[:SUMMARY_TEXT_MAX_CHARS], False))
            calls = msg.get("tool_calls") or []
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    name = str(call.get("name") or "tool")
                    cid = str(call.get("id") or "")
                    args = call.get("arguments")
                    try:
                        args_text = json.dumps(
                            args, ensure_ascii=False, sort_keys=True)
                    except (TypeError, ValueError):
                        args_text = str(args)
                    label = (f"[Tool call: {name} ({cid})]" if cid
                             else f"[Tool call: {name}]")
                    blocks.append((label,
                                   args_text[:SUMMARY_TOOL_ARGS_MAX_CHARS],
                                   False))
            continue
        body = content[:SUMMARY_TEXT_MAX_CHARS]
        if body:
            blocks.append((f"[{role}]", body, False))
    if instructions:
        blocks.append(("[Additional instructions]",
                       str(instructions)[:SUMMARY_TEXT_MAX_CHARS], False))
    return _render_budgeted_blocks(blocks, max_tokens)


#: summary-only 清理策略（**固定内置**——不读取用户 `[context.cleanup]`）。
#: 只作用于待摘要 `foldable` 的内存副本；不写 `sys_context_cleanup/restore`、
#: 不改 activity turns / EventLog / 投影 / rollback。
#: 当前只清 reasoning（整块删除——签名 thinking 残缺会 400）；媒体 base64
#: 本来就不进摘要请求（`_turn_to_dict` 只留 `[Attached ...]` 路径标记），
#: 因此不需要额外的 media overlay 占位。
SUMMARY_CLEANUP_CATEGORIES: tuple[str, ...] = ("reasoning",)
SUMMARY_CLEANUP_REASON = "summary"

#: summary-only 轮次副本的**内存身份前缀**。只用于复用 cleanup 的
#: `event_id + part_index` 目标定位；不写入事件、不进入模型序列化。
_SUMMARY_ID_PREFIX = "summary-only:"


def _summary_cleanup_turns(turns: list[Turn]) -> list[Turn]:
    """对 `foldable` 轮的**内存副本**执行 summary-only cleanup。

    设计边界（PLAN-000429 T3 / PLAN-000428 C2）：
    - 复用 `core.request_cleanup` 的纯 `plan` / `apply_cleanup_overlay`；
    - **不**调用 `ContextManager.cleanup_plan/apply_cleanup_plan`；
    - **不**写 `sys_context_cleanup/restore`；
    - **不**读取/复用用户 `[context.cleanup]` 的 manual/auto 配置；
    - 原 `Turn/Part` 零修改（只读原文 + copy-on-write overlay）；
    - reasoning 整块删除（不保留空 signature/半块），tool_call/tool_result/
      assistant 最终文本保持原样。
    """
    if not turns:
        return []
    # 显式 copy（Turn 与 parts 列表），避免 overlay 之外的任何路径共享
    # 可变列表；Part 内容只读，overlay 自身也 copy-on-write。
    copies: list[Turn] = []
    for i, turn in enumerate(turns):
        clone = copy.copy(turn)
        clone.parts = list(turn.parts)
        if not clone.event_id:
            # 手工构造/测试 fixture 可能没有 event_id；cleanup 目标定位需要
            # 一个稳定身份。该身份只在本函数内存生命周期内存在。
            clone.event_id = f"{_SUMMARY_ID_PREFIX}{i}"
        copies.append(clone)
    # cleanup selector 的 `before_current` 保护当前用户回合。摘要侧没有
    # "当前回合"，追加一个空 user 哨兵让扫描范围覆盖全部待摘要轮次；
    # 哨兵无 event_id/parts，不会产生任何 target。
    guard = Turn(role="user", parts=[])
    scan = copies + [guard]
    settings = CleanupSettings(
        enabled=True,
        manual_categories=SUMMARY_CLEANUP_CATEGORIES,
        auto_categories=(),
        auto_mode="off",
    )
    service = ContextCleanupService(settings)
    targets = service.plan(
        turns=scan,
        delivered_ids={str(turn.event_id) for turn in copies},
        user_turn_indices=[
            i for i, turn in enumerate(scan) if turn.role == "user"],
        existing_targets=set(),
        categories=SUMMARY_CLEANUP_CATEGORIES,
        scope="before_current",
        reason=SUMMARY_CLEANUP_REASON,
    )
    if not targets:
        return copies
    plan = CleanupPlan(
        op_id="summary-only",
        rule=CleanupRule(
            op_id="summary-only",
            categories=SUMMARY_CLEANUP_CATEGORIES,
            scope="before_current",
            reason=SUMMARY_CLEANUP_REASON,
        ),
        targets=targets,
    )
    cleaned = apply_cleanup_overlay(scan, [plan])
    return cleaned[:-1]


@dataclasses.dataclass(frozen=True)
class CompactionMark:
    """压缩卡片的**结构化视图**（来自 typed `compaction` 字段——不解析文本）。"""

    index: int          # 第 N 次压缩（缺失 → 0）
    source: str         # "model" | "unknown"
    body: str           # 纯摘要正文
    schema_status: str = ""   # exact / soft_fallback（缺失/历史 → ""）


def compaction_mark(field: dict | None) -> CompactionMark | None:
    """typed `compaction` 字段 → 卡片结构；无字段 → None（普通消息）。

    展示层只认结构化字段：摘要正文来自 `field["summary"]`，不依赖任何
    XML 标签或文本前缀。
    """
    if not isinstance(field, dict) or not field:
        return None
    try:
        idx = int(field.get("index") or 0)
    except (TypeError, ValueError):
        idx = 0
    return CompactionMark(
        index=idx,
        source=normalize_compaction_source(field.get("source")),
        body=str(field.get("summary") or ""),
        schema_status=str(field.get("schema_status") or ""))


def max_compaction_index(messages: list[dict]) -> int:
    """存储中已有压缩标记的**最大 index**（0 = 无标记）——**序号单源**。

    为什么必须从**存储**推导（D1 2026-10-18）：`CompactionPolicy._compaction_count`
    是**内存计数**（`:580 = 0`），进程重建（`/sessions resume` / 重启）后归零 ⇒ 再次压缩
    会**重复编号**（卡片出现两个 `#1`；按 index 定位/回滚错乱）。超长上下文会压
    很多次 ⇒ 必须持久化口径。
    """
    best = 0
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        mk = compaction_mark(m.get(COMPACTION_FIELD))
        if mk is not None and mk.index > best:
            best = mk.index
    return best


def _is_compaction_turn(turn: Turn) -> bool:
    """该 Turn 是否为**压缩摘要轮**（判定单源：typed `Turn.kind`）。

    摘要轮存 `role="user"`——因为它**必须**进模型上下文（模型要看到摘要）；
    但它**不是用户发言**，是系统生成的摘要。任何"数 user 消息"或"按消息流
    下标定位"的逻辑都必须排除它（见 `_rounds_start` 与 `_compact` 的分区）。
    """
    return turn.role == "user" and turn.kind == COMPACTION_KIND


def _has_non_closed_batch(turns: list[Turn]) -> bool:
    """是否存在未闭合/损坏工具批次（`apply_compaction` 窗口守卫的请求前预检）。

    单一扫描器 = `core.context.scan_tool_batches`（不在本模块复制第二份批次
    语义）。局部 import：`core.context` 模块级依赖本模块（`inflight_start`），
    函数内导入避免模块级循环。
    """
    from deeparche.core.context import scan_tool_batches

    return any(view.state != "closed" for view in scan_tool_batches(turns))


def _rounds_start(turns: list[Turn], rounds: int) -> int:
    """从末尾向前数 `rounds` 个**回合**边界，返回 tail 起点索引（下界用）。

    "回合"以 **user 消息**为界（1 回合 = 一条 user 及其后的 assistant/tool
    ——对齐 kilo/MiMo 的 tail_start_id 口径）。

    不足 `rounds` 个回合 ⇒ 返回 `len(turns)`（**不设下界**，交给 region
    判定）：此处若返回 0，会把整个会话都划进 tail ⇒ 压缩永久失效。

    **压缩标记不计回合边界**（2026-10-18 根因修复）：标记存 `role="user"`
    （它**必须**进模型上下文），但它**不是用户发言**。计入的后果（真实 CLI
    实测 + 离线复现）：第 1 次压缩后 user 消息由 1 条变 2 条 ⇒
    `_rounds_start(turns, 2)` **直接返回 0** ⇒ `region = []` ⇒
    `nothing_older` ⇒ **第二次压缩结构性不可能**（实测 40 轮长跑只压到 #1，
    ctx 仍涨到 97.0K/262.1K）。`tail_turns=1` 时同理使**第 1 次**就不可能
    （单 user 回合 ⇒ 返回 0）。
    ⇒ 修前**任何 `tail_turns` 取值都无法多次压缩**：`tail_turns=N` 恰好在第
    N 次压缩后失效。修后 `tail_turns=2` 全程可用。

    `_compact` 已在分区前剔除标记 ⇒ 本函数正常不会见到标记；此处保留跳过
    分支作为**该判据自身的守卫**（防将来新增调用方绕过剔除）。
    """
    if rounds <= 0:
        return len(turns)
    seen = 0
    for i in range(len(turns) - 1, -1, -1):
        turn = turns[i]
        if turn.role != "user":
            continue
        if _is_compaction_turn(turn):
            continue                      # 标记不是用户发言——不占回合边界
        seen += 1
        if seen >= rounds:
            return i
    return len(turns)


# 摘要系统提示词（PLAN-000428 C2：8 段 Markdown 骨架 + 现有标签条目语义）
# `[GOAL]` / `[TODO]` 是**摘要条目标签**，不是 goal/todo 工具状态；本提示词
# 只从待压缩对话内容提取，不读取、不注入任何工具状态。
SUMMARY_SYSTEM_PROMPT = """你在压缩一个编程 Agent 的早期对话，以便节省上下文。
摘要会与按策略逐字保留的用户发言、最近尾部一起继续使用；你只需覆盖被折叠的早期内容。

输出规则：
- 输出 Markdown；固定使用以下 8 个二级标题作为骨架（顺序不变；空 section 写 (none)，不得省略）：
## Goal
## Constraints & Preferences
## Completed Work
## Current State
## Blockers
## Key Decisions
## Pending User Asks
## Critical Context & Files
- 上述 8 个标题必须逐字使用英文原文（不得翻译、改大小写、改层级或添加序号）；
- 8 个 section 是骨架；下列 [TAG] 是 section 内条目的语义标记，不是一级标题；
- 只输出有内容的标签；空标签省略；
- 标签放在行首，格式严格为 [TAG]；同一 section 内可有多条；
- 用短句和条目，不要写散文；保留原始路径、ID、数字、错误码和命令原文；
- 事实、推测、建议、未验证不得混写；已执行、执行失败、未执行不得混写；
- 不确定的内容标为 [推测] 或 [未验证]，不得伪装成 [事实]；
- 不得虚构对话中没有出现的动作、文件、命令、测试或结果；
- [执行失败]/[错误] 优先放 Blockers；已解决的放 Completed Work 并标 [已执行]；
- [TODO] 只表示对话中尚未完成的工作（放 Current State），不是 todo 工具状态；
- 除 8 个标题外，正文语言与对话主要语言一致；
- 输入若含 [Previous summary]，必须把旧摘要与新内容合并为一份新摘要，
  保留旧 Goal/约束/决策/未完成项，不得丢弃。

可用标签（按优先级排列；不要求全部出现）：
[GOAL] 当前目标/意图（只从对话内容提取；不是 goal 工具状态）
[TODO] 任务/子任务/状态；已完成可简写（只从对话内容提取；不是 todo 工具状态）
[用户要求] 用户明确要求、禁止或边界
[约束] 架构、缓存、能力、环境等约束
[事实] 有证据支撑：文件、命令、测试、日志、代码位置
[决策] 已做选择、理由、被否决方案
[变更] 文件/接口/行为变化
[文件] 关键路径、函数、行位置
[命令] 运行过的命令、关键输出、退出码
[错误] 错误、根因、修复、是否验证
[已执行] 已真实完成并有结果
[执行失败] 尝试过但失败；写失败点/原因
[未执行] 已确认但尚未实施
[推测] 未确认判断；不得写成事实
[建议] 方案/建议；不自动等于已执行
[未验证] 尚未验证的结论或范围
[风险] 剩余风险、回归风险、环境风险
[下一步] 最具体、可执行的下一步
[等待决定] 明确等待用户决定的事项
[需要信息] 缺少且阻塞继续的信息
[偏离] 偏离目标/规则的发现
[经验] 可复用的教训/规律

重要：
- [GOAL] / [TODO] 只是摘要标签，不是 goal/todo 工具的状态；不要读取、推测或注入任何工具状态。
- 空标签省略；不要为了凑标签而编造内容。
- 没有证据的信息写 [推测] 或 [未验证]，不要写 [事实]。
- 保留原始路径、ID、数字、错误码和命令，不要改写。
"""


@dataclasses.dataclass(frozen=True)
class SummaryResult:
    """可接受的摘要结果（C2 单源：正文 + 结构状态）。

    hard invalid 不构造本对象（摘要器返回 None）；`schema_status` 只允许
    `exact` / `soft_fallback`。exact 时 `text` 是无损归一后的文本，
    soft_fallback 时 `text` 是**保留的原文**（不自动补 section/内容）。
    """

    text: str
    schema_status: str
    missing_sections: tuple[str, ...] = ()
    extra_sections: tuple[str, ...] = ()
    empty_sections: tuple[str, ...] = ()
    canonicalized: bool = False
    preamble: bool = False
    headings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_status not in (
                SCHEMA_STATUS_EXACT, SCHEMA_STATUS_SOFT_FALLBACK):
            raise ValueError(
                f"schema_status 非法: {self.schema_status!r}"
                f"（只允许 {SCHEMA_STATUS_EXACT}/"
                f"{SCHEMA_STATUS_SOFT_FALLBACK}）")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("摘要结果正文必须是非空字符串")


@dataclasses.dataclass(frozen=True)
class SummaryCheck:
    """摘要输出分类结果（C1；C2 消费 `schema_status`/诊断字段）。

    `text is None` ⇔ hard invalid（调用方 fail-closed），包括
    `hard_error="non_summary"`：输出没有任何二级 heading/section。否则
    `text` 为可接受摘要——exact 时是归一后的文本，soft_fallback 时是
    **保留的原文**。
    """

    text: str | None
    schema_status: str | None = None
    missing_sections: tuple[str, ...] = ()
    extra_sections: tuple[str, ...] = ()
    empty_sections: tuple[str, ...] = ()
    canonicalized: bool = False
    preamble: bool = False
    headings: tuple[str, ...] = ()
    hard_error: str = ""

    def accepted_result(self) -> SummaryResult | None:
        """hard invalid → None；否则生成摘要器结果（C2 单源转换）。"""
        if self.text is None:
            return None
        return SummaryResult(
            text=self.text,
            schema_status=str(self.schema_status),
            missing_sections=self.missing_sections,
            extra_sections=self.extra_sections,
            empty_sections=self.empty_sections,
            canonicalized=self.canonicalized,
            preamble=self.preamble,
            headings=self.headings,
        )


def _heading_candidates(lines: list[str]) -> dict[int, tuple[int, str]]:
    """行号 → (heading 级别, 标题)；跳过 fenced code block。"""
    candidates: dict[int, tuple[int, str]] = {}
    fence = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if stripped.startswith("```") or stripped.startswith("~~~"):
            fence = stripped[:3]
            continue
        if not line.startswith("#"):
            continue
        match = _SUMMARY_HEADING_RE.match(line)
        if match is None:
            continue
        title = match.group(2).strip()
        if title:
            candidates[index] = (len(match.group(1)), title)
    return candidates


def canonicalize_summary_headings(text: str) -> str:
    """只归一已知 heading 的层级/大小写/空白/固定本地化别名（C1）。

    - 已知二级 heading 一律写成规范英文标题；
    - 文档完全没有二级 heading 时，已知三级 heading 提升为二级；
    - 存在二级骨架时，正文内部 ``###`` 不提升；
    - 未知标题不升级、不改写。
    """
    lines = text.splitlines()
    candidates = _heading_candidates(lines)
    has_level2 = any(level == 2 for level, _ in candidates.values())
    for index, (level, title) in candidates.items():
        canonical = _SUMMARY_HEADING_BY_KEY.get(_summary_heading_key(title))
        if canonical is None:
            continue
        if level == 2 or (level == 3 and not has_level2):
            lines[index] = canonical
    return "\n".join(lines)


def _summary_sections(text: str) -> tuple[list[str], list[str]]:
    """解析二级标题与各自正文（跳过 fenced code block）。"""
    lines = text.splitlines()
    candidates = _heading_candidates(lines)
    items: list[tuple[int, str]] = []
    for index, (level, title) in sorted(candidates.items()):
        if level != 2:
            continue
        canonical = _SUMMARY_HEADING_BY_KEY.get(_summary_heading_key(title))
        items.append((index, canonical or f"## {' '.join(title.split())}"))
    headings = [heading for _, heading in items]
    bodies: list[str] = []
    for pos, (index, _) in enumerate(items):
        end = items[pos + 1][0] if pos + 1 < len(items) else len(lines)
        bodies.append("\n".join(lines[index + 1:end]))
    return headings, bodies


def _starts_with_goal(text: str) -> bool:
    stripped = text.lstrip()
    if not stripped:
        return False
    return stripped.splitlines()[0].strip() == SUMMARY_HEADINGS[0]


def validate_summary_output(text: Any, *, finish_reason: str = "",
                            tool_calls: Any = None,
                            output_tokens: int | None = None,
                            max_output_tokens: int | None = None) -> SummaryCheck:
    """校验并分类 checkpoint 摘要输出（C1；单源）。

    hard invalid（`text is None`）：非 stop/length 终止、toolCall/unknown
    文本、非字符串、空/纯空白、输出 token 超出上限，以及**完全没有任何
    二级 heading/section**（`non_summary`——普通回答/agents 编排文本通常
    0 个 section，不属于摘要协议输出）。其余输出一律接受：

    - exact：8 段规范标题、顺序正确、全部非空、无 preamble；
    - soft_fallback：至少 1 个二级 heading/section（1–7 个均可，不要求
      官方标题）——缺失/额外/顺序/层级/大小写/空白/本地化别名/
      preamble/空 section——保留原文，不自动补 section/内容。

    结构判定只区分“0 个 section”与“非 0 个 section”，**不**设置段数质量
    评分（无 6 段/4 段+标签门槛）。已知 heading 的无损格式归一
    （`canonicalize_summary_headings`）先于 exact 判定；归一后仍非 exact
    ⇒ soft，不拒绝。本函数**不截断、不重试、不做 JSON fallback**。
    """
    reason = str(finish_reason or "").strip().lower()
    if reason not in _SUMMARY_VALID_FINISH_REASONS:
        return SummaryCheck(text=None, hard_error="finish_reason")
    if tool_calls:
        return SummaryCheck(text=None, hard_error="tool_call")
    if (isinstance(output_tokens, int) and isinstance(max_output_tokens, int)
            and max_output_tokens > 0 and output_tokens > max_output_tokens):
        return SummaryCheck(text=None, hard_error="over_output")
    if not isinstance(text, str):
        return SummaryCheck(text=None, hard_error="non_string")
    body = text.strip()
    if not body:
        return SummaryCheck(text=None, hard_error="empty")
    if any(marker in body.lower() for marker in _SUMMARY_TOOLCALL_MARKERS):
        return SummaryCheck(text=None, hard_error="tool_call")

    canonical = canonicalize_summary_headings(body)
    headings, bodies = _summary_sections(canonical)
    if not headings:
        # 0 个二级 heading/section：输出根本没有进入摘要协议（普通回答/
        # agents 编排文本/自定义 agent 自然语言）。fail-closed，不写事件、
        # 不改上下文、不显示“压缩完成”。
        return SummaryCheck(text=None, hard_error="non_summary")
    expected = list(SUMMARY_HEADINGS)
    missing = tuple(heading for heading in expected
                    if heading not in headings)
    extra: list[str] = []
    for heading in headings:
        if (heading not in expected or headings.count(heading) > 1) \
                and heading not in extra:
            extra.append(heading)
    empty_sections = tuple(
        heading for heading, section_body in zip(headings, bodies)
        if not section_body.strip())
    preamble = not _starts_with_goal(canonical)
    exact = headings == expected and not empty_sections and not preamble
    if exact:
        return SummaryCheck(
            text=canonical,
            schema_status=SCHEMA_STATUS_EXACT,
            canonicalized=canonical != body,
            headings=tuple(headings),
        )
    return SummaryCheck(
        text=body,
        schema_status=SCHEMA_STATUS_SOFT_FALLBACK,
        missing_sections=missing,
        extra_sections=tuple(extra),
        empty_sections=empty_sections,
        canonicalized=canonical != body,
        preamble=preamble,
        headings=tuple(headings),
    )


def summary_output_budget(*, context_window: int, output_cap: int | None,
                          input_text: str) -> int | None:
    """checkpoint 摘要输出预算（PLAN-000428 C3；core 单源）。

    `max_tokens = min(model_max_output, context_window - estimated_input
    - SUMMARY_OUTPUT_SAFETY_TOKENS)`。

    Args:
        context_window: 目标模型上下文窗口（0/未知 = 不做上下文约束）
        output_cap: 模型/显式配置的输出上限（None = 端点默认，不发明上限）
        input_text: 本次请求的完整 prompt 文本（估算输入 token）

    Returns:
        - `None`：无模型/显式输出上限——沿用端点默认（不把 4096 当硬上限）；
        - `0`：上下文放不下本次输入——调用方 fail-closed（不截断摘要）；
        - `>0`：本次请求的 `max_tokens` 上限。
    """
    if output_cap is None or int(context_window or 0) <= 0:
        return output_cap
    available = (int(context_window) - estimate_tokens(input_text)
                 - SUMMARY_OUTPUT_SAFETY_TOKENS)
    if available <= 0:
        return 0
    return min(int(output_cap), available)


def _fold_weight(turn: Turn) -> int:
    """折叠权重（**逐轮自身内容量**——排序专用，非预算判定）。

    **口径单源 = `core/token_estimate.estimate_turn_tokens`**（2026-10-18 口径
    修复）。三个消费方要的都是"**该轮自身占多少 token**"：

    - tail 走向：保留该轮**要多花多少预算**（= 它自身的内容）；
    - 折叠经济性：折掉该轮**能省多少**（= 它自身的内容）；
    - pinned 判定：该用户消息**自身**是否够小。

    ⇒ 权重必须是**逐轮内容量**，且同一列表内**量纲一致**（可比才可排序）。

    此前"实计优先"读 Turn 上的调用级聚合——那只是该回合所有 LLM 调用
    之和且只挂在回合末 assistant 上：某会话末轮权重实测 **2043260**
    （≈ 该会话累计 2.0M），而它自身内容仅 ~40 token ⇒ 与其余轮估算值
    **量纲不一致**，排序失去意义。UsageLedger 只保留真实计费，不再挂
    Turn；逐轮权重只能 = 该轮自身内容量。

    **不参与压缩触发**（触发只信 `CompactionPolicy.api_input`——真实实计）。
    """
    return estimate_turn_tokens(turn)


class Summarizer:
    """摘要协议——侧加载接口。

    设计原理：
    - 使用协议定义接口，支持自定义摘要策略
    - 用户可以子类化实现自定义摘要逻辑
    - 失败时返回 None，调用方 fail-closed
    - 成功时返回 `SummaryResult`（正文 + `schema_status`——C2 单源）

    使用示例：
        >>> class MySummarizer(Summarizer):
        ...     def summarize(self, messages, instructions="") -> SummaryResult | None:
        ...         return SummaryResult(
        ...             "custom summary", SCHEMA_STATUS_SOFT_FALLBACK)

    Capability flags（0.43.1）：
    - `supports_session_prefix`：实现是否**实际消费** `session` 前缀。
      默认 True 保留旧子类行为；明确忽略 `session` 的实现必须覆盖为 False
      （否则 `last_compaction["injected"]` 会误报）。
    - `supports_event_context`：实现是否接受 `event_context=` side-call
      审计上下文。默认 False；core `LLMSummarizer` 为 True。
    """

    supports_session_prefix: bool = True
    supports_event_context: bool = False

    def summarize(self, messages: list[dict], instructions: str = "",
                  *, session: dict | None = None,
                  event_context: Any = None) -> SummaryResult | None:
        """生成摘要。

        Args:
            messages: 待摘要的消息列表
            instructions: 额外指令
            session: **会话真前缀**（注入式压缩）——`{"messages": [...],
                "tools": [...]}`。提供时，摘要请求应**复用该前缀**（字节
                不变 ⇒ 供应商缓存命中）；None ⇒ 隔离请求（旧行为）。
                依据：deepseek-harness `summarizer.ts:25-31`（真前缀论证）
                + codex `compact.rs`（"preserve cache"）。自定义实现可忽略。

        Returns:
            `SummaryResult`（摘要文本 + exact/soft_fallback 结构状态）；
            返回 None/空/非字符串/非法结构状态即视为失败，_compact
            fail-closed，不修改上下文。
        """
        return None


#: 压缩域配置面 `[compaction] no_response_timeout_s` 使用模块顶部单源
#: `DEFAULT_NO_RESPONSE_TIMEOUT_S`（0 非法，不是"不限"）。


class LLMSummarizer(Summarizer):
    """LLM 摘要器——默认实现。

    设计原理：
    - 调用 LLM 生成结构化摘要（参考 Reasonix summarySystemPrompt）
    - 失败时返回 None，调用方 fail-closed
    - 简化工具结果和助手消息以减少 Token 使用
    - **inactivity 保护**：供应商连续 no_response_timeout_s 无任何数据
      ⇒ 中止请求（SDK/httpx read timeout——每次数据块到达即重置）；
      持续 token 不做 wall-clock 截断；不使用线程/future（无 detached 后台请求）

    使用场景：
    - 默认的摘要实现
    - 需要高质量摘要的场景
    """

    # 0.43.1：本实现**不消费** session（自建独立摘要请求）；不得被
    # 计为实际复用前缀。event_context 由 _compact 按调用传入。
    supports_session_prefix = False
    supports_event_context = True

    def __init__(self, llm_client: Any, summary_prompt: str | None = None,
                 no_response_timeout_s: float | None = None) -> None:
        """使用 LLM 客户端初始化。

        Args:
            llm_client: 具有 stream() 方法的客户端
            summary_prompt: 自定义摘要系统提示词（None = 默认 SUMMARY_SYSTEM_PROMPT；
                可定制摘要风格，如中文版/教学版/生产详尽版）
            no_response_timeout_s: 供应商无响应/连接挂起 inactivity 秒
                （None = `DEFAULT_NO_RESPONSE_TIMEOUT_S`；由装配方经
                `[compaction] no_response_timeout_s` 传入——内核不读配置）
        """
        self._llm = llm_client
        self._summary_prompt = summary_prompt or SUMMARY_SYSTEM_PROMPT
        self.no_response_timeout_s = (
            DEFAULT_NO_RESPONSE_TIMEOUT_S
            if no_response_timeout_s is None else float(no_response_timeout_s))
        if self.no_response_timeout_s <= 0:
            raise ValueError(
                "no_response_timeout_s 必须 > 0（秒）——"
                f"实际 {self.no_response_timeout_s!r}")

    def update_summary_prompt(self, summary_prompt: str | None) -> None:
        """运行期更新摘要系统提示词（2026-08-19——6.3 待办落地——预设切换用）。

        摘要调用 = 独立 LLM 请求（与主会话请求分离——system 独立）——
        摘要结果经 user 通道注入主会话（typed `kind="compaction"` 标记）——
        运行期更新零缓存影响（理论链：独立请求无前缀连续性 + user 注入）。

        Args:
            summary_prompt: 新摘要提示词（None/空 = 无操作——保持现状）
        """
        if summary_prompt:
            self._summary_prompt = summary_prompt

    def summarize(self, messages: list[dict], instructions: str = "",
                  *, session: dict | None = None,
                  event_context: Any = None) -> SummaryResult | None:
        """调用 LLM 生成摘要。

        设计原理：
        - 构建摘要请求，包含系统提示词（可自定义，见 __init__）
        - 简化工具结果和助手消息
        - 截断长消息以减少 Token 使用
        - **同一 inactivity 语义**：流式消费任意数据块即重置计时；
          连续无数据超过阈值 ⇒ 中止请求（无后台线程继续）

        Args:
            messages: 待摘要的消息列表
            instructions: 额外指令
            session: 会话真前缀（**本实现忽略**——内核默认摘要器自建
                system 提示词与请求；注入式复用由产品通道 C 适配器实现）
            event_context: 可选 side-call 审计上下文（由 _compact 传入；
                产品通道 C 使用自己的 service 接线，不传本参数）

        Returns:
            `SummaryResult`（正文 + exact/soft_fallback）；失败时返回 None
        """
        try:
            # 构建摘要请求：system（checkpoint 提示词）+ 单条 user（待折叠
            # 数据）。序列化单源 = `render_fold_turns`（tool_calls/多工具结果/
            # 媒体占位/去 reasoning 与产品通道完全一致；reasoning 不再进入）。
            text = render_fold_turns(messages, instructions)
            summary_messages = [
                {"role": "system", "content": self._summary_prompt},
            ]
            if text.strip():
                summary_messages.append({"role": "user", "content": text})

            # 0.43.1：event_context 由 _compact 按调用传入（不存实例状态，
            # 避免 clone/并发共享旧 context）；缺省 None 不写审计事件。
            _ctx = event_context
            _req = None
            if _ctx is not None:
                _adapter = getattr(self._llm, "adapter", None)
                _req = _ctx.append_request_intent(
                    summary_messages, None,
                    model=str(getattr(_adapter, "model", "") or ""),
                    generation={"spec": "compaction"})
            # 流式消费；inactivity 由传输层 read timeout 执行（原始数据块
            # 到达即重置），LLMClient 按本次请求下发同值 timeout。
            content, _tool_calls, usage, _reasoning, _finish = collect_stream(
                self._llm.stream(
                    summary_messages,
                    no_response_timeout_s=self.no_response_timeout_s),
                reject_unknown_types=True)
            if _ctx is not None and _req is not None:
                _ctx.append_model_result(
                    request_id=str(_req.get("call_id") or ""),
                    name="compaction",
                    model=str(getattr(getattr(self._llm, "adapter", None),
                                      "model", "") or ""),
                    usage=usage)
            check = validate_summary_output(
                content, finish_reason=_finish, tool_calls=_tool_calls,
                output_tokens=getattr(usage, "output_tokens", None),
                max_output_tokens=getattr(
                    getattr(self._llm, "adapter", None),
                    "max_output_tokens", None))
            if check.text is None:
                warnings.warn(
                    "[压缩] 摘要输出不符合 checkpoint 硬契约"
                    f"（{check.hard_error}；finish_reason={_finish!r}）"
                    "——本次压缩 fail-closed",
                    RuntimeWarning)
                return None
            return check.accepted_result()
        except NoResponseTimeout as exc:
            # 无响应/挂起：请求已中止；不写 result、不更新 ledger、不改上下文
            warnings.warn(
                f"[压缩] 摘要供应商无响应（{exc}）"
                "——本次压缩 fail-closed", RuntimeWarning)
            return None
        except Exception as exc:
            # C5 2026-09-16：失败可见（不静默降级，
            # 策略不变；warnings 默认按调用点去重——不刷屏）
            warnings.warn(
                f"[压缩] LLM 摘要失败（{type(exc).__name__}: {exc}）"
                "——本次压缩 fail-closed", RuntimeWarning)
            return None


# ============================================================
# 压缩策略默认值（**唯一声明点**——2026-10-16 单源收口）
# ============================================================
# 为什么在这里：同一批数字此前声明在 5 处（本模块 `CompactionPolicy.__init__`
# 默认值 / `orch/bootstrap.BuildConfig` / `product/orch/config.SessionConfig` /
# 同文件 `resolve_session_config` 解析器 / `RuntimeConfig`），改一处不改其余
# ⇒ 静默漂移（`product/orch/config.py` 自述"数值默认唯一来源是域代码"却未遵守）。
# 平台层与产品层都依赖 core ⇒ 本模块的**模块级**常量是唯一合法单源。
# 为什么是模块级而不是类属性：三层都要在**导入期**（dataclass 字段默认值）
# 求值，类属性引用需等类定义完成才可用。
#: 三档触发比例：soft 只置标记（不压缩）/ hard 执行摘要 / force 跳过经济性检查。
#: 出处：Reasonix `agent/compact.go` 的 50/80/90 三档（模块 docstring 同源）。
DEFAULT_SOFT_RATIO = 0.5
DEFAULT_HARD_RATIO = 0.8
DEFAULT_FORCE_RATIO = 0.9
#: 自动/手动路径逐字保留的额外尾部 token 预算。
#: **0 = 不追加额外 tail**（不是“无限 tail”）：只保留 `tail_turns` 指定的
#: 完整回合。>0 时在 `tail_turns` 基础上向前吸收完整回合，直到预算用完；
#: 永远不会削减 `tail_turns` 的基础回合。
DEFAULT_TAIL_TOKENS = 0
#: 逐字保留的**回合数**（1 回合 = 一条 user 及其后的 assistant/tool）。
#: 出处：对齐 kilo/MiMo 的 `tail_start_id`；2 = 一个完整往返 + 一条新 user。
#: **0 = 不保留额外历史完整回合**，只保留当前在途回合 `S`（见 `_compact`）。
DEFAULT_TAIL_TURNS = 2
#: 折叠区 user 消息的保留策略：all / recent / none。
DEFAULT_PINNED_USER_POLICY = "recent"
#: `recent` 策略保留的最近 user 消息条数（不是回合数）。
DEFAULT_PINNED_USER_RECENT = 10
# —— 以下四项此前无出处/不可配（2026-10-16 审计），现提为配置面（默认值不变）——
#: 折叠**经济性下限**（tokens）：可折叠量低于此值 ⇒ 自动路径不压缩。
#: 默认 **0**（任何可折叠量都值得压）——2026-10-19 用户裁定：**压不压由用户的
#: 意愿决定，harness 不做额外决定**。此前为 400（"收益抵不上一次摘要调用与
#: 缓存重建的代价"），但小步增量会话会因此长期不压缩、上下文持续上涨。
#: 想恢复旧行为的用户显式配 `[compaction] economy_min_tokens = 400`。
DEFAULT_ECONOMY_MIN_TOKENS = 0
#: pinned 用户消息的单条 token 上限（超过 ⇒ 交给摘要）。
#: **0 = 不限**（2026-10-19 用户裁定——对齐平台「0 = 不限制」惯例）。
#: 此前语义是「0 = 不 pin」（= 任何用户消息都可被摘要）——已**反转**：想恢复
#: 旧行为不再有配置表达（"减少保护"不是本项目要服务的场景）。
#: 出处：Reasonix `pinnedPrefixLen`（原值 1500 ≈ 用户一段话的长度上限）。
DEFAULT_PINNED_USER_TOKENS = 0
#: pinned 预算的**窗口占比上限**。
#: **0 = 不限**（2026-10-19 用户裁定——与上一项配套放宽）。
#: 出处：Reasonix `pinnedFirstUserWindowFrac`——小窗口下固定上限可能占窗口过大
#: ⇒ 压缩无意义，故取 min(固定上限, window * 本比例)。⚠ 置 0 后 pinned 不再受
#: 窗口约束：若会话以用户消息为主，压缩可能收效有限（需收紧时显式配 >0）。
DEFAULT_PINNED_WINDOW_FRAC = 0.0
#: tail 预算的**窗口占比上限**。
#: 出处：Reasonix `planCompaction`——tail 预算 = min(tail_tokens, window *
#: 本比例)；否则小窗口下 tail 预算可能超过整个窗口 ⇒ 压缩永不触发。
DEFAULT_TAIL_WINDOW_FRAC = 0.5

#: **压缩防抖上限**：连续 N 次压缩后真实值仍 ≥ hard ⇒ 暂停压缩，直到回落。
#: 默认 **0 = 不限**（2026-10-19 用户裁定）——此前硬编码 2，一旦触发即**闩锁**
#: （`_stuck` 只在实计回落到 hard 以下才解除，而压缩正是让实计回落的手段 ⇒
#: 停止压缩后实计再也回不去，形成**永久停压**：源码注释自述实测上下文涨到
#: 194.3K/262.1K、0 次压缩）。想恢复旧行为的用户显式配
#: `[compaction] max_consecutive_compactions = 2`。
DEFAULT_MAX_CONSECUTIVE_COMPACTIONS = 0


def inflight_start(turns: list[Turn]) -> int:
    """当前在途回合起点（最后一个完成边界之后的连续后缀）。

    完成边界（任一）：
    - 已完成 assistant（无 tool_calls）；
    - compaction marker（`Turn.kind == COMPACTION_KIND`）——系统在压缩点
      写入的已完成边界，**不是**用户发言、也**不是**在途回合的起点。

    活动起点 = max(最后 completed assistant, 最后 compaction marker) 之后。
    只“跳过 marker 文本”不够：若 marker 落在最后 completed assistant 之后
    （marker 之后的 user 尚无回答），不把 marker 当边界会把已经完成的
    压缩点误算进在途后缀，`apply_compaction` 的 tail 覆盖检查随之误判
    （真实缺陷：已压缩会话 + 在途回合的 `/compact` 抛 ContextWindowError）。

    当前 user、未闭合的 assistant.tool_calls/tool 批次、以及其后的通知都
    留在 S；普通 assistant 最终文本之后没有 S（空闲压缩 = summary-only
    候选）。单源：压缩策略与模型窗口活动回合保护共用。
    """
    boundary = 0
    for i, turn in enumerate(turns):
        if turn.role == "assistant" and not turn.has_tool_calls:
            boundary = i + 1
        elif _is_compaction_turn(turn):
            boundary = i + 1
    return boundary


class CompactionPolicy:
    """上下文压缩策略——保留最近 N 轮 + 将旧轮次压缩为摘要。

    设计来源：Reasonix agent/compact.go

    触发级别：
    - 50% 软压缩：置软压缩标志（防重复）——不执行压缩（无对外报告事件——
    2026-08-19 注释修正）
    - 80% 硬压缩：执行 LLM 摘要，hard invalid 时本次不压缩（fail-closed）
    - 90% 强制压缩：跳过经济性检查

    保留策略（参考 Reasonix pinnedPrefixLen）：
    - 系统消息：始终保留
    - 小用户消息（`[compaction] pinned_user_tokens` 限额内；**默认 0 = 不限**）：
      逐字保留（用户事实不会因摘要丢失）
- 之前的摘要：作为 previous summary 送入新摘要（活动视图只保留最新摘要；旧事件保留可回放/回滚）
    - 最近尾部：逐字保留

    侧加载：用户可以传递自定义 Summarizer 替换默认 LLM 摘要。

    防卡死机制：
    - 连续 2 次压缩后仍超过阈值则暂停压缩
    - 避免无限循环压缩
    """

    #: 兼容别名（默认值**单源** = 模块级 `DEFAULT_*` 常量；生效值 = `__init__`
    #: 参数——2026-10-16 单源收口，此处不再写字面量）
    SOFT_RATIO = DEFAULT_SOFT_RATIO
    HARD_RATIO = DEFAULT_HARD_RATIO
    FORCE_RATIO = DEFAULT_FORCE_RATIO
    MAX_PINNED_USER_TOKENS = DEFAULT_PINNED_USER_TOKENS
    # 参考 Reasonix pinnedFirstUserWindowFrac：保留的"小用户消息"同时受
    # 窗口比例上限约束（小窗口下 1500 tokens 可能占窗口过大，导致压缩无意义）
    PINNED_USER_WINDOW_FRAC = DEFAULT_PINNED_WINDOW_FRAC

    def __init__(
        self,
        max_tokens: int = 128000,
        tail_tokens: int = DEFAULT_TAIL_TOKENS,
        tail_turns: int = DEFAULT_TAIL_TURNS,
        summarizer: Summarizer | None = None,
        llm_client: Any = None,
        soft_ratio: float = DEFAULT_SOFT_RATIO,
        hard_ratio: float = DEFAULT_HARD_RATIO,
        force_ratio: float = DEFAULT_FORCE_RATIO,
        summary_prompt: str | None = None,
        prefix_provider: Any = None,
        economy_min_tokens: int = DEFAULT_ECONOMY_MIN_TOKENS,
        pinned_user_policy: str = DEFAULT_PINNED_USER_POLICY,
        pinned_user_recent: int = DEFAULT_PINNED_USER_RECENT,
        pinned_user_tokens: int = DEFAULT_PINNED_USER_TOKENS,
        pinned_window_frac: float = DEFAULT_PINNED_WINDOW_FRAC,
        tail_window_frac: float = DEFAULT_TAIL_WINDOW_FRAC,
        max_consecutive_compactions: int = DEFAULT_MAX_CONSECUTIVE_COMPACTIONS,
        no_response_timeout_s: float = DEFAULT_NO_RESPONSE_TIMEOUT_S,
        usage_provider: Any = None,
        event_context: Any = None,
    ) -> None:
        """初始化压缩策略。

        Args:
            max_tokens: 最大上下文 Token 数
            tail_tokens: 在 `tail_turns` 基础上额外逐字保留的 Token 预算；
                **0 = 不追加额外 tail**（不是无限 tail）
            tail_turns: 逐字保留最近 N 个**回合**；**0 = 只保留当前在途回合 S**
                （自动/手动同一语义）
            summarizer: 自定义摘要器（如果提供 llm_client 则默认为 LLMSummarizer）
            llm_client: 默认摘要器的 LLM 客户端
            soft_ratio: 软警告阈值（0.0-1.0）
            hard_ratio: 硬压缩阈值（0.0-1.0）
            force_ratio: 强制压缩阈值（0.0-1.0）
            summary_prompt: 自定义摘要系统提示词（None = 默认；仅默认摘要器生效）
            prefix_provider: **会话真前缀提供者**（注入式压缩，D1）——无参
                回调，返回 `{"messages": [...], "tools": [...]}`（会话当前
                请求的 system+消息与工具面）。提供时压缩摘要请求**复用**该
                前缀（缓存命中——修 B1）；None ⇒ 隔离请求（旧行为）。
                由 AgentLoop 在压缩前注入（见 `core/loop.py`）。
            economy_min_tokens: 折叠**经济性下限**（`[compaction]
                economy_min_tokens`；0 = 任何可折叠量都值得压）——自动路径
                下可折叠量低于此值则不压缩（显式 `/compact` 不受约束）
            pinned_user_policy: 折叠区 user 消息保留策略（all / recent / none）
            pinned_user_recent: `recent` 策略保留的最近 user 消息条数
            pinned_user_tokens: 逐字保留的**单条用户消息** token 上限
                （`[compaction] pinned_user_tokens`；**0 = 不限**——
                2026-10-19 用户裁定反转语义，原"0 = 不 pin"已取消）
            pinned_window_frac: pinned 预算的**窗口占比上限**
                （`[compaction] pinned_window_frac`；**0 = 不限**）
            tail_window_frac: tail 预算的**窗口占比上限**
                （`[compaction] tail_window_frac`）
            max_consecutive_compactions: 压缩**防抖上限**（`[compaction]
                max_consecutive_compactions`；**0 = 不限**）——连续这么多次
                压缩后实计仍 ≥ hard 才暂停压缩。0 ⇒ 从不防抖（只要越过 hard
                就继续尝试压缩）
            no_response_timeout_s: 供应商无响应/连接挂起 inactivity 秒
                （`[compaction] no_response_timeout_s`；默认
                `DEFAULT_NO_RESPONSE_TIMEOUT_S`=180）。每收到任意 token/
                数据块重置，不累计总时长；连续无数据超过阈值才中止。
                ⚠ 必须 > 0（0 非法，不是"不限"）
        """
        self.max_tokens = max_tokens
        self.tail_tokens = tail_tokens
        self.tail_turns = tail_turns
        # M1.1：内核 fallback 摘要调用的 request/result 事件上下文
        # （产品路径通常注入 SystemModelSummarizer；此路径保证自定义/内核调用
        # 也不留盲窗）。
        self.event_context = event_context
        self.summarizer = summarizer or (
            LLMSummarizer(
                llm_client, summary_prompt=summary_prompt,
                no_response_timeout_s=no_response_timeout_s) if llm_client
            else Summarizer()
        )
        self.soft_ratio = soft_ratio
        self.hard_ratio = hard_ratio
        self.force_ratio = force_ratio
        # 2026-10-16：四项此前硬编码的决策参数（现可配；默认值单源 = 模块常量）
        self.economy_min_tokens = int(economy_min_tokens)
        self.pinned_user_policy = str(pinned_user_policy)
        self.pinned_user_recent = int(pinned_user_recent)
        self.pinned_user_tokens = int(pinned_user_tokens)
        self.pinned_window_frac = float(pinned_window_frac)
        self.tail_window_frac = float(tail_window_frac)
        #: 防抖上限（0 = 不限）——2026-10-19 用户裁定默认 0；见模块常量注释
        self.max_consecutive_compactions = int(max_consecutive_compactions)
        #: 摘要供应商无响应/连接挂起阈值（秒）——inactivity；见模块常量注释
        self.no_response_timeout_s = float(no_response_timeout_s)
        self._soft_noticed = False
        self._consecutive = 0
        self._stuck = False
        #: 结构性放弃原因（`COMPACT_SKIP_REASONS` 之一；空 = 无）——实计已越
        #: hard 却压不动时置位，供调用方**一次性可见上报**（2026-10-18）。
        self.stuck_reason = ""
        # 2026-08-24（压缩视图回滚）：压缩点序号——每次压缩 +1——
        # typed `index` 字段（视图确定性：同压缩点 → 同字节——回滚到压缩点后
        # 保留最近摘要——缓存复用——见 revert 逻辑）
        self._compaction_count = 0
        # 0.7.2（单轨化——用户定稿）：最近一次主调用的**单次实计 input**
        # （loop 每轮 done 回写 UsageLedger；resume 经 _seed_input 从持久化 UsageLedger
        # 回填）——**压缩判定的唯一决策源**（真实占比；无实计不决策——
        # 不猜测）。依据：供应商文档（图片等媒体 token 计入 usage 且有
        # 硬限——DeepSeek ≤1024/图；不存在"媒体悄悄撑爆"）。
        self.api_input: int | None = None
        #: api_input 来源（live=最近主调用 usage；seed=resume/策略重建回填；
        #: none=尚未获得实计）——只进审计/事件，不参与阈值。
        self.input_source: str = "none"
        #: 会话真前缀提供者（注入式压缩——由 AgentLoop 绑定；见 `_compact`）
        self.prefix_provider = prefix_provider
        #: 最近一次压缩的**摘要正文**（模型响应；失败时为 None）
        #: ——仅供展示（`/compact` 打印）；**不参与任何决策**。
        self.last_summary: str | None = None
        # P1-4 2026-10-21：UsageLedger 唯一种子源（loop 注入——返回 Usage|None）
        self.usage_provider: Any = usage_provider
        self.last_compaction: dict[str, Any] = {}
        #: 实际压缩尝试观察者（T2/PLAN-000454——产品 T5 映射 sys_internal 的
        #: 接线点）。实现两个可选方法：
        #: `on_compaction_start(attempt)` /
        #: `on_compaction_end(attempt, result)`；None = 不观察（零行为变化）。
        self.attempt_observer: Any = None
        #: start 已发、等待 Loop finalize 的 actual attempt（None = 无未决尝试）。
        #: 未触发/soft/结构性跳过保持 None——不存在伪 start。
        self.pending_attempt: CompactionAttempt | None = None

    def set_attempt_observer(self, observer: Any) -> None:
        """注入/清除实际压缩尝试观察者（产品层接线；None = 关闭）。

        观察者异常一律隔离（不影响压缩 fail-closed 结果，也不吞 end）。
        """
        self.attempt_observer = observer

    def _notify_attempt(self, hook: str, *args: Any) -> None:
        """调用观察者钩子——异常隔离（观察不是压缩本体的一部分）。"""
        observer = self.attempt_observer
        if observer is None:
            return
        fn = getattr(observer, hook, None)
        if not callable(fn):
            return
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 —— 观察者失败不得改变压缩
            warnings.warn(
                f"[压缩] attempt observer {hook} 失败（已隔离——"
                f"不影响压缩结果）: {type(exc).__name__}: {exc}",
                RuntimeWarning)

    def _begin_attempt(self) -> CompactionAttempt:
        """创建 operation 身份并同步发 start（只在真正进入摘要前调用）。"""
        attempt = CompactionAttempt(
            operation_id=f"cmp-{uuid.uuid4().hex}",
            started_at=_utc_now_iso(),
            started_mono=time.monotonic(),
            index=self._compaction_count + 1,
            max_tokens=int(self.max_tokens),
            api_input=(int(self.api_input)
                       if self.api_input is not None else None),
            input_source=str(self.input_source or "none"),
        )
        self.pending_attempt = attempt
        self._notify_attempt("on_compaction_start", attempt)
        return attempt

    def finalize_compaction_attempt(
        self, *, status: str, stage: str = "", error_code: str = "",
        context_changed: bool = False,
        summary_event_id: str | None = None,
        tail_count: int | None = None,
    ) -> None:
        """Loop 专用：apply/persist/projection 全部结束后 finalize end（D1）。

        status/stage/context_changed 必须来自 Loop 的真实事务结果；本方法
        不推断成功、不补发 end（无未决 attempt = no-op）。`succeeded` 仅当
        全链成功；summary/apply/persist/projection 失败必须传 `failed` 与
        真实 stage，禁止提前 success。
        """
        attempt = self.pending_attempt
        if attempt is None:
            return
        if status not in COMPACTION_ATTEMPT_LIVE_END_STATUSES:
            raise ValueError(
                f"未知 compaction attempt end status: {status!r}"
                f"（合法：{COMPACTION_ATTEMPT_LIVE_END_STATUSES}）")
        if stage and stage not in COMPACTION_ATTEMPT_STAGES:
            raise ValueError(
                f"未知 compaction attempt stage: {stage!r}"
                f"（合法：{COMPACTION_ATTEMPT_STAGES}）")
        if status == "succeeded" and stage:
            raise ValueError("succeeded 不得携带失败 stage")
        self.pending_attempt = None
        elapsed = time.monotonic() - attempt.started_mono
        result = CompactionAttemptResult(
            status=status,
            stage=stage,
            error_code=error_code,
            context_changed=bool(context_changed),
            summary_event_id=summary_event_id,
            tail_count=tail_count,
            duration_ms=max(0, int(round(elapsed * 1000))),
            finished_at=_utc_now_iso(),
        )
        self._notify_attempt("on_compaction_end", attempt, result)

    def update_summary_prompt(self, summary_prompt: str | None) -> None:
        """运行期更新摘要系统提示词（2026-08-19——6.3 待办落地——预设切换用）。

        委托给默认摘要器（LLMSummarizer——持有提示词）；自定义 Summarizer
        无此能力（摘要提示词由自定义实现决定——诚实跳过）。

        缓存影响（代码级确认——内核设计综合评估 6.3）：摘要调用 = 独立
        LLM 请求（system 独立于主会话——无前缀连续性）；摘要结果经 user
        通道注入主会话（typed `kind="compaction"` 标记）——零影响。

        Args:
            summary_prompt: 新摘要提示词（None/空 = 无操作——保持现状）
        """
        if not summary_prompt:
            return
        updater = getattr(self.summarizer, "update_summary_prompt", None)
        if updater is not None:
            updater(summary_prompt)

    def clone(self) -> "CompactionPolicy":
        """独立实例（子代理/新 loop——状态零共享，配置同源）。

        0.7.2（单轨化）：每 loop 必须独立状态（api_input/_stuck/
        _consecutive/_soft_noticed/_compaction_count）——父子共享同一实例
        会被子代理调用污染（api_input 互相覆盖、防抖误判）。摘要器共享
        引用（无状态；运行期提示词更新对已建实例零影响，新 clone 继承
        最新提示词）。
        """
        return CompactionPolicy(
            max_tokens=self.max_tokens,
            tail_tokens=self.tail_tokens,
            tail_turns=self.tail_turns,
            # prefix_provider **不继承**（它绑定到具体 loop 的 context/tools；
            # 新 loop 由 core/loop.py 自行注入——避免跨 loop 引用）
            summarizer=self.summarizer,
            soft_ratio=self.soft_ratio,
            hard_ratio=self.hard_ratio,
            force_ratio=self.force_ratio,
            # 2026-10-16：可配决策参数随配置复制——否则子代理/新 loop 的 clone
            # 静默退回默认（用户配了 `[compaction]` 却对子代理无效）
            economy_min_tokens=self.economy_min_tokens,
            pinned_user_policy=self.pinned_user_policy,
            pinned_user_recent=self.pinned_user_recent,
            pinned_user_tokens=self.pinned_user_tokens,
            pinned_window_frac=self.pinned_window_frac,
            tail_window_frac=self.tail_window_frac,
            max_consecutive_compactions=self.max_consecutive_compactions,
            no_response_timeout_s=self.no_response_timeout_s,
        )

    def maybe_compact(self, turns: list[Turn]) -> list[Turn] | None:
        """检查并执行压缩。返回压缩后的轮次列表或 None（无需压缩）。

        0.7.2 单轨化（用户定稿）：**真实 usage 是唯一决策源**。
        - 决策输入 = 上一次主调用回写的实计 input（api_input；loop 每轮
          done 回写；resume 经 _seed_input 从持久化 UsageLedger 回填）；
        - **无实计不决策**（首轮/等待首次响应——不猜测）；
        - 阈值全部按实计占比（soft 仅置标记；hard 执行；force 跳过经济性）；
        - 防抖（实计口径）：连续 `max_consecutive_compactions` 次压缩后真实值仍
          ≥ hard → 暂停本轮，直到真实值回落（**默认 0 = 不防抖**——2026-10-19
          用户裁定；不再用估算重估——口径单一）。

        Args:
            turns: 对话轮次列表

        Returns:
            压缩后的轮次列表，如果无需压缩返回 None
        """
        if self.max_tokens <= 0 or not turns:
            return None

        input_tokens = self.api_input
        if input_tokens is None:
            input_tokens = self._seed_input(turns)
        if input_tokens is None:
            return None

        soft = int(self.max_tokens * self.soft_ratio)
        hard = int(self.max_tokens * self.hard_ratio)
        force = int(self.max_tokens * self.force_ratio)

        # 低于 hard：回到安全区——状态重置（软标记按区间维护）
        if input_tokens < hard:
            self._consecutive = 0
            self._stuck = False
            self.stuck_reason = ""
            if input_tokens < soft:
                self._soft_noticed = False
            elif not self._soft_noticed:
                self._soft_noticed = True
            return None

        # 防抖：连续 N 次压缩后仍越 hard → 暂停（等待实计回落）。
        # N = 0（默认）⇒ **不防抖**：只要越过 hard 就继续尝试压缩
        # （2026-10-19 用户裁定——此前硬编码 2 会闩锁成永久停压，见常量注释）
        _debounce = self.max_consecutive_compactions
        if self._stuck or (_debounce > 0 and self._consecutive >= _debounce):
            self._stuck = True
            return None

        result, _reason = self._compact(turns, input_tokens >= force,
                                        observe=True)
        if result is None:
            # 结构性放弃**可见**（2026-10-18）：实计已越 hard 却压不动
            # （`nothing_older` / `nothing_foldable` / `below_economy`）此前
            # **完全静默** ⇒ "压缩永久失效"无人察觉（实测 40 轮长跑 ctx 涨到
            # 194.3K/262.1K、**0 次压缩**）。此处只**记录原因**；是否上报与
            # 去重由调用方决定（本模块不持有展示通道——内核零展示约定）。
            self.stuck_reason = _reason
            return None
        self._consecutive += 1
        self.stuck_reason = ""
        return result

    def _seed_input(self, turns: list[Turn]) -> int | None:
        """实计种子（resume/策略重建后的首次判定——不猜测）。

        P1-4 2026-10-21：唯一来源 = UsageLedger（loop 注入
        `usage_provider`）；**不再读 Turn.last_usage**。无则返回 None
        （等待首次响应）。
        """
        provider = self.usage_provider
        usage = provider() if callable(provider) else None
        if (usage is not None and getattr(usage, "input_tokens", 0)
                and not getattr(usage, "estimated", False)):
            self.api_input = int(usage.input_tokens)
            self.input_source = "seed"
            return self.api_input
        return None

    def _compact(self, turns: list[Turn], force: bool, *,
                 observe: bool = False) -> tuple[list[Turn] | None, str]:
        """执行压缩：system + summary + PinnedUser + R + S。

        设计来源：Reasonix compact() 函数

        设计原理：
        - T>0：R=最近 T 回合（T 为硬下界；不足 T 回合 ⇒ nothing_older）；
          tail_tokens 只向前扩完整回合；**R 向前延伸到覆盖整个在途回合 S**
          （S 起点 = `inflight_start(turns)`，marker 视为已完成边界）
        - T=0：R=[]；S=当前在途回合（最后完成边界之后的后缀）
        - PinnedUser 只从 F（R/S 之前）按 policy 选择，不参与摘要输入
        - 存在未闭合/损坏工具批次 ⇒ 结构拒绝（unclosed_batch），不发摘要请求
        - 尝试 LLM 摘要，失败时 fail-closed（不机械折叠）

        Args:
            turns: 对话轮次列表
            force: 是否强制压缩（跳过经济性检查）
            observe: 自动路径（maybe_compact）传 True——只有**真正进入摘要**
                的实际尝试才创建 operation 身份并发 start；结构性跳过/经济性
                跳过在任何 start 之前返回。手动 compact_now 不观察（source
                另立，T2 范围外）。

        Returns:
            `(压缩后的轮次, 原因)`——轮次为 `None` 时原因说明**结构性**阻塞点
            （`COMPACT_SKIP_REASONS` 之一——`no_turns` / `nothing_older` /
            `nothing_foldable` / `below_economy`；成功为空串）。命令层据此**如实陈述**，不替用户下
            "无需压缩"的判断（2026-10-16）。
        """
        # 分离系统消息和其他消息
        system_turns = [t for t in turns if t.role == "system"]
        # 分区输入（**标记不参与**——2026-10-19）：`tail_count` 是视图锚点的
        # 一半（另一半 = 标记自身在消息流里的位置），由消费方
        # typed CompactionEvent 按"摘要 + pinned + tail"投影
        # 全部"装配。标记在视图里恒由该函数**显式前置最近一个**（其余标记一律
        # 不进视图）⇒ 剔除后两侧同基准。
        other_turns = [t for t in turns
                       if t.role != "system" and not _is_compaction_turn(t)]

        if len(other_turns) < 2:
            return None, "no_turns"

        # 结构拒绝（必须在摘要请求之前）：未闭合/损坏工具批次无法建立
        # 压缩窗口（`apply_compaction` 同样 fail-closed）——不得先发摘要
        # 再在 apply 阶段失败。
        if _has_non_closed_batch(turns):
            return None, "unclosed_batch"

        # 活动回合起点（与 `apply_compaction` 同一基准）：marker 是已完成
        # 边界；system/marker 不参与分区 ⇒ 把完整 turns 坐标里的活动起点
        # 换算到 `other_turns` 坐标（同序过滤，等价于计数）。
        active_start = sum(
            1 for turn in turns[:inflight_start(turns)]
            if turn.role != "system" and not _is_compaction_turn(turn))

        # 分区（自动/手动统一）：
        # - T>0：R = 最近 T 个完整回合；tail_tokens>0 时只向前追加完整回合，
        #   不削减 R_base。**tail 必须完整覆盖在途回合 S**——T 是额外保留
        #   的下界，不是把 S 前半折进摘要的依据（否则 S 被部分折叠，apply
        #   的 tail 覆盖守卫必然拒绝）。
        # - T=0：R=[]；S = 最后一个完成边界之后的后缀（当前 user /
        #   在途 tool 批次）；tail_tokens 不生效；空闲时 S=[]。
        # - F = R/S 之前的历史；PinnedUser 只从 F 选，摘要输入 = F - PinnedUser。
        if self.tail_turns > 0:
            tail_start = self._tail_start(other_turns)
            if active_start < tail_start:
                tail_start = active_start
            region = other_turns[:tail_start]
            retained = other_turns[tail_start:]
        else:
            region = other_turns[:active_start]
            retained = other_turns[active_start:]

        if len(region) < 2:
            return None, "nothing_older"

        pinned, foldable = self._partition_fold(
            region, self._pinnable_user_tokens(),
            self.pinned_user_policy, self.pinned_user_recent)

        if not foldable:
            return None, "nothing_foldable"

        # 经济性检查：可折叠部分太小不值得压缩
        # （下限可配：`[compaction] economy_min_tokens`，默认见模块常量）
        fold_tokens = sum(_fold_weight(t) for t in foldable)
        if not force and fold_tokens < self.economy_min_tokens:
            return None, "below_economy"

        # T2（PLAN-000454）：结构性/经济性判定全部通过、真正进入摘要——
        # 此刻才创建 operation 身份并发 start（无观察者 = 完全跳过）。
        attempt = (self._begin_attempt()
                   if observe and self.attempt_observer is not None else None)

        def _fail_summary(code: str) -> tuple[list[Turn] | None, str]:
            """摘要阶段失败：记录真实错误码（end 由 Loop finalize）。"""
            if attempt is not None:
                attempt.summary_error = code
            return None, "summary_failed"

        # 尝试 LLM 摘要（**摘要本身就是模型响应**——2026-10-16 用户裁定）
        summary_result: SummaryResult | None = None
        source = "model"
        # summary-only cleanup（PLAN-000429 T3）：只在 foldable 的内存副本上
        # 清 reasoning，复用 core cleanup 的纯 plan/overlay；不写事件/不改
        # 活动上下文，也不读取用户 [context.cleanup] 配置。
        summary_turns = _summary_cleanup_turns(foldable)
        # previous summary 采用 A（PLAN-000428 C2）：旧摘要作为输入送给新
        # 摘要，成功后活动视图只保留新 marker；旧 sys_compaction 事件/旧
        # Turn 不删除、不重写（append-only，可 replay/revert）。旧 marker
        # 已从 `other_turns` 剔除，故这里显式取最近一个。
        previous_summary = ""
        for turn in reversed(turns):
            if _is_compaction_turn(turn):
                previous_summary = str(turn.text or "").strip()
                break
        fold_dicts: list[dict] = []
        if previous_summary:
            fold_dicts.append({"role": "user",
                               "content": previous_summary,
                               SUMMARY_PREVIOUS_FLAG: True})
        fold_dicts.extend(self._turn_to_dict(t) for t in summary_turns)
        # D1 注入式压缩（2026-10-16）：把**会话真前缀**交给摘要器 ⇒ 请求复用
        # 已缓存前缀（修 B1 的"隔离请求 ⇒ 缓存零命中"）。取不到（未绑定 /
        # 回调异常）⇒ None ⇒ 摘要器退回隔离请求（**不阻断压缩**）。
        _session = None
        if self.prefix_provider is not None:
            try:
                _session = self.prefix_provider()
            except Exception:                                     # noqa: BLE001
                _session = None
        # 协议演进兼容：旧自定义摘要器未声明 `session` 关键字 ⇒ 退回旧签名
        # （其自身实现决定请求形态）。**不吞**其它异常（摘要器内部错误由
        # 上层 fail-closed）。`_injected` 只按摘要器声明/实际调用记录——
        # 接受 session 但忽略（如 LLMSummarizer）不得报 true。
        _supports_prefix = bool(
            getattr(self.summarizer, "supports_session_prefix", True))
        _supports_event = bool(
            getattr(self.summarizer, "supports_event_context", False))
        _summary_kwargs: dict[str, Any] = {}
        if _supports_event:
            _summary_kwargs["event_context"] = self.event_context
        _injected = False
        try:
            if _session is not None and _supports_prefix:
                try:
                    summary_result = self.summarizer.summarize(
                        fold_dicts, session=_session, **_summary_kwargs)
                    _injected = True
                except TypeError:
                    try:
                        summary_result = self.summarizer.summarize(
                            fold_dicts, **_summary_kwargs)
                    except NoResponseTimeout:
                        return _fail_summary("summary_timeout")
                    except Exception:                             # noqa: BLE001
                        return _fail_summary("summary_error")
            else:
                summary_result = self.summarizer.summarize(
                    fold_dicts, **_summary_kwargs)
        except NoResponseTimeout:
            return _fail_summary("summary_timeout")
        except Exception:                                             # noqa: BLE001
            # 摘要异常 = 本次压缩失败；不机械降级、不改上下文。
            return _fail_summary("summary_error")

        if not isinstance(summary_result, SummaryResult):
            # None/旧协议返回值/空正文都属于不可用输出；fail-closed。
            return _fail_summary("summary_error")
        # CMP-2A：摘要正文 = 纯文本（不包 XML、不加英文引导句）。
        summary = summary_result.text.strip()

        # D7 摘要可见（2026-10-16）：把**模型返回的摘要正文**记在实例上，
        # 命令层（/compact）据此展示。
        self.last_summary = summary
        # 压缩元信息（**存储布局**用）：`tail_count` = 逐字保留的 R+S 条数。
        # 摘要标记须插在 R/S **之前**（压缩点）——视图重建
        # `messages[标记:]` 才能得到 `[摘要] + R+S`；若一律追加末尾，
        # 压缩后重启视图只剩摘要、最近内容全丢（2026-10-16 端到端实测）。
        self.last_compaction = {
            "index": self._compaction_count + 1,
            # CMP-2A：typed 事件正文 = 纯摘要；source 只表达来源（不伪造 auto）。
            "summary": summary,
            #: C2：结构状态（exact / soft_fallback）——摘要结果、事件与
            #: 下一上下文共用；soft 只标记，不补段、不伪装 exact。
            "schema_status": summary_result.schema_status,
            #: **视图锚点 = 标记自身在消息流里的位置 + 本回数**（2026-10-19）。
            #: 不再有 `tail_start` / `view_len` 字段：它们是**视图坐标**，而消费方
            #: （展示层 marker）在**消息流坐标**里切片，两者只在
            #: "1 Turn ↔ 1 message 且两流同步"时重合 ⇒ 恒有偏差（偏差量 = 标记数；
            #: 轮次进行中更完全不可比——守卫曾因此误伤中止运行）。
            #: 现由「存储流产生即写」（`StreamSession` 写穿 `messages_log`）保证
            #: 标记 append 到**真实压缩点** ⇒ 位置即锚点，回数即 `tail_count`。
            "tail_count": len(retained),
            "folded": len(foldable),
            "pinned": len(pinned),
            #: pinned 的消息形态（落盘用——与内存视图同序写入标记之后）
            "pinned_msgs": [self._turn_to_dict(t) for t in pinned],
            # R2 2026-10-21：typed CompactionEvent 的稳定 event_id 锚点
            # T=0 时指向 S[0]；T>0 时指向 R[0]；空闲摘要-only 为 None。
            "tail_start_id": (retained[0].event_id if retained else None),
            "pinned_ids": [t.event_id for t in pinned if t.event_id],
            "prefix_ids": [t.event_id for t in system_turns if t.event_id],
            "source": source,
            #: 压缩判定工况（审计/事件；不参与阈值）——用于区分 live 单次
            #: 请求与 resume/seed，以及记录当时窗口。
            "max_tokens": int(self.max_tokens),
            "api_input": self.api_input,
            "input_source": self.input_source,
            #: 本次摘要是否**实际**复用会话前缀（成本归因/守卫用）
            "injected": _injected,
        }

        # 构建压缩后的消息列表：摘要轮只含纯摘要正文；身份由 typed
        # `Turn.kind` 标记（CMP-2A——不生成 XML 标签/英文引导句）。
        self._compaction_count += 1
        summary_turn = Turn(
            role="user", kind=COMPACTION_KIND,
            parts=[Part(type="text", text=summary)],
            schema_status=summary_result.schema_status,
        )

        # D2（2026-10-16）：**pinned 放在摘要之后**——与落盘形态同序
        # （`标记 → pinned → R/S`），使"压缩时的内存视图"与"重启后由
        # 存储重建的视图"**完全一致**。此前 pinned 在摘要**之前**，而存储
        # 的 `messages[标记:]` 表达不了它 ⇒ 重启后 pinned 消失。
        result = system_turns + [summary_turn] + pinned + retained
        return result, ""

    def sync_index_from(self, messages: list[dict]) -> int:
        """把压缩序号与**存储**对齐（只升不降——防回退视图把序号拉回）。

        D1（2026-10-18）：进程重建（`/sessions resume` / 重启）后内存计数归零 ⇒
        再次压缩会**重复编号**。调用点：`orch.resume.rebuild_core`（视图重建处，
        与 typed CompactionEvent 同点——单源）。
        """
        n = max_compaction_index(messages)
        if n > self._compaction_count:
            self._compaction_count = n
        return self._compaction_count

    def _tail_start(self, turns: list[Turn]) -> int:
        """R 的起点（T>0）：最近 T 回合；不足 T 回合时 R=全部、不压缩。

        `T` 是硬下界。可用完整回合数 < T ⇒ 返回 0，使 `region=[]`，
        `_compact` 如实返回 `nothing_older`；不能把现有完整回合静默折成摘要。
        `tail_tokens>0` 只向前扩完整回合，不改变这个下界。
        """
        if self.tail_turns <= 0:
            return len(turns)
        base = _rounds_start(turns, self.tail_turns)
        if base >= len(turns):
            return 0
        if self.tail_tokens <= 0:
            return base
        budget = int(self.tail_tokens)
        if self.max_tokens > 0:
            budget = min(budget, int(self.max_tokens * self.tail_window_frac))
        if budget <= 0:
            return base
        used = sum(_fold_weight(t) for t in turns[base:])
        start = base
        # 只向前吸收**完整回合**：候选起点必须是 user 边界；不切 tool 批次。
        while start > 0:
            j = start - 1
            while j >= 0 and turns[j].role != "user":
                j -= 1
            if j < 0:
                break
            weight = sum(_fold_weight(t) for t in turns[j:start])
            if used + weight > budget:
                break
            used += weight
            start = j
        return start

    def _pinnable_user_tokens(self) -> int:
        """计算小用户消息的保留上限（参考 Reasonix pinnableUserTurn）。

        **0 = 不限**（2026-10-19 用户裁定）：两项都为 0 时不施加任何上限。
        否则取 min(固定上限, window * 窗口比例)——任一项为 0 视为"该项不限"。

        Returns:
            可逐字保留的用户消息 Token 上限（**<=0 = 不限**）
        """
        budget = self.pinned_user_tokens
        if self.max_tokens > 0 and self.pinned_window_frac > 0:
            by_window = int(self.max_tokens * self.pinned_window_frac)
            if budget <= 0 or by_window < budget:
                budget = by_window
        return budget

    @staticmethod
    def _partition_fold(
            region: list[Turn],
            pinned_user_tokens: int = DEFAULT_PINNED_USER_TOKENS,
            pinned_user_policy: str = "all",
            pinned_user_recent: int = 0) -> tuple[list[Turn], list[Turn]]:
        """分区：按策略保留 F 中的 user 消息，其余可折叠。

        `pinned_user_tokens <= 0 = 不限`；超过 cap 的 user 不 pin，`recent`
        继续向更早补足 P 条。compaction 标记始终 pinned（F 正常已剔除）。
        """
        candidates: list[int] = []
        for i, turn in enumerate(region):
            if turn.role != "user" or _is_compaction_turn(turn):
                continue
            if (pinned_user_tokens <= 0
                    or _fold_weight(turn) <= pinned_user_tokens):
                candidates.append(i)
        if pinned_user_policy == "all":
            selected = set(candidates)
        elif pinned_user_policy == "recent":
            selected = set(candidates[-pinned_user_recent:]
                           if pinned_user_recent > 0 else [])
        elif pinned_user_policy == "none":
            selected = set()
        else:
            raise ValueError(
                f"pinned_user_policy 必须是 all/recent/none: "
                f"{pinned_user_policy!r}")
        pinned: list[Turn] = []
        foldable: list[Turn] = []
        for i, turn in enumerate(region):
            if _is_compaction_turn(turn) or i in selected:
                pinned.append(turn)
            else:
                foldable.append(turn)
        return pinned, foldable

    @staticmethod
    def _turn_to_dict(turn: Turn) -> dict:
        """将 Turn 转换为字典（用于传递给 Summarizer）。

        PLAN-000428 C2 序列化契约：
        - 文本：user/assistant 最终可见文本；reasoning **默认不注入**
          （summary-only cleanup 仍保留为纵深防御——本函数不再产出该键）；
        - 媒体：只留 `[Attached mime: path/url]` 占位，base64 永不进入；
        - assistant：`tool_calls` 显式保留（render 侧序列化 name + 参数）；
        - tool：**全部** tool_result part 进入结构化 `tool_results`（不取
          第一条、不互相覆盖），名字/调用 id/结果均保留。

        Args:
            turn: 对话轮次

        Returns:
            字典格式的轮次数据
        """
        result = {"role": turn.role}
        content_parts: list[str] = []
        text = turn.text
        if text:
            content_parts.append(text)
        # 媒体留痕：媒体内容不进入摘要请求（base64 巨大），只记 [Attached] 标记
        # （对齐 Kilo compaction 媒体剥离语义：media → [Attached <mime>: <path>]）
        for p in turn.parts:
            if p.media_base64 or p.media_url or (
                    p.type == "media" and p.media_path):
                content_parts.append(_summary_media_marker(p))
        if content_parts:
            result["content"] = "\n".join(content_parts)
        if turn.has_tool_calls:
            result["tool_calls"] = turn.tool_calls
        tool_results = [
            {
                "id": p.tool_call_id or "",
                "name": p.tool_name or "",
                "content": p.tool_result or "",
            }
            for p in turn.parts if p.type == "tool_result"
        ]
        if tool_results:
            result["tool_results"] = tool_results
        return result

    @property
    def soft_exceeded(self) -> bool:
        """是否已越过**软阈值**（只读——展示层据此给可见提示）。

        P0-4（2026-10-16）：`soft_ratio` 此前只有内部标志 `_soft_noticed`、
        **无任何消费者** ⇒ 配置面齐全（`/config` / banner / 校验 / 示例 toml）
        却**行为零效果**。本属性是它的**唯一消费者入口**（`core/loop.py` 用它
        在首次跨阈值时产出 `warn` 事件）。
        """
        return self._soft_noticed

    def compact_now(self, turns: list[Turn]) -> tuple[list[Turn] | None, str]:
        """**立即执行压缩**（用户显式要求——跳过所有自动策略判断）。

        与 `maybe_compact`（自动）的**语义分层**（2026-10-16 用户裁定）：

        - `maybe_compact`：按**真实 usage 阈值**（soft/hard/force + 防抖）决策
          ——那是"系统替用户判断要不要压"；
        - `compact_now`：**用户说压就压**——只受**结构性**约束（有没有可折叠的
          历史），不受任何阈值/经济性判断（`force=True`）。

        历史（2026-10-16 修复）：此前只返回 `None`，命令层一律报"无需压缩（消息
        太少）"⇒ ① 替用户下了"无需"的判断；② **归因不准**——真实原因常是"最近
        尾部预算已覆盖全部内容"或"上下文窗口未配置 ⇒ 尾部未按窗口收紧"，与
        "消息太少"无关。

        自动与手动统一使用 `tail_turns` / `tail_tokens` / `pinned_user_policy`；
        `force=True` 仍表示“用户说压就压”（跳过经济性）。需要更激进压缩时由
        用户显式配置 `tail_turns=0`，不再让 `/compact` 隐式绕过配置。

        Args:
            turns: 对话轮次列表

        Returns:
            `(压缩后的轮次, 原因)`——轮次为 `None` 时原因说明**结构性**阻塞点
        """
        if not turns or len(turns) < 2:
            return None, "no_turns"
        return self._compact(turns, force=True)

    def reset(self) -> None:
        """重置压缩状态。"""
        self._soft_noticed = False
        self._consecutive = 0
        self._stuck = False
        self.stuck_reason = ""

    def reset_after_compaction(self) -> None:
        """压缩成功后重置触发种子（PLAN-000466）。

        压缩后的活动视图已换代：旧请求的 `api_input` 不得继续驱动下一次
        自动判定。只清**触发/阈值临时状态**；保留 `last_compaction` /
        `last_summary` / `_compaction_count`（展示、日志与序号连续性），它们
        不是触发种子。下一次真实 API usage 会由 Loop 以 live 回写。
        """
        self.api_input = None
        self.input_source = "none"
        self._soft_noticed = False
        self._consecutive = 0
        self._stuck = False
        self.stuck_reason = ""
