"""
媒体基础常量与格式判定（core 层——通用文件格式知识，零依赖）。

职责（单一）：
- MIME 白名单与扩展名映射（MiMo 官方支持格式；跨协议/工具通用）
- 格式判定：扩展名 → MIME、MIME → 模态（image/audio/video）

与相邻模块边界：
- 本模块不涉及任何协议 wire 格式（协议块构造在 llm/media.py）
- 本模块不读取配置、不触碰 SDK——core 层零依赖约束
- builtin 工具层（file_read 媒体检测）与 llm 协议层（media_block）共用本模块

分层依据：MIME/扩展名是"文件格式知识"而非"协议知识"——放在 core 层
保证 core 不依赖 llm、builtin 不依赖 llm（check_dependencies 层规则）。
"""

from __future__ import annotations

import base64
import os

# 官方支持格式白名单（MiMo 官方文档：图片 JPEG/PNG/GIF/WebP/BMP；
# 音频 MP3/WAV/FLAC/M4A/OGG；视频 MP4/MOV/AVI/WMV）
IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp",
               # 常见媒体扩展（用户可经 toml [tools.media] media_exts 启用编码）
               "image/heic", "image/heif", "image/tiff", "image/avif", "image/svg+xml",
               # 2026-10-19 补全（盘点发现：以下格式此前**无扩展名入口**）
               "image/x-icon"}
AUDIO_MIMES = {"audio/mpeg", "audio/wav", "audio/x-wav", "audio/flac",
               "audio/mp4", "audio/x-m4a", "audio/ogg",
               # 常见媒体扩展（用户可配置启用）
               "audio/aac", "audio/opus", "audio/x-ms-wma",
               # 2026-10-19 补全
               "audio/x-aiff", "audio/webm"}
VIDEO_MIMES = {"video/mp4", "video/quicktime", "video/x-msvideo", "video/x-ms-wmv",
               # 常见媒体扩展（用户可配置启用）
               "video/x-matroska", "video/webm", "video/x-m4v", "video/mp2t",
               # 2026-10-19 补全
               "video/mpeg", "video/ogg", "video/3gpp"}

# 扩展名 → MIME（含 MIME 别名归一，如 image/jpg → image/jpeg）
# 内置 = 官方白名单 + 常见媒体（开发者可扩展本表；用户经 toml 控制启用范围）
EXT_TO_MIME: dict[str, str] = {
    # 图片（官方：JPEG/PNG/GIF/WebP/BMP + 常见扩展）
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".heic": "image/heic", ".heif": "image/heif", ".tiff": "image/tiff",
    ".tif": "image/tiff", ".avif": "image/avif", ".svg": "image/svg+xml",
    # 音频（官方：MP3/WAV/FLAC/M4A/OGG + 常见扩展）
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac",
    ".m4a": "audio/x-m4a", ".ogg": "audio/ogg",
    ".aac": "audio/aac", ".opus": "audio/opus", ".wma": "audio/x-ms-wma",
    # 视频（官方：MP4/MOV/AVI/WMV + 常见扩展）
    ".mp4": "video/mp4", ".mov": "video/quicktime",
    ".avi": "video/x-msvideo", ".wmv": "video/x-ms-wmv",
    ".mkv": "video/x-matroska", ".webm": "video/webm",
    # 2026-10-19 补全：图片别名扩展
    ".jfif": "image/jpeg", ".jpe": "image/jpeg", ".dib": "image/bmp",
    ".apng": "image/png", ".ico": "image/x-icon",
    # 2026-10-19 补全：音频别名/容器扩展
    ".mp2": "audio/mpeg", ".m4b": "audio/x-m4a", ".oga": "audio/ogg",
    ".aif": "audio/x-aiff", ".aiff": "audio/x-aiff", ".weba": "audio/webm",
    # 2026-10-19 补全：此前 MIMES 已收录但**无扩展名入口**（纯数据缺陷——
    # `.m4v`/`.mp2t` 在 VIDEO_MIMES 里却编不出来）+ 常见视频容器
    ".m4v": "video/x-m4v", ".mp2t": "video/mp2t",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".ogv": "video/ogg",
    ".3gp": "video/3gpp",
    # 注意：.ts 不纳入（MPEG-TS 视频冷门；与 TypeScript 源码扩展名冲突——
    # 纳入会导致 foo.ts 被当视频 base64 编码、无法文本读取。`.mp2t` 是它的
    # 无歧义别名，已单独收录）
}

# 官方默认启用的媒体扩展名（内置默认 = 全部扩展名；
# toml [tools.media] media_exts + media_exts_mode 控制启用范围——追加/覆盖）
DEFAULT_MEDIA_EXTS: frozenset[str] = frozenset(EXT_TO_MIME.keys())

# 模态中文名（占位提示文案用）
MODALITY_NAMES = {"image": "图片", "audio": "音频", "video": "视频"}

# 媒体 base64 编码后的官方大小限制（MB）——MiMo 官方：三模态 base64 均 ≤50MB
# （core 层通用媒体知识；llm/media.py 协议能力表引用本常量）
MEDIA_MAX_BASE64_MB = 50


def mime_for_path(path: str) -> str | None:
    """按扩展名返回白名单内 MIME；不在白名单返回 None。"""
    ext = os.path.splitext(path or "")[1].lower()
    return EXT_TO_MIME.get(ext)


def modality_of(mime: str | None) -> str | None:
    """MIME → 模态（image/audio/video）；未知返回 None。"""
    if not mime:
        return None
    mime = mime.lower().split(";")[0].strip()
    if mime in IMAGE_MIMES:
        return "image"
    if mime in AUDIO_MIMES:
        return "audio"
    if mime in VIDEO_MIMES:
        return "video"
    return None


def build_data_url(media_base64: str, mime: str) -> str:
    """纯 base64 → data URL（data:{mime};base64,...）。"""
    return f"data:{mime};base64,{media_base64}"


def b64_size_bytes(b64: str) -> int:
    """base64 文本长度 → 近似原始字节数（2026-09-10 单源）。

    api/media、llm/media、builtin/file_tools 三处此前各写一份
    `len(b64) * 3 // 4`——判定入口唯一化。
    """
    return len(b64) * 3 // 4


def read_file_base64(path: str) -> str:
    """读取文件并 base64 编码（2026-09-10 单源——媒体编码唯一实现）。"""
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


def exceeds_media_limit(b64: str, limit_mb: float) -> bool:
    """base64 编码后大小是否超限（单源判定——limit_mb 为限制 MB）。"""
    return b64_size_bytes(b64) > limit_mb * 1024 * 1024


def resolve_media_exts(media_config: dict | None) -> frozenset[str]:
    """解析 `[tools.media]` 媒体编码启用范围（只认新字段）。

    产品路径与 `product.orch.config_compose.resolve_media_exts` 同一语义：
    `media_exts` + `media_exts_mode = "extend"|"replace"`；旧
    `media_exts_extend/_replace` 不再识别/读取。

    - 默认：内置全部媒体扩展名（DEFAULT_MEDIA_EXTS）
    - extend：内置 + 配置（默认）
    - replace：配置完全覆盖（空列表 = 不再编码任何媒体）

    配置项格式：扩展名（含点，如 ".heic"）——未知扩展名忽略。
    """
    cfg = media_config or {}
    mode = str(cfg.get("media_exts_mode", "extend") or "extend").strip().lower()
    if mode not in ("extend", "replace"):
        raise ValueError(
            f"[tools.media] media_exts_mode 只能是 extend | replace，实际 {mode!r}")
    raw = cfg.get("media_exts")
    configured = [str(x).strip().lower() for x in (raw or [])]
    if mode == "replace":
        return frozenset(x for x in configured if x in EXT_TO_MIME)
    return frozenset(list(DEFAULT_MEDIA_EXTS)
                     + [x for x in configured if x in EXT_TO_MIME])


VIDEO_FPS_DEFAULT = 2.0  # 视频采样帧率默认（唯一声明——llm/orch 同源引用）


def media_capabilities(model_cfg: dict, media_exts: frozenset | None = None) -> dict:
    """模型级配置 + 媒体启用范围 → 媒体能力集（传给 AgentLoop/序列化门控）。

    2026-08-19 阶段1（合并——消除主/子代理内联复制）：从 api/media.py
    下沉 core（纯组装函数——core 领域与 resolve_media_exts 同域）——
    主代理/子代理共用同一实现
    （此前 subagent.py 内联同构 + /model 命令复制——字段漂移风险）。

    Args:
        model_cfg: 模型配置（resolve_model_config 结果）
        media_exts: 媒体扩展名集合（[tools] 配置——会话内固定 → 缓存安全）

    Returns:
        {"modalities", "video_fps", "video_resolution", "media_exts"?}
    """
    caps = {
        "modalities": model_cfg.get("modalities", ("text",)),
        "video_fps": model_cfg.get("video_fps", VIDEO_FPS_DEFAULT),
        "video_resolution": model_cfg.get("video_resolution", "default"),
    }
    if media_exts is not None:
        caps["media_exts"] = media_exts
    return caps
