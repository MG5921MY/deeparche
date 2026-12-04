"""压缩摘要的通道 C 适配器（批 S3 2026-09-24——`summarize` Spec 接线）。

定位：`CompactionPolicy` 的**摘要器替换**——产品装配注入本适配器后，摘要请求
**只经** `SystemModelCallService.invoke("summarize")`（通道 C 单源：强制 JSON、
独立成本行、配置真源 `[model_calls.summarize]`）。本模块**不拼装 LLM 请求**
（无第二套 messages 构造/客户端调用）——只把待折叠轮次渲染为文本，交给通道 C。

协议不破：仍实现 `core.compaction.Summarizer.summarize(messages, instructions)`
（CompactionPolicy 调用点零变化；自定义 Summarizer 仍可注入——平台可测性）。

失败语义：任何失败（未启用 / 配置非法 / 无凭证 / 调用异常 / 输出不合
JSON 契约）→ 返回 `None` → CompactionPolicy **fail-closed**（本次不压缩、
不改上下文）。不抛死、不重试风暴（通道 C 客户端 max_retries=0；
超时由 Spec `timeout_s` 约束）。

输入边界（S3 要求）：
- 仅待折叠轮次的**文本/角色摘要**（`CompactionPolicy._turn_to_dict` 产物）；
- 工具结果截 500 字符、其余消息截 1000 字符（与旧 LLMSummarizer 对齐）；
- 总输入上限 100000 字符——超限**保留最近部分**（与"保留尾部"语义一致）；
- **禁止**密钥：除轮次文本外不注入任何环境/配置值（凭证只在通道 C 内部用于
  建连，不进 prompt）。

提示词优先级（S0 配置可发现性）：
1. **显式运行期**：`update_summary_prompt(...)`（预设切换——最高）；
2. **智能体级初始值**：`initial_prompt`（装配期——预设 `[model_calls]`
   section 级 effective 由服务 override 提供）；
3. **模板真源**：`[model_calls.summarize].prompt`（经通道 C `_render_prompt`）。
   全局 `[prompts].summary_prompt` 已删除（0.45.9）——出现即装配期配置错误。
   显式/初始值经 `{guidance}` 占位符注入；若生效模板不含该占位符而存在附加要求
   → **可见告警**（不静默丢弃——冲突可见）。

成本：通道 C 独立行（`cost_lines()["summarize"]`——与 title 同口径，**不并入**
主会话成本串）。缓存：有会话前缀时**复用主前缀**（`session_prefixed=True`，
不改字节）；无前缀回退独立请求（独立 system/messages），不改主会话
system/tools 字节。
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

from deeparche.core.compaction import Summarizer
from deeparche.product.orch.model_calls.service import SystemModelCallService

SUMMARIZE_SPEC = "summarize"

# 输入边界（对齐旧 LLMSummarizer 截断；总上限为 S3 新增）
# 2026-10-19（用户裁定）：500/1000 → 4000/8000（与内核路径单源口径同步——
# 摘要质量直接依赖它看到多少原文；摘要在后续所有回合复用，损失被放大）
TOOL_RESULT_MAX = 4000
MESSAGE_MAX = 8000
INPUT_MAX_CHARS = 100_000
TRUNCATED_NOTE = "（更早内容已省略）\n"


def render_fold_turns(messages: list[dict], instructions: str = "") -> str:
    """待折叠轮次 → 摘要输入文本（角色标注 + 有界截断）。

    Args:
        messages: `CompactionPolicy._turn_to_dict` 产物列表
        instructions: 额外指令（Summarizer 协议参数——非空则附在末尾）

    Returns:
        单块文本（超总上限保留最近部分并前置省略标记）
    """
    blocks: list[str] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = str(msg.get("content") or "")
        if role == "tool":
            name = str(msg.get("name") or "tool")
            blocks.append(f"[Tool: {name}] {content[:TOOL_RESULT_MAX]}")
        elif role == "assistant":
            reasoning = str(msg.get("reasoning_content") or "")
            combined = f"{reasoning}\n{content}".strip()
            if combined:
                blocks.append(f"[Assistant] {combined[:MESSAGE_MAX]}")
        else:
            blocks.append(f"[{role}] {content[:MESSAGE_MAX]}")
    if instructions:
        blocks.append(f"[Additional instructions] {str(instructions)[:MESSAGE_MAX]}")
    text = "\n".join(blocks)
    if len(text) > INPUT_MAX_CHARS:
        text = TRUNCATED_NOTE + text[-INPUT_MAX_CHARS:]
    return text


class SystemModelSummarizer(Summarizer):
    """通道 C 摘要器（产品默认——CompactionPolicy 的 summarizer 注入点）。

    Args:
        work_dir: 工作目录（配置链基准）
        service: 通道 C 服务（装配期单例——成本行与 title 同源）；None = 自建
        initial_prompt: 智能体级摘要提示词（装配期初始值；运行期显式可覆盖）
    """

    def __init__(self, work_dir: str, *,
                 service: SystemModelCallService | None = None,
                 initial_prompt: str | None = None) -> None:
        self.work_dir = str(work_dir)
        self._service = service or SystemModelCallService(self.work_dir)
        # 智能体级初始值（装配期）与显式更新（运行期）——显式优先
        self._initial_prompt = str(initial_prompt or "").strip()
        self._explicit_prompt = ""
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
                  *, session: dict | None = None) -> str | None:
        """生成摘要（失败 → None → 调用方 fail-closed——不抛死）。

        `session`（D1 2026-10-16）：**会话真前缀**（`{"messages", "tools"}`）
        ——透传给通道 C ⇒ 摘要请求复用会话已缓存前缀（修 B1）。
        `turns`（折叠区间渲染文本）**仍然提供**：注入式默认模板不用它，
        但用户配置的 `prompt` 可能含 `{turns}`（自定义摘要风格）。
        """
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
        text = render_fold_turns(messages, instructions)
        if not text.strip():
            return None
        fields: dict[str, Any] = {"turns": text}
        if guidance:
            # 附加要求层（显式/智能体级初始值）——JSON 契约仍由模板保证
            fields["guidance"] = f"额外要求（必须遵守）：{guidance}\n"
        try:
            # 仅在有**会话前缀**时传 `session`——无 ⇒ 调用面与旧行为
            # **逐字节相同**（不打扰只认 `**fields` 的既有实现与测试替身）。
            if session is not None:
                value = self._service.invoke(SUMMARIZE_SPEC, session=session,
                                             **fields)
            else:
                value = self._service.invoke(SUMMARIZE_SPEC, **fields)
        except Exception as exc:  # noqa: BLE001 —— 任何异常返回 None（fail-closed）
            self._warn_once("invoke",
                            f"[model_calls.summarize] 调用异常"
                            f"（{type(exc).__name__}: {exc}）——本次压缩失败（fail-closed）")
            return None
        if not isinstance(value, dict):
            return None                          # fallback 空/形状异常
        summary = str(value.get("summary") or "").strip()
        return summary or None

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------

    def _check_guidance_placeholder(self) -> None:
        """附加要求能否注入（配置模板不含 {guidance} → 可见告警——不静默丢弃）。"""
        try:
            cfg = self._service.call_config(SUMMARIZE_SPEC)
            template = str(cfg.get("prompt") or "")
            file_rel = str(cfg.get("prompt_file") or "")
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
                "[model_calls.summarize].prompt 未含 {guidance} 占位符——"
                "initial_prompt/update_summary_prompt（附加要求）无法注入"
                "（可见跳过）")

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        warnings.warn(message, RuntimeWarning, stacklevel=3)
