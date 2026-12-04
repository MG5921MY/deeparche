"""模型展示投影（产品展示层——只消费 ModelDescriptor）。

分工：
- 本模块**只**决定“某个展示面显示哪些字段、字段值如何排版”；
- 模型身份/声明模态/协议状态的真实解析在 `deeparche.orch.model_descriptor`；
- 不 import CLI/Display，不读 session/EventLog，不重新解析模型能力。

状态标记最小化（DEC-000054）：只在 modalities 上使用
`（协议阻断）` / `（协议未知）`；配置值（video/sampling/context/output/
thinking）按真源直接展示，不附加冗余括号。
"""

from __future__ import annotations

from dataclasses import dataclass

from deeparche.orch.model_descriptor import (
    STATUS_BLOCKED,
    STATUS_UNKNOWN,
    ModelDescriptor,
)

_BLOCKED_SUFFIX = "（协议阻断）"
_UNKNOWN_SUFFIX = "（协议未知）"


@dataclass(frozen=True)
class ModelField:
    """展示字段（语义 key + 显示 label + 值）。"""

    key: str
    label: str
    value: str


def _fmt_context(desc: ModelDescriptor) -> str:
    return str(desc.context_window) if desc.context_window else "（未配置）"


def _fmt_output(desc: ModelDescriptor) -> str:
    return (str(desc.max_output_tokens)
            if desc.max_output_tokens is not None else "—")


def _fmt_modalities(desc: ModelDescriptor) -> str:
    parts = []
    for status in desc.modality_statuses:
        suffix = ""
        if status.status == STATUS_BLOCKED:
            suffix = _BLOCKED_SUFFIX
        elif status.status == STATUS_UNKNOWN:
            suffix = _UNKNOWN_SUFFIX
        parts.append(status.modality + suffix)
    return " · ".join(parts)


def _fmt_thinking(desc: ModelDescriptor) -> str:
    if not desc.thinking:
        return "off"
    return f"on ({desc.thinking_effort})" if desc.thinking_effort else "on"


def _fmt_sampling(desc: ModelDescriptor) -> str:
    sampling = desc.sampling
    if sampling is None:
        return "default"
    parts = []
    for key in ("temperature", "top_p", "frequency_penalty",
                "presence_penalty"):
        value = getattr(sampling, key, None)
        if value is not None:
            parts.append(f"{key}={value}")
    stop = getattr(sampling, "stop", None)
    if stop:
        parts.append("stop=" + ",".join(str(item) for item in stop))
    # extra 只展示键名——值可能含敏感/超长内容，不倾倒。
    for key in ("extra_body", "extra_kwargs"):
        value = getattr(sampling, key, None)
        if value:
            parts.append(f"{key}=" + ",".join(str(k) for k in value))
    return " · ".join(parts) if parts else "default"


def _model_value(desc: ModelDescriptor) -> str:
    return (f"{desc.provider_id}/{desc.wire_model}" if desc.provider_id
            else desc.wire_model)


def present_model(desc: ModelDescriptor, mode: str) -> tuple[ModelField, ...]:
    """把 ModelDescriptor 投影为指定展示面的字段序列。

    mode:
        detail  -> /config（完整摘要）
        compact -> /model /provider /sessions resume
        startup -> 启动台
    """
    if mode not in ("detail", "compact", "startup"):
        raise ValueError(
            f"未知模型展示模式: {mode!r}（可用: detail/compact/startup）")
    fields: list[ModelField] = []

    def add(key: str, label: str, value: str) -> None:
        fields.append(ModelField(key, label, value))

    add("model", "model", _model_value(desc))
    if desc.model_map_applied and desc.profile != desc.wire_model:
        add("profile", "profile", desc.profile)
    # A1b（OUT-000232）：display_name 是展示身份（非能力）——仅 detail
    # 且与 profile/wire 不同才显示；compact/startup 保持短行；aliases 不展示。
    if (mode == "detail" and desc.display_name
            and desc.display_name != desc.profile
            and desc.display_name != desc.wire_model):
        add("name", "name", desc.display_name)

    # detail 与 compact 都展示 protocol——blocked 状态必须有协议上下文。
    if mode in ("detail", "compact"):
        add("protocol", "protocol", desc.protocol or "—")
    add("modalities", "modalities", _fmt_modalities(desc))
    if mode in ("detail", "compact") and "video" in desc.declared_modalities:
        add("video", "video",
            f"fps={desc.video_fps} resolution={desc.video_resolution or '—'}")
    add("context_window", "context_window", _fmt_context(desc))
    add("max_output_tokens", "max_output_tokens", _fmt_output(desc))
    if mode in ("detail", "compact"):
        add("thinking", "thinking", _fmt_thinking(desc))
    if mode == "detail":
        add("thinking_efforts", "thinking_efforts",
            "/".join(desc.thinking_efforts) or "—")
        add("sampling", "sampling", _fmt_sampling(desc))
    return tuple(fields)


__all__ = ["ModelField", "present_model"]
