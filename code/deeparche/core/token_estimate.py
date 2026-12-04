"""Token 估算单源（路线 B 2026-09-13——**回退口径；不参与行为决策**）。

合法用途（穷尽——新增用途前先改本文件与纪律）：
1. **展示回退**：端点不返回 usage 时给出近似值——调用方标注
   `Usage.estimated=True`（显示 "~" + 估算说明），永不进入压缩决策
   （core/loop 的 is_real 守卫）；
2. **折叠权重**：core/compaction 的 tail/经济性/pinned 排序权重——
   API usage 是调用级聚合、无逐轮真实归属（工具轮无 usage），逐轮权重
   只能近似；该权重**只用于排序**，从不与真实阈值比较。

依据与口径：
- 文本：无官方公式——CJK ≈ 1 token/字、ASCII ≈ 4 字符/token（行业口径）；
- 媒体：供应商官方规则——MiMo patch 公式（≤8192/图）；DeepSeek 文档
  每图上限 ≤1024（自动缩放至约 1300×1300 等效）；
- 媒体折叠权重：固定 `MEDIA_FALLBACK_TOKENS`（免解码开销；不随 base64
  长度膨胀——0.7.2 审计教训）。

分层：core 内部模块（仅 stdlib + core.media/core.types）。
"""

from __future__ import annotations

import base64
import json
import struct

from deeparche.core.media import IMAGE_MIMES
from deeparche.core.types import Turn

# ============================================================
# 文本估算
# ============================================================


def estimate_tokens(text: str) -> int:
    """估算文本的 Token 数量（回退口径——**不参与压缩判定**）。

    0.8.0 校准（审计 A3——此前 ASCII 路径 ×4 高估）：
    - CJK：约 1 token/字符；ASCII：约 4 字符/token；混合按 UTF-8 冗余
      字节近似——`(2*chars + 3*extra + 4) // 8`
      （纯 ASCII = chars/4；纯 CJK ≈ chars）。

    示例：
        >>> estimate_tokens("你好")  # CJK
        2
        >>> estimate_tokens("Hello")  # ASCII
        1
    """
    if not text:
        return 0
    bytes_count = len(text.encode("utf-8"))
    chars_count = len(text)
    extra = bytes_count - chars_count  # UTF-8 多字节冗余（CJK≈2×字符数）
    return (2 * chars_count + 3 * extra + 4) // 8


# ============================================================
# 轮次估算（折叠权重——排序专用）
# ============================================================

# 媒体折叠权重（仅 tail/经济性/pinned 排序用；不参与压缩判定）：
# 供应商文档量级——DeepSeek 每图 ≤1024、MiMo ≤8192；取 1024（保守且免解码）
MEDIA_FALLBACK_TOKENS = 1024


def estimate_turn_tokens(turn: Turn) -> int:
    """估算一轮（Turn）的 Token 数量（**折叠权重**——排序专用）。

    用途仅限 core/compaction 的 tail 走向、折叠经济性、pinned 判定；
    **不参与压缩触发**（触发只信真实 usage——CompactionPolicy.api_input）。
    `compaction._fold_weight` 直接委托本函数（2026-10-18 口径修复：逐轮权重
    **只能**是逐轮内容量——调用级 usage 无逐轮归属，混用会让量纲不一致）。
    """
    total = 4  # 消息框架开销
    for p in turn.parts:
        if p.text:
            total += estimate_tokens(p.text)
        if p.tool_result:
            total += estimate_tokens(p.tool_result)
        if p.tool_name:
            total += estimate_tokens(p.tool_name)
        if p.tool_call_id:
            total += estimate_tokens(p.tool_call_id)
        if p.tool_arguments:
            total += estimate_tokens(json.dumps(p.tool_arguments, ensure_ascii=False))
        if p.media_base64 or p.media_url:
            total += MEDIA_FALLBACK_TOKENS
    return total


# ============================================================
# 媒体估算（供应商官方公式轻量实现；仅头部解析，无额外依赖）
# ============================================================

# 音频：总 Token ≈ 音频时长（秒）× 6.25（MiMo 官方）
AUDIO_TOKENS_PER_SECOND = 6.25

# 图片公式常量（MiMo 官方代码）
_PATCH, _MERGE = 16, 2
_SPATIAL = _PATCH * _MERGE                      # 32
_IMAGE_MIN_PIXELS = 8192
_IMAGE_MAX_PIXELS = 8388608
# DeepSeek 图片 token 上限（官方文档：每张 ≤1024——自动缩放至约 1300×1300 等效）
_DEEPSEEK_IMAGE_MAX_TOKENS = 1024


def _wav_duration_seconds(raw: bytes) -> float | None:
    """WAV 头解析 → 时长（秒）。失败返回 None。"""
    try:
        if raw[0:4] != b"RIFF" or raw[8:12] != b"WAVE":
            return None
        # fmt chunk：查找音频格式块获取采样率与数据大小
        pos = 12
        fmt = None
        data_size = None
        while pos + 8 <= len(raw):
            chunk_id = raw[pos:pos + 4]
            size = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
            if chunk_id == b"fmt " and size >= 16:
                fmt = struct.unpack("<HHIIHH", raw[pos + 8:pos + 24])
            elif chunk_id == b"data":
                data_size = size
            pos += 8 + size + (size % 2)  # chunk 按 2 字节对齐
            if fmt and data_size is not None:
                break
        if not fmt or data_size is None:
            return None
        _, _, sample_rate, byte_rate, _, _ = fmt
        if sample_rate <= 0 or byte_rate <= 0:
            return None
        return data_size / byte_rate
    except (struct.error, IndexError):
        return None


def _image_dimensions(raw: bytes) -> tuple[int, int] | None:
    """图片头部解析 → (宽, 高)。支持 PNG/JPEG/GIF/BMP，失败返回 None。"""
    try:
        if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) >= 24:
            w, h = struct.unpack(">II", raw[16:24])
            return w, h
        if raw[:2] == b"\xff\xd8":  # JPEG：逐段扫描 SOF
            pos = 2
            while pos + 9 < len(raw):
                if raw[pos] != 0xFF:
                    pos += 1
                    continue
                marker = raw[pos + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9,
                              0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", raw[pos + 5:pos + 9])
                    return w, h
                if marker in (0xD8, 0x01) or marker >= 0xD0 and marker <= 0xD7:
                    pos += 2
                else:
                    seg_len = struct.unpack(">H", raw[pos + 2:pos + 4])[0]
                    pos += 2 + seg_len
            return None
        if raw[:6] in (b"GIF87a", b"GIF89a") and len(raw) >= 10:
            w, h = struct.unpack("<HH", raw[6:10])
            return w, h
        if raw[:2] == b"BM" and len(raw) >= 26:
            w, h = struct.unpack("<ii", raw[18:26])
            return abs(w), abs(h)
    except (struct.error, IndexError):
        return None
    return None


def estimate_media_tokens(media: dict, *, model: str | None = None) -> int | None:
    """媒体 Token 估算（按供应商官方规则的轻量实现——展示回退用途）。

    供应商规则（文档核对 2026-09-13）：
    - MiMo：图片 patch 公式（16×16 patch / 2×2 merge；像素上限
      8,388,608 ≈ 8192 tokens/图）——通用实现；
    - DeepSeek：图片自动缩放（大图约 1300×1300 等效），**每张上限 1024
      tokens**——按文档上限夹逼（`model` 以 "deepseek" 开头时生效）。
    未知供应商按通用公式（仅供回退展示；实际以 API usage 为准）。

    支持：WAV（秒×6.25）、图片（PNG/JPEG/GIF/BMP）。
    视频/其他格式：返回 None（容器解析复杂，不估算——预算按保守 0 处理）。
    """
    b64 = media.get("media_base64")
    if not b64:
        return None  # 公网 URL 无法读取内容，不估算
    try:
        raw = base64.b64decode(b64)
    except Exception:
        return None

    mime = media.get("mime_type") or ""
    if mime == "audio/wav":
        dur = _wav_duration_seconds(raw)
        if dur is None:
            return None
        return max(1, int(dur * AUDIO_TOKENS_PER_SECOND))
    if mime in IMAGE_MIMES:
        dims = _image_dimensions(raw)
        if dims is None:
            return None
        w, h = dims
        # 官方图片公式
        factor = _SPATIAL
        h_bar = round(h / factor) * factor
        w_bar = round(w / factor) * factor
        if h_bar * w_bar > _IMAGE_MAX_PIXELS:
            beta = ((h * w) / _IMAGE_MAX_PIXELS) ** 0.5
            h_bar = (h / beta / factor) // 1 * factor
            w_bar = (w / beta / factor) // 1 * factor
        elif h_bar * w_bar < _IMAGE_MIN_PIXELS:
            beta = (_IMAGE_MIN_PIXELS / (h * w)) ** 0.5
            h_bar = -(-h * beta // factor) * factor  # ceil
            w_bar = -(-w * beta // factor) * factor
        est = max(1, (h_bar // _PATCH) * (w_bar // _PATCH) // (_MERGE ** 2))
        # DeepSeek 文档上限夹逼（≤1024/图——自动缩放后封顶）
        if model and str(model).startswith("deepseek"):
            return min(est, _DEEPSEEK_IMAGE_MAX_TOKENS)
        return est
    return None
