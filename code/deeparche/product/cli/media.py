"""
CLI 媒体与剪贴板输入（B3 2026-09-12——自 cli/main.py 拆出）。

职责：媒体能力/附件构建（--image/--audio/--video）、粘贴标记 [Image N] 解析、
Windows 剪贴板位图检测与一次性提示。展示侧输入处理——不依赖 _CliEnv。
"""

from __future__ import annotations

import base64
import os
import re
import sys
import time
from typing import Any

from deeparche.core.types import Part
from deeparche.product.cli.colors import DIM, RED, RESET, YELLOW

# 剪贴板图片指纹缓存：内容指纹 → 已保存路径（B3——随函数迁入）
_clip_cache: dict[str, str] = {}

# 剪贴板功能不可用/读取失败的可见提示（每进程一次——降级不静默、不刷屏）
_clip_warned = False


def _media_service(service: Any = None, work_dir: str | None = None) -> Any:
    """媒体构建服务（生产注入 active HarnessService；独立调用自建）。"""
    if service is not None:
        return service
    from deeparche.product.harness import HarnessService
    return HarnessService(work_dir or os.getcwd())


def build_turn_media_parts(control: Any, args: Any, *,
                           paste_parts: Any = ()) -> Any:
    """turn 进入时的媒体解析（REPL 与 `--task` 共用的唯一入口）。

    能力取 `control.capabilities().media`（当前 runtime 模型能力投影），
    经 `control.service.media.build` 复用既有能力门控单源；不读 `env.startup`
    或启动时缓存。返回 `MediaBuildInfo`（`parts` 已合并粘贴媒体；`errors`
    由调用方显示——不静默回退旧缓存）。
    """
    from deeparche.product.harness import MediaBuildInfo

    caps = getattr(control.capabilities(), "media", None)
    info = control.service.media.build(
        images=getattr(args, "image", None),
        audio=getattr(args, "audio", None),
        video=getattr(args, "video", None),
        capabilities=caps)
    return MediaBuildInfo(
        parts=tuple(info.parts) + tuple(paste_parts or ()),
        errors=tuple(info.errors or ()),
        modalities=tuple(getattr(info, "modalities", ()) or ()))


def _build_media_parts(args, capabilities: Any = None, *,
                       service: Any = None,
                       work_dir: str | None = None) -> list:
    """CLI 附件参数 → 媒体 Part 列表（输入错误显式退出）。

    构建与能力门控全部经 `harness.media.build`（复用
    `orch.service.media.build_media_parts` 单源）——CLI 保持错误即退出语义。
    启动阶段以 `capabilities=None` 只校验文件存在/格式（不编码、不按模型
    门控）；turn 形式由 `build_turn_media_parts` 按当前模型能力解析。
    """
    svc = _media_service(service, work_dir)
    info = svc.media.build(
        images=getattr(args, "image", None),
        audio=getattr(args, "audio", None),
        video=getattr(args, "video", None),
        capabilities=capabilities)
    if info.errors:
        for err in info.errors:
            print(f"{RED}[错误] {err}{RESET}")
        print(f"{DIM}  附件未附加（修复后重新启动）{RESET}")
        # 用户输入错误 = user_error 退出码（与命令面 exit 2 单一口径）。
        sys.exit(2)
    return list(info.parts)

def _maybe_hint_media_path(user_input: str) -> None:
    """输入中含媒体文件路径时轻量提示（不自动注入——避免误判路径）。

    设计：媒体路径作为普通文本进入上下文后，模型自驱调用 file_read 读取
    （file_read 媒体感知返回结构化媒体结果——见 builtin/file_tools.py）；
    本提示仅告知路径可读，不改变输入。
    注：字符类含冒号（Windows 盘符 E:\\...），此前缺冒号导致盘符被截断。
    """
    import re
    from deeparche.core.media import mime_for_path

    for token in re.findall(r"[\w\-. :/\\]+[.]\w{2,5}", user_input):
        token = token.strip().strip("\"'")
        if os.path.isfile(token) and mime_for_path(token) is not None:
            print(f"{YELLOW}  检测到媒体文件: {token}（模型可调用 file_read 读取分析）{RESET}")
            return

def _resolve_paste_markers(text: str, attachments: list[dict]) -> tuple[str, list]:
    """解析输入框中的粘贴附件标记 [Image N] → 媒体 Part。

    设计（对齐 MiMo-Code pasteAttachment 虚拟文本）：
    - 标记是输入框内的虚拟文本（粘贴展示，Backspace 删除标记即取消）
    - 提交时标记替换为真实媒体 Part（图片 base64 编码，与 --image 链路一致）
    - 未匹配标记的附件（用户删除了文本）自动清理（防临时文件堆积）

    Args:
        text: 用户输入文本
        attachments: 粘贴附件列表（[{"marker": "[Image N]", "path": ...}]，可变）

    Returns:
        (清理后文本, 媒体 Part 列表)
    """
    import re as _re
    parts: list[Part] = []

    def _repl(m: "re.Match") -> str:
        idx = int(m.group(1))
        for att in attachments:
            if att["marker"] == f"[Image {idx}]":
                att["used"] = True
                try:
                    with open(att["path"], "rb") as f:
                        b64 = base64.b64encode(f.read()).decode()
                    parts.append(Part(type="media", media_base64=b64,
                                      media_path=att["path"], mime_type="image/png"))
                    return ""  # 标记替换为空（媒体走 Part 通道）
                except OSError:
                    return f"（粘贴图片丢失: {att['path']}）"
        return m.group(0)  # 未知标记保留原文

    cleaned = _re.sub(r"\[Image (\d+)\]", _repl, text)
    # 附件全部消费（无论标记是否匹配——匹配的已转媒体 Part，未匹配的已废弃；
    # 防临时文件堆积；下一轮粘贴编号从头开始——提交后输入框已清空，无冲突）
    attachments.clear()
    return cleaned, parts

def _warn_clipboard_image_once(msg: str) -> None:
    """剪贴板图片问题的一次性可见提示（2026-09-11——静默降级改可见）。"""
    global _clip_warned
    if _clip_warned:
        return
    _clip_warned = True
    print(f"{YELLOW}  ⚠ {msg}{RESET}")

def _detect_clipboard_image() -> str | None:
    """检测 Windows 剪贴板位图并保存为临时 PNG 文件。

    设计（对齐 MiMo-Code clipboard.ts 的 PowerShell 剪贴板读取）：
    - 仅处理位图（粘贴的图片）；剪贴板为文件列表/文本时返回 None
    - 内容指纹缓存：同一剪贴板图片复用已保存路径（不重复保存/不重复提示）
    - 返回临时文件路径（调用方决定注入或提示）
    - Pillow 缺失/读取失败 → 一次可见提示（2026-09-11——降级不静默），
      返回 None 不打断对话

    Returns:
        临时 PNG 路径；剪贴板无图片或读取失败返回 None
    """
    try:
        import hashlib
        import tempfile
        from PIL import ImageGrab
        img = ImageGrab.grabclipboard()
        # 2026-08-17（回退到 69e1f58 验证正常状态——排查回归）：恢复
        # 原判定——文件列表/文本/空一律 None（文件列表支持为未提交增强，
        # 回退以隔离回归源；验证正常后按需单独评估）
        if img is None or isinstance(img, list):
            return None  # 无位图或剪贴板是文件列表
        # 内容指纹（像素 + 尺寸）——同图复用，路径稳定
        fp = hashlib.md5(img.tobytes() + str(img.size).encode()).hexdigest()
        cached = _clip_cache.get(fp)
        if cached and os.path.isfile(cached):
            return cached
        tmp = os.path.join(tempfile.gettempdir(), f"deeparche_clip_{int(time.time())}.png")
        img.save(tmp, "PNG")
        _clip_cache[fp] = tmp
        # 缓存上限（防无界增长——每张图一个临时文件）
        if len(_clip_cache) > 20:
            for old_fp in list(_clip_cache)[:len(_clip_cache) - 20]:
                old_path = _clip_cache.pop(old_fp)
                try:
                    os.remove(old_path)
                except OSError:
                    pass
        return tmp
    except ImportError:
        _warn_clipboard_image_once(
            "剪贴板图片粘贴不可用：缺少 Pillow（依赖未安装——"
            "pip install pillow 后可用）；文本粘贴不受影响")
        return None
    except Exception as exc:
        _warn_clipboard_image_once(
            f"剪贴板图片读取失败：{exc}（本次跳过；文本粘贴不受影响）")
        return None
