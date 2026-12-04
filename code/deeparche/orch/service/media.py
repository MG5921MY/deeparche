"""
媒体附件构建（2026-08-05 P4——api 展示服务：CLI/TUI 共用的附件解析）。

背景（职责消除）：CLI 的 _media_capabilities / _build_media_parts 是展示层
媒体逻辑——TUI 需要同样能力（媒体附件参数）——提升到 api（展示服务层）。

设计：
- media_capabilities：模型配置 → 媒体能力集（loop/序列化门控）——
  2026-08-19 阶段1：实现下沉 core/media.py（纯组装——core 领域）——
  本文件 re-export（公开面兼容——deeparche.orch.service.media 路径语义保持）
- build_media_parts：附件参数（--image/--audio/--video）→ 媒体 Part 列表
  ——返回 (parts, errors)——错误由调用方决定（CLI exit / TUI 显示）——
  api 不直接退出（展示层职责）
- 本地文件 base64 编码（官方限制校验）/ 公网 URL 直传；输入阶段严格校验
"""

from __future__ import annotations

import os
from typing import Any

from deeparche.core.media import (  # 2026-08-19 阶段1：下沉后 re-export
    MEDIA_MAX_BASE64_MB,
    exceeds_media_limit,
    media_capabilities,
    read_file_base64,
)

__all__ = ["media_capabilities", "build_media_parts"]


def build_media_parts(args: Any,
                      capabilities: dict | None = None) -> tuple[list, list[str]]:
    """附件参数 → 媒体 Part 列表（本地文件 base64 / 公网 URL 直传）。

    2026-08-17（A3 纯文本模型媒体路径化——用户定调）：按模型能力决定
    编码——多模态模型（capabilities.modalities 支持对应模态）→ base64
    编码照常；**纯文本模型（如 deepseek）→ 不编码**——Part 仅带
    media_path（路径引用）——模型用 file_read 等工具查看（占位文案
    见 llm/media.py placeholder——明确提示路径与查看方式）。

    Args:
        args: 参数对象（image/audio/video 属性——append 列表）
        capabilities: 媒体能力集（{"modalities": [...]}——media_capabilities
            产物；None = 保守视为纯文本——不编码）

    Returns:
        (parts, errors)——errors 为错误消息列表（调用方决定退出或显示；
        失败项跳过不进入 parts——输入阶段严格校验语义）
    """
    from deeparche.core.types import Part
    from deeparche.llm.media import PROTOCOL_MODALITIES, EXT_TO_MIME, mime_for_path

    parts: list = []
    errors: list[str] = []
    modalities = (capabilities or {}).get("modalities") or []
    specs = [("图片", getattr(args, "image", None), "image"),
             ("音频", getattr(args, "audio", None), "audio"),
             ("视频", getattr(args, "video", None), "video")]
    # 输入阶段统一按最宽松协议（compatible）限制校验——具体协议发送时门控
    compat_limits = PROTOCOL_MODALITIES.get("compatible", {}).get("limits_mb", {})
    for label, items, modality in specs:
        for item in items or []:
            item = str(item).strip()
            if item.startswith(("http://", "https://")):
                # 公网 URL 直传（官方 URL 传入方式；大小由端点校验）
                parts.append(Part(type="media", media_url=item))
                continue
            path = os.path.expanduser(item)
            if not os.path.isfile(path):
                errors.append(f"{label}文件不存在: {item}")
                continue
            mime = mime_for_path(path)
            if mime is None:
                errors.append(f"不支持的{label}格式: {item}"
                              f"（支持: {', '.join(sorted(EXT_TO_MIME))}）")
                continue
            # 2026-08-17（A3）：纯文本模型不编码——路径引用（模型用工具查看）
            if modality not in modalities:
                parts.append(Part(type="media",
                                  media_path=os.path.abspath(path),
                                  mime_type=mime))
                continue
            # 编码与限额判定单源（core/media——2026-09-10）
            b64 = read_file_base64(path)
            limit_mb = compat_limits.get(modality, MEDIA_MAX_BASE64_MB)
            if exceeds_media_limit(b64, limit_mb):
                errors.append(f"{label}文件超过 {limit_mb}MB（base64 编码后）限制: {item}")
                continue
            parts.append(Part(type="media", media_base64=b64,
                              media_path=os.path.abspath(path), mime_type=mime))
    return parts, errors
