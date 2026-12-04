"""模型语义描述（平台语义层——展示面的唯一模型编码）。

职责（PROP-000038 / DEC-000054）：
- 组合 `ProviderSpec` + `resolve_model_config` + `PROTOCOL_MODALITIES`；
- 产出**声明模态**（完整、不裁剪）与逐模态协议状态；
- 纯函数：无 I/O、无 session/EventLog 写入、不 import CLI/Display。

status 语义：
    available = 模型声明且当前协议支持
    blocked   = 模型声明但当前协议不支持（保留在声明列表）
    unknown   = 协议未登记，不能判断

配置值（video_fps / video_resolution / sampling / context / output /
thinking）是配置事实，不因协议状态而隐藏或改写；协议状态只说明当前
链路能否使用某模态。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from deeparche.llm.adapter import SamplingConfig
from deeparche.llm.media import PROTOCOL_MODALITIES
from deeparche.orch.model_config import model_identity, resolve_model_config

STATUS_AVAILABLE = "available"
STATUS_BLOCKED = "blocked"
STATUS_UNKNOWN = "unknown"


@dataclass(frozen=True)
class ModalityStatus:
    """单个声明模态在**当前协议**下的状态。"""

    modality: str
    status: str  # available | blocked | unknown


@dataclass(frozen=True)
class ModelDescriptor:
    """模型的一等语义对象（身份 + 声明能力 + 协议状态 + 配置参数）。"""

    provider_id: str
    provider_name: str
    protocol: str
    wire_model: str
    profile: str
    display_name: str
    aliases: tuple[str, ...]
    model_map_applied: bool
    declared_modalities: tuple[str, ...]
    protocol_modalities: tuple[str, ...]
    modality_statuses: tuple[ModalityStatus, ...]
    protocol_known: bool
    video_fps: float
    video_resolution: str
    context_window: int
    max_output_tokens: int | None
    thinking: bool
    thinking_effort: str
    thinking_efforts: tuple[str, ...]
    sampling: SamplingConfig


def build_model_descriptor(
    spec: Any,
    wire_model: str,
    toml_config: Mapping | None,
    *,
    protocol: str | None = None,
    sampling: SamplingConfig | None = None,
    thinking: bool | None = None,
    thinking_effort: str | None = None,
    max_output_tokens: int | None = None,
    context_window: int | None = None,
) -> ModelDescriptor:
    """从事实层构造 ModelDescriptor（声明不裁剪；协议只改 status）。

    Args:
        spec: `ProviderSpec`（可为 None/替身——缺字段按空处理，不伪造）。
        wire_model: 发给供应商 API 的模型 ID。
        toml_config: 合并后的配置（含 `[models]`）。
        protocol: 显式协议；None ⇒ `spec.protocol`。
        sampling: 运行期采样覆盖；None ⇒ 模型配置值。
        thinking: 运行期思考开关；None ⇒ 模型配置值。
        thinking_effort: 运行期档位；None ⇒ 模型配置值。
        max_output_tokens: 运行期输出上限；None ⇒ 模型配置值。
        context_window: 运行期上下文窗口；None/0 ⇒ 模型配置值。

    Raises:
        ValueError: `resolve_model_config` 的 `inherits` 配置错误（fail-visible）。
    """
    model = str(wire_model or "")
    model_map = dict(getattr(spec, "model_map", None) or {})
    profile = model_map.get(model, model)
    cfg = resolve_model_config(
        model, dict(toml_config or {}), {}, model_map=model_map)
    models_cfg = dict((toml_config or {}).get("models") or {})
    identity = model_identity(models_cfg, profile) if models_cfg else {
        "name": profile, "aliases": ()}

    proto = str(protocol or getattr(spec, "protocol", "") or "")
    protocol_known = proto in PROTOCOL_MODALITIES
    protocol_media = (tuple(PROTOCOL_MODALITIES[proto].get("modalities") or ())
                      if protocol_known else ())

    declared = tuple(str(m) for m in (cfg.get("modalities") or ("text",)))
    statuses = []
    for modality in declared:
        if modality == "text" or modality in protocol_media:
            statuses.append(ModalityStatus(modality, STATUS_AVAILABLE))
        elif protocol_known:
            statuses.append(ModalityStatus(modality, STATUS_BLOCKED))
        else:
            statuses.append(ModalityStatus(modality, STATUS_UNKNOWN))

    return ModelDescriptor(
        provider_id=str(getattr(spec, "id", "") or ""),
        provider_name=str(getattr(spec, "name", "") or ""),
        protocol=proto,
        wire_model=model,
        profile=profile,
        display_name=str(identity.get("name") or profile),
        aliases=tuple(identity.get("aliases") or ()),
        model_map_applied=(profile != model),
        declared_modalities=declared,
        protocol_modalities=protocol_media,
        modality_statuses=tuple(statuses),
        protocol_known=protocol_known,
        video_fps=float(cfg.get("video_fps") or 0.0),
        video_resolution=str(cfg.get("video_resolution") or ""),
        context_window=int(context_window or cfg.get("context_window") or 0),
        max_output_tokens=(max_output_tokens
                           if max_output_tokens is not None
                           else cfg.get("max_output_tokens")),
        thinking=(bool(cfg.get("thinking")) if thinking is None
                  else bool(thinking)),
        thinking_effort=str(thinking_effort
                            if thinking_effort is not None
                            else (cfg.get("thinking_effort") or "")),
        thinking_efforts=tuple(str(x) for x in
                               (cfg.get("thinking_efforts") or ())),
        sampling=(sampling if sampling is not None
                  else cfg.get("sampling") or SamplingConfig()),
    )


__all__ = [
    "ModelDescriptor",
    "ModalityStatus",
    "STATUS_AVAILABLE",
    "STATUS_BLOCKED",
    "STATUS_UNKNOWN",
    "build_model_descriptor",
]
