"""飞书音频 → Ogg/Opus（PyAV 默认能力；不依赖系统 ffmpeg）。

边界：
- `av` 延迟 import（CLI 启动不额外加载）；
- 输入/输出临时目录固定在工作区内；
- 48kHz；单声道保留 mono，其余按 stereo 编码（明确策略）；
- 输出超过 `max_bytes` → 错误；
- 失败清理临时文件；成功返回临时 `.opus` 路径，调用方上传后清理父目录；
- 转换失败必须可见，不静默回退 file 消息。
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path


class FeishuAudioError(Exception):
    """音频转换失败（可展示；不含用户路径之外的信息）。"""


def to_opus(src: Path, *, work_dir: Path, max_bytes: int) -> Path:
    """把任意 PyAV 可解码音频转为 Ogg/Opus，返回临时文件路径。

    Raises:
        FeishuAudioError: 缺 av / 无音频流 / 编码失败 / 输出超限
    """
    try:
        import av
    except Exception as exc:  # noqa: BLE001
        raise FeishuAudioError(
            "音频转换不可用：缺少 av 依赖（安装 deeparche 默认依赖后可用）") \
            from exc
    src = Path(src)
    work = Path(work_dir)
    tmp = Path(tempfile.mkdtemp(prefix="feishu_opus_", dir=str(work)))
    out = tmp / "audio.opus"
    try:
        with av.open(str(src)) as container:
            if not container.streams.audio:
                raise FeishuAudioError("输入文件没有音频流")
            in_stream = container.streams.audio[0]
            channels = int(getattr(in_stream, "channels", 0) or 0)
            if not channels:
                layout_obj = getattr(in_stream, "layout", None)
                channels = int(getattr(layout_obj, "nb_channels", 0) or 0)
            layout = "mono" if channels == 1 else "stereo"
            with av.open(str(out), "w", format="ogg") as dst:
                stream = dst.add_stream("libopus", rate=48000)
                stream.layout = layout
                resampler = av.AudioResampler(
                    format="s16", layout=layout, rate=48000)
                for frame in container.decode(in_stream):
                    for resampled in resampler.resample(frame):
                        for packet in stream.encode(resampled):
                            dst.mux(packet)
                for resampled in resampler.resample(None):
                    for packet in stream.encode(resampled):
                        dst.mux(packet)
                for packet in stream.encode(None):
                    dst.mux(packet)
        size = out.stat().st_size if out.is_file() else 0
        if size <= 0:
            raise FeishuAudioError("音频转 opus 输出为空")
        if size > int(max_bytes):
            raise FeishuAudioError(
                f"音频转 opus 后仍超过上限（{size} > {max_bytes} bytes）")
        return out
    except FeishuAudioError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(tmp, ignore_errors=True)
        raise FeishuAudioError(f"音频转 opus 失败: {exc}") from exc
