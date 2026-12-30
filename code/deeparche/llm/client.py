"""
LLM 客户端——流式事件归一化（SDK 委托后的薄壳）。

职责（llm 层）：
- 把 adapter.chat_stream() 的归一化事件 dict → StreamEvent（协议无关映射）
- 工具调用增量累积（tool_call_delta → buffer → tool_call 完整事件）
- 非流式 complete() 透传 adapter.chat()（协议面保留；摘要/标题/审批等
  侧调用 0.44.4 起统一走 stream + 无响应 inactivity）

重试/超时/连接管理全部由官方 SDK 承担（adapter 构造时传入），本层不再手写。

与内核的边界：StreamEvent 语义（reasoning/text/tool_call/tool_result/done/error）
保持稳定——loop/main 零改动。
"""

from __future__ import annotations

import json
import warnings
from typing import Any, Iterator, Protocol

# ============================================================
# LLM 客户端接口契约（P1-1b：自定义 LLM 的显式声明——此前隐式 duck-typing）
# ============================================================

class LLMProtocol(Protocol):
    """LLM 客户端接口契约。

    实现要求：
    - stream(messages, tools=None, capabilities=None)：流式对话（AgentLoop 主路径）
    - complete(messages, tools=None, capabilities=None)：非流式（压缩摘要等）
    capabilities 参数必须接受（None = 纯文本语义）；签名不匹配会在第一轮 TypeError。
    取消契约（T1）：实现若显式声明 `cancel_token` 关键字参数，必须保证取消时
    有界返回、不产出正常 done、且不把取消转成 provider error；未声明时 AgentLoop
    以取消竞态包装兜底。
    参考实现：deeparche.llm.client.LLMClient（tests/test_agent_loop.py MockLLM）。
    """

    def stream(self, messages, tools=None, capabilities=None):
        """流式对话 → 迭代 StreamEvent。"""
        ...

    def complete(self, messages, tools=None, capabilities=None):
        """非流式对话 → (content, tool_calls, usage, reasoning, finish_reason)。"""
        ...

from deeparche.core.token_estimate import estimate_media_tokens, estimate_tokens
from deeparche.core.turn_token import accepts_cancel_token, iter_with_cancel
from deeparche.core.types import StreamEvent, Usage
from deeparche.llm.adapter import ProtocolAdapter
from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S


def _finalize_usage(usage, messages, text_buf, reasoning_buf, capabilities=None,
                    model: str | None = None) -> Usage:
    """汇总流式 usage：服务端已返回 → 原样；缺失（如部分端点流式）→ 估算。

    估算基于消息序列化长度（estimate_tokens），输出按实际生成文本——
    成本为近似值（服务端不提供 usage 时的务实兜底）。

    媒体处理（关键——防止估算虚高）：
    - 原始 messages 含完整媒体 base64（粘贴大图可达百万字符）
    - 协议层按能力门控：纯文本模型媒体占位（不发送）、多模态模型真发送
    - 估算按同一门控：纯文本剥离媒体（仅路径）；多模态按 base64 长度近似计入

    Args:
        usage: 服务端返回的 Usage（None/空 = 估算）
        messages: 原始消息（含 media dict）
        text_buf / reasoning_buf: 输出累积
        capabilities: 模型媒体能力（媒体门控判定）
        model: 模型名（供应商公式选择——DeepSeek 图片 ≤1024 上限夹逼；
            0.8.0 审计 A2）
    """
    if usage is not None and usage.total_tokens > 0:
        return usage
    # 媒体门控估算（对齐序列化门控语义：纯文本占位不发送）
    modalities = (capabilities or {}).get("modalities") or ("text",)
    media_sent = any(m in modalities for m in ("image", "audio", "video"))
    msgs = []
    media_tokens = 0  # 多模态：媒体真发送——base64 长度近似（4 字符/Token）
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            new_content = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "media":
                    if media_sent and item.get("media_base64"):
                        # 估算单源（core/token_estimate——WAV/图片头解析，
                        # 按供应商公式；路线 B 2026-09-13）
                        est = estimate_media_tokens(item, model=model)
                        # 回退估算单源（core/token_estimate——2026-09-14 收敛：
                        # 此前此处写死 len//4，与估算单源漂移）
                        media_tokens += (est if est is not None
                                         else estimate_tokens(item["media_base64"]))
                    # 媒体内容剥离（无论是否发送——发送量已在 media_tokens 计入；
                    # 纯文本模型媒体占位不发送，仅路径）
                    new_content.append({"type": "media", "path": item.get("media_path", "")})
                else:
                    new_content.append(item)
            m = {**m, "content": new_content}
        msgs.append(m)
    input_text = json.dumps(msgs, ensure_ascii=False)
    output_text = "".join(text_buf) + "".join(reasoning_buf)
    return Usage(
        input_tokens=estimate_tokens(input_text) + media_tokens,
        output_tokens=estimate_tokens(output_text),
        estimated=True,  # 服务端未提供 usage——显示层标注"估算"
    )


class LLMClient:
    """LLM 客户端——流式事件归一化（薄壳，协议细节在 adapter/SDK）。"""

    def __init__(
        self,
        adapter: ProtocolAdapter,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        read_timeout: int = int(DEFAULT_TIMEOUT_S),
    ) -> None:
        """初始化客户端。

        Args:
            adapter: 协议适配器（含 SDK 客户端与超时/重试配置）
            max_retries: SDK 重试次数（同步到 adapter；切换供应商 rebuild 保持）
            read_timeout: 读取超时（秒；同步到 adapter——2026-09-13 权威单源：
                构造方必须与 adapter.timeout 同值传入（build_llm_client 已对齐），
                否则会把自定义超时静默回置为本值）
        """
        self.adapter = adapter
        self.max_retries = max_retries
        self.read_timeout = read_timeout
        # 同步 SDK 超时/重试到 adapter（切换供应商 rebuild 时保持调用方意图）
        if self.adapter.timeout != read_timeout:
            self.adapter.timeout = read_timeout
        if self.adapter.max_retries != max_retries:
            self.adapter.max_retries = max_retries
        if self.adapter._client is not None:
            self.adapter._client = None  # 参数变更后强制重建 SDK 客户端

    # ---- 非流式 ----

    def complete(self, messages: list[dict], tools: list[dict] | None = None,
                 capabilities: dict | None = None, format: dict | None = None,
                 *, max_tokens: int | None = None, cancel_token=None):
        """非流式对话。返回 (content, tool_calls, usage, reasoning_content, finish_reason)。

        Args:
            capabilities: 模型能力（含 modalities；媒体门控，None = 纯文本）
            format: 结构化输出（2026-08-03）——response_format dict 透传
                （三协议均透传——2026-08-17 实测 claude 兼容端点支持；
                extract_json 客户端校验保留兜底）
            cancel_token: 可选取消源；仅做调用前/调用后检查（非流式同步 SDK
                调用没有可中断句柄——不能硬中止在途请求；主对话流式路径不受此限）。

        Returns:
            (content, tool_calls, usage, reasoning, finish_reason) 五元组——
            finish_reason 为 "length"（截断）/ "content_filter"（过滤）等时调用方提示
        """
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        if max_tokens is None:
            result = self.adapter.chat(messages, tools, capabilities, format)
        else:
            result = self.adapter.chat(messages, tools, capabilities, format,
                                       max_tokens=max_tokens)
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        return result

    # ---- 流式 ----

    def stream(self, messages: list[dict], tools: list[dict] | None = None,
               capabilities: dict | None = None, format: dict | None = None,
               *, reasoning=(), no_response_timeout_s: float | None = None,
               max_retries: int | None = None,
               strict_events: bool = False,
               cancel_token=None,
               ) -> Iterator[StreamEvent]:
        """流式对话——SDK 流式事件 → StreamEvent（协议无关映射）。

        设计原理：
        - adapter 归一化事件 dict（text/reasoning/tool_call_delta/tool_call_done/done——
  usage 随 done 携带——无独立 usage 事件；error 事件用于断流检测）
        - tool_call_delta 增量累积（buffer 按 index），tool_call_done 直接透传
        - done 事件携带 usage（成本计算）

        Args:
            capabilities: 模型能力（含 modalities；媒体门控，None = 纯文本）
            format: 结构化输出（2026-08-03）——同 complete() 透传
            no_response_timeout_s: **供应商无响应/连接挂起** inactivity 阈值
                （秒）。非 None 时作为本次请求的传输层 read timeout 下发给
                SDK（每次 socket read 重置 ⇒ 任意 token/数据块都会重置），
                并默认禁用 SDK 请求级重试——否则超时会被 SDK 重试，无法在阈值
                处真正中止。None = 主对话旧行为（连接层 timeout/retry）。
            max_retries: **本次请求的传输层重试覆盖**（仅 `retry_transport=True`
                的侧调用显式传入）：非 None 时下发 SDK 请求级重试次数；与
                `no_response_timeout_s` 同时使用时，重试仍受同一 inactivity
                阈值约束（每次尝试各自计时）。None = 旧语义（带 timeout 时
                请求级重试为 0；不带 timeout 时用客户端级配置）。
            strict_events: 未知 adapter 事件类型转成 `unknown` 事件交付（不再
                静默忽略）。仅摘要 text 契约使用——由 `collect_stream` 的
                `reject_unknown_types` fail-closed；默认 False 主对话零变化。
            cancel_token（T1）：可选取消源（TurnToken/兼容对象）。取消时立即
                停止消费（不等下一事件/读超时），终止事件流但不产 done/error；
                已累积文本/usage 由上层既有取消语义处理。支持显式 `cancel_token`
                的 adapter 直接接收该取消源（协议层主动 close SDK 流）；不支持的
                adapter 由本层取消竞态包装兜底。

        Yields:
            StreamEvent：reasoning、text、tool_call、done、error
            （tool_result 由 loop 产出——不在此层；usage 随 done 携带）
        """
        if cancel_token is not None and cancel_token.cancelled:
            return
        # 工具调用增量累积（按 index）
        tool_buffers: dict[int, dict] = {}
        # 输出累积（服务端未返回 usage 时估算成本——如 MiMo responses 流式）
        text_buf: list[str] = []
        reasoning_buf: list[str] = []
        # 侧调用 inactivity：只在显式传入时下发（主对话零改动）
        _extra: dict[str, Any] = {}
        if reasoning:
            _extra["reasoning"] = reasoning
        if no_response_timeout_s is not None:
            _extra["timeout"] = float(no_response_timeout_s)
        if max_retries is not None:
            _extra["max_retries"] = int(max_retries)
        adapter_cancel_aware = (
            cancel_token is not None
            and accepts_cancel_token(self.adapter.chat_stream))
        if adapter_cancel_aware:
            _extra["cancel_token"] = cancel_token
        _stream_iter = None
        _wrapped_iter = None
        try:
            _stream_iter = self.adapter.chat_stream(
                messages, tools, capabilities, format, **_extra)
            if cancel_token is not None and not adapter_cancel_aware:
                # adapter 未声明取消契约：本层竞态兜底（仍立即退出消费）
                _wrapped_iter = iter_with_cancel(
                    _stream_iter, cancel_token,
                    thread_name="llm-client-stream")
            else:
                _wrapped_iter = _stream_iter
            for ev in _wrapped_iter:
                if cancel_token is not None and cancel_token.cancelled:
                    return
                etype = ev.get("type")
                if etype == "text":
                    text_buf.append(ev.get("delta", ""))
                    yield StreamEvent(type="text", delta=ev.get("delta", ""))
                elif etype == "reasoning":
                    reasoning_buf.append(ev.get("delta", ""))
                    # 事件类型为 "reasoning"（LLM 层内部事件类型）：
                    # AgentLoop 消费时统一转发为对外事件 "thinking"
                    yield StreamEvent(type="reasoning", delta=ev.get("delta", ""))
                elif etype == "reasoning_signature":
                    yield StreamEvent(
                        type="reasoning_signature",
                        thinking_signature=ev.get("thinking_signature"))
                elif etype == "tool_call_delta":
                    idx = ev.get("index", 0)
                    buf = tool_buffers.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if ev.get("id"):
                        buf["id"] = ev["id"]
                    if ev.get("name"):
                        buf["name"] = ev["name"]
                    if ev.get("arguments"):
                        buf["arguments"] += ev["arguments"]
                elif etype == "tool_call_done":
                    yield StreamEvent(type="tool_call", tool_call=ev.get("tool_call", {}))
                elif etype == "done":
                    # 先冲刷累积的增量工具调用（部分协议不单独发 done 事件）
                    for idx in sorted(tool_buffers.keys()):
                        buf = tool_buffers[idx]
                        if buf.get("id") or buf.get("name"):
                            if cancel_token is not None and cancel_token.cancelled:
                                return
                            try:
                                buf["arguments"] = json.loads(buf["arguments"]) if buf["arguments"] else {}
                            except json.JSONDecodeError:
                                buf["arguments"] = {}
                            yield StreamEvent(type="tool_call", tool_call=dict(buf))
                    tool_buffers.clear()
                    if cancel_token is not None and cancel_token.cancelled:
                        return
                    yield StreamEvent(type="done", usage=_finalize_usage(
                        ev.get("usage"), messages, text_buf, reasoning_buf,
                        capabilities, model=getattr(self.adapter, "model", None)),
                        finish_reason=ev.get("finish_reason", ""))
                elif etype and strict_events:
                    # 默认静默忽略未知事件（主对话零变化）；摘要 text 契约
                    # 打开 strict_events 后交付 unknown，由 collect_stream
                    # reject_unknown_types fail-closed。
                    yield StreamEvent(
                        type="unknown",
                        delta=f"unknown event: {etype}",
                        extra={"event_type": etype})
        except Exception as exc:
            if cancel_token is not None and cancel_token.cancelled:
                # 取消触发的 close/abort 异常：归为取消，不伪造成 provider error
                return
            # SDK 流式中断（连接/协议错误）——转为 error 事件，不向上抛；
            # 附错误分类（崩溃回收的传输层知识——2026-09-14：是否"可判定为
            # 端点拒绝受理"由内核消费；此处只做分类，不做任何回收决策）
            yield StreamEvent(type="error", delta=f"Stream error: {exc}",
                              extra=_classify_llm_exc(exc))
        finally:
            # 同步中止链：调用方 close 本生成器时，一并关闭事件源
            # （协议生成器的 finally 再 close SDK stream）——不留后台读取。
            # 注意：本层竞态包装时关闭包装生成器（由 reader 线程安全关闭底层
            # adapter 生成器），不直接 close 可能正在另一线程执行的源生成器。
            target = _wrapped_iter if _wrapped_iter is not None else _stream_iter
            close = getattr(target, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:  # noqa: BLE001 —— close 失败可见但不覆盖取消/原异常
                    warnings.warn(
                        f"[llm-client] stream close failed: "
                        f"{type(exc).__name__}: {exc}", RuntimeWarning)


def _classify_llm_exc(exc: BaseException) -> dict:
    """LLM 异常分类（崩溃回收——2026-09-14）。

    返回 {"error_code", "reclaimable", "status"}：
    - reclaimable（可回收）= 可判定"请求被端点**拒绝受理**"：HTTP 400/413/422
      或消息命中 body/limit/size 关键词（如 axum "Failed to buffer the
      request body: length limit exceeded"）。此类失败请求从未送达模型——
      内核可剥离未送达载荷后重发；
    - 连接类（超时/复位，无状态码）、5xx、鉴权错误 → **不可回收**：无法
      判定是否已送达，或回收无意义（保护模型已见内容——防误伤）。

    说明：分类只依据已发生事实（状态码/错误文本）——不预知任何网关限制。
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    text = str(exc).lower()
    # 无响应/连接挂起（CMP-2B）：httpx.ReadTimeout / openai/anthropic
    # APITimeoutError / 内置 TimeoutError 都按**供应商无数据**分类——
    # 供侧调用 collect_stream 转 NoResponseTimeout（fail-visible）。
    if "timeout" in type(exc).__name__.lower() or "timed out" in text:
        return {"error_code": "no_response", "reclaimable": False,
                "status": status, "no_response": True}
    keywords = ("length limit", "buffer the request body", "too large",
                "payload too large", "request entity too large",
                "body exceeds", "content length exceeded")
    # PLAN-000073：413 的**语义标记**——检测仍来自供应商响应/错误文本，
    # 不引入本地预判；`payload_too_large` 供内核决定是否先做历史清理。
    payload_too_large = (
        status == 413
        or any(k in text for k in (
            "payload too large", "request entity too large",
            "request body is", "buffer the request body",
            "length limit exceeded", "body exceeds",
            "content length exceeded", "32 mb limit")))
    if status in (400, 413, 422) or any(k in text for k in keywords):
        code = "request_rejected"
    elif status in (401, 403):
        code = "auth"
    elif isinstance(status, int) and 500 <= status < 600:
        code = "server_error"
    else:
        code = "transport"
    return {"error_code": code, "reclaimable": code == "request_rejected",
            "status": status, "payload_too_large": bool(payload_too_large)}
