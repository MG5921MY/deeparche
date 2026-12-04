"""
媒体协议层——多模态内容到各协议 wire 块的转换与能力门控（llm 层）。

职责（单一）：
- 协议多模态能力表（PROTOCOL_MODALITIES）——真实端点实测值单源
  （2026-08-01 三轮 30 用例验证；厂商扩展支持后仅需更新本表与对应 wire 构造）
- 媒体块构造：按协议将媒体 dict 转为 wire 块
- 能力门控：模型模态 ∩ 协议模态，不支持/超限 → 返回 None（调用方产生占位文本）
- 限制与白名单：官方大小限制、MIME 白名单（MiMo 官方文档值）

不做：媒体 Token 估算——单源在 `core/token_estimate.py`（路线 B 2026-09-13：
估算收敛为回退口径，本模块只做协议转换与门控）。

与相邻模块边界：
- core/types.py 定义 Part 媒体字段（数据层，本模块不接触）
- llm/adapter.py 调用本模块做协议转换（本模块不接触 SDK/请求）
- 不读取配置：能力集由调用方传入（capabilities 参数）——保持协议层无配置耦合

实测能力矩阵（真实端点）：
               compatible    responses    claude(/anthropic)
图片          ✓ image_url   ✓ input_image ✓ image 块(base64/url)
音频          ✓ input_audio ✗ 400 拒绝    ✗ 门控（端点行为分叉——见注）
视频          ✓ video_url   ✗ 400 拒绝    ✗ 门控（端点行为分叉——见注）
注（2026-08-01 实测 + 2026-08-17 复测 + 官方设计核实）：
   responses 音频/视频：mimo/deepseek 均 400 拒绝——**官方设计如此**
   （Responses input item 枚举无 input_audio——官方 DevDay 确认"仍被
   屏蔽"；音频走 Chat Completions 音频模型/Realtime 会话——docs/03）。
   claude 端点音频行为分叉：MiMo /anthropic HTTP 200 但内容丢失（模型
   回复"无法听到音频"——静默忽略形态）；DeepSeek /anthropic 400 拒绝
   ——**官方 Messages API 从未支持音频/视频**（仅 image/PDF——docs/05），
   两形态均不可用——主动门控是唯一可靠策略（fail-open 失效）。
"""

from __future__ import annotations

from deeparche.core.media import (  # MIME 白名单/扩展名映射在 core 层（通用格式知识）
    AUDIO_MIMES,
    EXT_TO_MIME,
    MEDIA_MAX_BASE64_MB,
    MODALITY_NAMES,
    VIDEO_FPS_DEFAULT,
    VIDEO_MIMES,
    b64_size_bytes,
    build_data_url,
    mime_for_path,
    modality_of,
)

# ============================================================
# 协议多模态能力表（实测单源；厂商扩展支持后在此加键/改值即可启用）
# ============================================================

PROTOCOL_MODALITIES: dict[str, dict] = {
    # OpenAI Chat Completions 兼容（MiMo /v1）：三媒体全支持（官方文档 + 实测）
    "compatible": {
        "modalities": ("image", "audio", "video"),
        # 官方限制：base64 编码后大小（MB，core 常量同源）。
        # URL 传入限制（音频 100/视频 300）无法预知，不检查
        "limits_mb": {"image": MEDIA_MAX_BASE64_MB, "audio": MEDIA_MAX_BASE64_MB,
                      "video": MEDIA_MAX_BASE64_MB},
    },
    # OpenAI Responses（实测：仅标准 input_image；audio/video/file 全部 400）
    "responses": {
        "modalities": ("image",),
        "limits_mb": {"image": MEDIA_MAX_BASE64_MB},
    },
    # Anthropic Messages（实测：仅标准 image 块；audio/video 静默忽略必须拦截）
    "claude": {
        "modalities": ("image",),
        "limits_mb": {"image": MEDIA_MAX_BASE64_MB},
    },
}

# 视频抽帧/分辨率默认（MiMo 官方：fps 默认 2，范围 [0.1,10]；resolution default|max）
# VIDEO_FPS_DEFAULT 单源在 core.media（2026-09-13——消除 llm/orch 双声明）
VIDEO_RESOLUTION_DEFAULT = "default"


def _media_url_of(media: dict) -> str | None:
    """媒体 dict → 可发送的 URL（data URL 或公网 URL）。

    优先级：media_url（公网/data URL 直传）> media_base64（本地编码）。
    本地 base64 无 mime 时回退 application/octet-stream（发送层大概率拒绝，
    但绝不抛异常——由占位兜底承接）。
    """
    if media.get("media_url"):
        return media["media_url"]
    b64 = media.get("media_base64")
    if b64:
        mime = media.get("mime_type") or "application/octet-stream"
        return build_data_url(b64, mime)
    return None


def _size_ok(media: dict, protocol: str, modality: str) -> bool:
    """base64 媒体大小检查（官方限制，仅对本地编码生效；公网 URL 无法预知不检查）。"""
    b64 = media.get("media_base64")
    if not b64:
        return True
    limit_mb = PROTOCOL_MODALITIES.get(protocol, {}).get("limits_mb", {}).get(modality)
    if not limit_mb:
        return True
    # base64 长度 → 近似字节数（单源：core.media.b64_size_bytes——2026-09-10）
    return b64_size_bytes(b64) <= limit_mb * 1024 * 1024


def media_block(media: dict, protocol: str, capabilities: dict | None) -> dict | None:
    """媒体 dict → 协议 wire 块；能力不足/超限 → None（调用方替换为占位文本）。

    Args:
        media: 媒体 dict（{"media_url"/"media_base64"/"media_path"/"mime_type"}）
        protocol: 协议名（compatible | responses | claude）
        capabilities: 模型能力（{"modalities": [...], "video_fps", "video_resolution",
    "media_exts"（媒体启用范围——2026-08-19）}）；
                      None/缺模态视为纯文本（保守）

    Returns:
        协议 wire 块 dict；不支持返回 None
    """
    capabilities = capabilities or {}
    # MIME 判定：优先 media dict 自带；否则按路径扩展名（启用集合内）查表——
    # media_exts（toml [tools] 配置）控制启用范围，缺省 = 内置全部（core/media.py）
    mime = media.get("mime_type")
    if not mime:
        import os as _os
        ext = _os.path.splitext(media.get("media_path") or "")[1].lower()
        enabled = capabilities.get("media_exts")
        if enabled is None or ext in enabled:
            mime = EXT_TO_MIME.get(ext)
    modality = modality_of(mime)
    if modality is None:
        return None  # 非白名单格式：占位

    # 双层门控：模型模态 ∩ 协议模态
    model_modalities = capabilities.get("modalities") or ["text"]
    if modality not in model_modalities:
        return None
    protocol_ok = modality in PROTOCOL_MODALITIES.get(protocol, {}).get("modalities", ())
    if not protocol_ok:
        return None
    # 大小限制
    if not _size_ok(media, protocol, modality):
        return None

    url = _media_url_of(media)
    if url is None:
        return None  # 无内容可发：占位

    # ---- 按协议构造 wire 块 ----
    if protocol == "compatible":
        if modality == "image":
            return {"type": "image_url", "image_url": {"url": url}}
        if modality == "audio":
            # MiMo 官方变体：data 字段承载 URL 或 data URL（实测双通；URL 直传能力强）
            return {"type": "input_audio", "input_audio": {"data": url}}
        if modality == "video":
            fps = capabilities.get("video_fps", VIDEO_FPS_DEFAULT)
            res = capabilities.get("video_resolution", VIDEO_RESOLUTION_DEFAULT)
            return {"type": "video_url", "video_url": {"url": url},
                    "fps": fps, "media_resolution": res}
    elif protocol == "responses":
        if modality == "image":
            # 实测：MiMo 端点只认标准 input_image（文档的 image_url 块返回 400）
            return {"type": "input_image", "image_url": url}
    elif protocol == "claude":
        if modality == "image":
            # Anthropic 官方 image 块（url / base64 两种 source）
            if media.get("media_url"):
                return {"type": "image", "source": {"type": "url", "url": media["media_url"]}}
            if media.get("media_base64"):
                return {"type": "image", "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": media["media_base64"],
                }}
    return None


def placeholder(media: dict) -> str:
    """媒体占位文本——能力不足/超限/未知格式时替换进上下文。

    设计（参考 Codex strip_images / Kilo unsupportedParts）：
    - 占位是文本，任何协议/模型均可安全进入上下文（官方行为同款：DeepSeek
      responses 对 input_image 官方替换为占位文本）
    - 保留路径与原因，提示模型与用户后续可切换多模态模型
    - 2026-08-17（A3）：纯文本模型场景——占位明确提示**可用 file_read
      工具查看文件**（路径引用语义——模型自主读取）
    - 绝不抛异常——媒体处理失败永远以占位收尾，上下文永不损坏
    """
    mime = media.get("mime_type") or mime_for_path(media.get("media_path") or "")
    modality = modality_of(mime)
    name = MODALITY_NAMES.get(modality or "", "媒体")
    path = media.get("media_path") or ""
    if path:
        return (f"[{name}（{path}）——当前模型/协议不支持{name}输入，"
                f"可用 file_read 工具查看该文件]")
    return f"[{name} 已省略——当前模型/协议不支持{name}输入]"
