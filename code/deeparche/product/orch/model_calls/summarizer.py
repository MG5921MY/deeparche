"""压缩摘要的通道 C 适配器（批 S3 2026-09-24——`summarize` Spec 接线）。

定位：`CompactionPolicy` 的**摘要器替换**——产品装配注入本适配器后，摘要请求
**只经** `SystemModelCallService.invoke_detailed("summarize")`（通道 C 单源：
独立成本行、配置真源 `[model_calls.summarize]`）。本模块**不拼装 LLM 请求**
（无第二套 messages 构造/客户端调用）——只调用 core 单源
`render_fold_turns` 把待折叠轮次渲染为文本，交给通道 C。

隔离契约（PLAN-000428 C1）：摘要请求是**独立、隔离**的 checkpoint 请求——
`session_prefixed=False`、不传 `session`、`tools=[]`；不把主会话
system/tools/完整 prefix 交给摘要器。手动 `/compact` 与自动压缩走同一路径，
不再产生"未提供会话前缀"告警。

输出契约（PLAN-000428 C1）：`summarize` Spec 使用 `output_mode="text"`——
模型输出直接是 Markdown/纯文本摘要，不 parse JSON、不做 JSON fallback；
空/纯空白 = 失败（fail-closed），不向同一目标重复请求（语义失败不重试）。
传输层的无输出/网络失败仍由通道 C 的默认 `max_retries=3` 承担；
`0` = 不重试（不是 unlimited），partial 输出不续写/不拼接。

输出验证（PLAN-000478 C1/C2）：经 `core.compaction.validate_summary_output`
做 hard/soft 分类——空/非字符串/toolCall/未知内容/非正常终止才 fail-closed；
exact 8 段为首选，非 exact（缺段/额外段/顺序/标题偏差/空段/preamble）按
`soft_fallback` 保留原文接受。C2 起成功结果返回 `SummaryResult`
（正文 + `schema_status`），由 `CompactionPolicy` 写入事件与下一上下文。
不重试、不 JSON fallback、不自动补段。

协议：仍实现 `core.compaction.Summarizer.summarize(messages, instructions)`
（调用点不变；C2 起成功结果为 `SummaryResult`（正文 + `schema_status`），
自定义 Summarizer 同协议注入——平台可测性）。
本实现**不消费** `session` 前缀（`supports_session_prefix=False`），调用方
不会把它误计为"实际复用前缀"。

失败语义：任何失败（未启用 / 配置非法 / 无凭证 / 调用异常 / 输出为空）→
返回 `None` → CompactionPolicy **fail-closed**（本次不压缩、不改上下文）。
不抛死、不做语义重试；传输层重试语义由通道 C 单源决定。

输入边界（PLAN-000428 C2）：
- 仅待折叠轮次的**文本/角色摘要**（`CompactionPolicy._turn_to_dict` 产物）；
- assistant 显式序列化 tool_calls（name + 参数摘要）；tool 轮**全部**
  tool_result part 都保留（各自截断）；
- reasoning 默认不注入；媒体只留 mime + 路径占位；
- 输入预算由目标模型 `context_window`/`max_output_tokens` 决定（未配置上下文
  时不设固定字符上限）；超预算只在**中间**裁剪，保留早期 Goal/约束与最近
  状态；
- **禁止**密钥：除轮次文本外不注入任何环境/配置值（凭证只在通道 C 内部用于
  建连，不进 prompt）。

提示词分层（PLAN-000479 WP3 / DEC-000153）：
- **system** = 摘要协议/边界/不可信数据声明/no-tools——内置默认
  （`spec.prompt_system` = `SUMMARY_SYSTEM_PROMPT_PRODUCT`）；用户显式配置
  `prompt_system` / `prompt_system_file` 可覆盖该层（默认不覆盖）；
- **user** = `prompt_user` 渲染的历史数据/guidance（该配置只承载 user 数据
  模板，不承载摘要协议；必须包含 `{turns}`，缺省 `{guidance}` 可选）。

提示词优先级（user 层；S0 配置可发现性）：
1. **显式运行期**：`update_summary_prompt(...)`（预设切换——最高）；
2. **智能体级初始值**：`initial_prompt`（装配期——预设 `[model_calls]`
   section 级 effective 由服务 override 提供）；
3. **模板真源**：`[model_calls.summarize].prompt_user`（经通道 C
   `_render_layers`）。全局 `[prompts].summary_prompt` 已删除（0.45.9）——
   出现即装配期配置错误。
   显式/初始值经 `{guidance}` 占位符注入；若生效模板不含该占位符而存在附加要求
   → **可见告警**（不静默丢弃——冲突可见；这不是摘要协议告警）。

成本：通道 C 独立行（`cost_lines()["summarize"]`——与 title 同口径，**不并入**
主会话成本串）。缓存：摘要请求不使用主会话前缀（隔离请求，无前缀缓存复用）。
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

from deeparche.core.compaction import (
    Summarizer,
    SummaryResult,
    render_fold_turns,
    validate_summary_output,
)
from deeparche.product.orch.model_calls.service import SystemModelCallService

SUMMARIZE_SPEC = "summarize"

#: 输入预算的安全余量（token）：模板/消息框架/估算误差。**不是摘要输出
#: 上限**；输出预算由 C3 的模型/上下文预算决定。
INPUT_BUDGET_SAFETY_TOKENS = 1024


class SystemModelSummarizer(Summarizer):
    """通道 C 摘要器（产品默认——CompactionPolicy 的 summarizer 注入点）。

    Args:
        work_dir: 工作目录（配置链基准）
        service: 通道 C 服务（装配期单例——成本行与 title 同源）；None = 自建
        initial_prompt: 智能体级摘要提示词（装配期初始值；运行期显式可覆盖）
        max_input_tokens: 显式输入 token 预算（None = 由目标模型
            `context_window`/`max_output_tokens` 推导；不走固定字符上限）
    """

    #: 本实现**不消费** `session` 会话前缀（PLAN-000428 C1：隔离摘要请求）。
    #: 声明为 False 后，`CompactionPolicy` 不会传 session、也不会把本次压缩
    #: 误记为 `injected=True`；手动/自动压缩请求形状完全一致。
    supports_session_prefix = False

    def __init__(self, work_dir: str, *,
                 service: SystemModelCallService | None = None,
                 initial_prompt: str | None = None,
                 max_input_tokens: int | None = None) -> None:
        self.work_dir = str(work_dir)
        self._service = service or SystemModelCallService(self.work_dir)
        # 智能体级初始值（装配期）与显式更新（运行期）——显式优先
        self._initial_prompt = str(initial_prompt or "").strip()
        self._explicit_prompt = ""
        self._max_input_tokens = max_input_tokens
        self._warned: set[str] = set()

    @property
    def service(self) -> SystemModelCallService:
        """通道 C 服务（成本行/诊断读取——展示层与测试用）。"""
        return self._service

    def update_summary_prompt(self, summary_prompt: str | None) -> None:
        """运行期**显式**更新摘要提示词（预设切换——优先级最高）。

        None/空 = 无操作（保持现状——与旧 LLMSummarizer 同语义）。
        """
        if not summary_prompt:
            return
        self._explicit_prompt = str(summary_prompt).strip()

    # ------------------------------------------------------------------
    # Summarizer 协议
    # ------------------------------------------------------------------

    def summarize(self, messages: list[dict], instructions: str = "",
                  *, session: dict | None = None) -> SummaryResult | None:
        """生成摘要（失败 → None → 调用方 fail-closed——不抛死）。

        `session`：协议保留参数（自定义调用方可能传入）——本实现**忽略**它：
        摘要请求是隔离请求（无主会话 system/tools/prefix）。手动 `/compact`
        与自动压缩因此走完全相同的请求路径。

        请求形状：固定 `[system, user]`——system 来自内置
        `prompt_system`（协议/边界/no-tools；用户显式配置可覆盖），user 为
        guidance + `render_fold_turns` 历史数据；`tools=[]`。

        返回：`SummaryResult`（正文 + exact/soft_fallback）；空/纯空白/
        非字符串/0 个二级 heading（non_summary）/hard invalid → None
        （语义失败不重试）。
        """
        del session                            # 隔离摘要：不消费会话前缀
        try:
            if not self._service.is_enabled(SUMMARIZE_SPEC):
                return None                      # 显式关闭——不请求（fail-closed）
        except Exception as exc:  # noqa: BLE001 —— 配置异常不阻断压缩
            self._warn_once("config",
                            f"[model_calls.summarize] 配置异常"
                            f"（{type(exc).__name__}: {exc}）——本次压缩失败（fail-closed）")
            return None

        guidance = self._explicit_prompt or self._initial_prompt
        if guidance:
            self._check_guidance_placeholder()
        text = render_fold_turns(
            messages, instructions, max_tokens=self._input_budget())
        if not text.strip():
            return None
        fields: dict[str, Any] = {"turns": text}
        if guidance:
            # 附加要求层（显式/智能体级初始值）——text 契约由模板保证
            fields["guidance"] = f"额外要求（必须遵守）：{guidance}\n"
        try:
            # 隔离请求：**不传** session（`session_prefixed=False` + 本类声明
            # `supports_session_prefix=False`——手动/自动同一请求形状）。
            # `invoke_detailed`：除文本外还取 finish_reason/tool_calls——
            # C1 分类必须识别异常终止与 toolCall（length/max_tokens 是正常
            # 长度终止，结构质量由 core 的 exact/soft 判定）。
            result = self._service.invoke_detailed(SUMMARIZE_SPEC, **fields)
        except Exception as exc:  # noqa: BLE001 —— 任何异常返回 None（fail-closed）
            self._warn_once("invoke",
                            f"[model_calls.summarize] 调用异常"
                            f"（{type(exc).__name__}: {exc}）——本次压缩失败（fail-closed）")
            return None
        if not result.ok:
            return None                          # 服务层失败（空/toolCall/未知内容等）
        try:
            limits = self._service.model_limits(SUMMARIZE_SPEC)
        except Exception:  # noqa: BLE001 —— 预算读取失败不阻断结构分类
            limits = {}
        check = validate_summary_output(
            result.value, finish_reason=result.finish_reason,
            tool_calls=result.tool_calls,
            output_tokens=getattr(result.usage, "output_tokens", None),
            max_output_tokens=limits.get("max_output_tokens"))
        if check.text is None:
            # hard invalid：不重试、不做 JSON fallback；本次压缩不修改上下文。
            # 诊断带实际目标（provider/model）——恢复模型锚分叉时可直接看出
            # 请求打到了哪个模型（OUT-000826；0-section 门禁不放宽）。
            self._warn_once(
                "contract",
                "[model_calls.summarize] 输出不符合 checkpoint 硬契约"
                f"（{check.hard_error}；target={result.provider}/{result.model}；"
                f"finish_reason={result.finish_reason!r}）"
                "——本次压缩失败（fail-closed）")
            return None
        return check.accepted_result()

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------

    def _input_budget(self) -> int | None:
        """摘要输入 token 预算（PLAN-000428 C2）。

        显式 `max_input_tokens` 优先；否则由目标模型配置推导：
        `context_window - max_output_tokens - 安全余量`。上下文未配置
        （0/未知）→ None（不设固定字符上限；输入本身来自已加载的历史）。
        """
        if self._max_input_tokens is not None:
            return int(self._max_input_tokens)
        try:
            limits = self._service.model_limits(SUMMARIZE_SPEC)
        except Exception:  # noqa: BLE001 —— 预算推导失败不阻断摘要
            return None
        context = int(limits.get("context_window") or 0)
        if context <= 0:
            return None
        output = limits.get("max_output_tokens")
        output = int(output) if isinstance(output, int) and output > 0 else 0
        budget = context - output - INPUT_BUDGET_SAFETY_TOKENS
        if budget > 0:
            return budget
        # 上下文与输出上限过于接近（无余量）：至少给输入半个窗口，避免
        # 把整段 head 直接压到 0（输出预算由 C3 另行约束）。
        return max(1, context // 2)

    def _check_guidance_placeholder(self) -> None:
        """附加要求能否注入（配置模板不含 {guidance} → 可见告警——不静默丢弃）。"""
        try:
            cfg = self._service.call_config(SUMMARIZE_SPEC)
            template = str(cfg.get("prompt_user") or "")
            file_rel = str(cfg.get("prompt_user_file") or "")
            if not template and file_rel:
                path = Path(file_rel).expanduser()
                if not path.is_absolute():
                    path = Path(self.work_dir) / path
                template = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001 —— 读取失败由 invoke 路径可见
            return
        if template and "{guidance}" not in template:
            self._warn_once(
                "guidance-dropped",
                "[model_calls.summarize].prompt_user 未含 {guidance} 占位符——"
                "initial_prompt/update_summary_prompt（附加要求）无法注入"
                "（可见跳过）")

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        warnings.warn(message, RuntimeWarning, stacklevel=3)
