#!/usr/bin/env python3
"""CLI turn 媒体解析（DEC-000129 / PLAN-000413）。

锁定语义：附件进入上下文的形式由 **turn 进入时的当前模型能力** 决定——
REPL 与 `--task` 共用 `product.cli.media.build_turn_media_parts`：

1. 能力只取 `control.capabilities().media`（当前 runtime 投影），
   不读 `env.startup` / `env.cached_media_parts`；
2. 当前模型支持 modality -> `media_base64`；不支持 -> 仅路径块；
3. REPL 与 `--task` 同一入口；
4. 构建错误可见：不回退旧缓存；`--task` 以 exit 2 结束，REPL 不发送该回合。

运行：python tests/test_cli_turn_media.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

code_dir = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.types import Part  # noqa: E402
from deeparche.orch.service.media import build_media_parts  # noqa: E402
from deeparche.product.harness.contracts import (  # noqa: E402
    MediaBuildInfo,
    MediaCapabilities,
)
from deeparche.product.cli import repl  # noqa: E402
from deeparche.product.cli import tasks as tasks_mod  # noqa: E402


def _args(**kwargs):
    base = {"image": None, "audio": None, "video": None}
    base.update(kwargs)
    return SimpleNamespace(**base)


class _FakeMediaAPI:
    """`service.media` 替身：能力门控仍走真实 `build_media_parts` 单源。"""

    def __init__(self, *, errors: tuple[str, ...] = ()) -> None:
        self.calls: list[dict] = []
        self._errors = tuple(errors)

    def build(self, *, images=None, audio=None, video=None,
              capabilities=None) -> MediaBuildInfo:
        modalities = tuple(getattr(capabilities, "modalities", ()) or ())
        self.calls.append({
            "images": images, "audio": audio, "video": video,
            "capabilities": capabilities,
        })
        parts, errors = build_media_parts(
            SimpleNamespace(image=images, audio=audio, video=video),
            capabilities={"modalities": list(modalities)})
        return MediaBuildInfo(
            parts=tuple(parts), errors=tuple(errors) + self._errors,
            modalities=modalities)


class _FakeControl:
    """`CliControl` 最小同形：capabilities 当前模型 + service.media.build。"""

    def __init__(self, *, modalities=(), media=None, streams=None) -> None:
        self.media = media if media is not None else _FakeMediaAPI()
        self.service = SimpleNamespace(media=self.media)
        self.modalities = tuple(modalities)
        self.streams = streams if streams is not None else []

    def capabilities(self):
        return SimpleNamespace(
            media=MediaCapabilities(modalities=self.modalities))

    def turn_stream(self, text, **kwargs):
        self.streams.append({"text": text, **kwargs})
        return iter(())

    def cost_summary(self, **_kwargs):
        return ""


def _touch(dir_path: str, name: str) -> str:
    path = Path(dir_path) / name
    path.write_bytes(b"probe-bytes")
    return str(path)


def test_turn_helper_uses_current_control_capabilities() -> None:
    """turn helper：能力来自 control.capabilities().media（不是 startup）。"""
    from deeparche.product.cli.media import build_turn_media_parts

    with tempfile.TemporaryDirectory(prefix="turn_media_caps_") as tmp:
        png = _touch(tmp, "a.png")
        wav = _touch(tmp, "a.wav")
        control = _FakeControl(modalities=("audio",))
        paste = Part(type="media", media_base64="PASTE", mime_type="image/png")
        info = build_turn_media_parts(
            control, _args(image=[png], audio=[wav]),
            paste_parts=(paste,))

        assert info.errors == (), info.errors
        assert len(control.media.calls) == 1, control.media.calls
        call = control.media.calls[0]
        assert call["images"] == [png], call
        assert call["audio"] == [wav], call
        assert call["video"] is None, call
        assert call["capabilities"].modalities == ("audio",), call

        by_path = {part.media_path: part for part in info.parts
                   if part.media_path}
        audio = by_path[os.path.abspath(wav)]
        image = by_path[os.path.abspath(png)]
        assert audio.media_base64, audio
        assert audio.media_path == os.path.abspath(wav), audio
        assert image.media_base64 is None, image
        assert image.media_path == os.path.abspath(png), image
        assert paste in info.parts, info.parts
    print("✅ turn helper 按 control.capabilities().media 解析（支持编码/不支持路径）")


def test_repl_turn_ignores_startup_and_cached_snapshot() -> None:
    """REPL：当前模型 M1 时，旧 cached/startup 快照不得决定附件形式。"""
    with tempfile.TemporaryDirectory(prefix="turn_media_repl_") as tmp:
        wav = _touch(tmp, "a.wav")
        stale = Part(type="media", media_path=os.path.abspath(wav),
                     mime_type="audio/wav")
        control = _FakeControl(modalities=("audio",))
        env = SimpleNamespace(
            control=control, args=_args(audio=[wav]),
            work_dir=tmp, history=None,
            executing={"flag": False, "force_exit": False,
                       "cancel_sent": False},
            startup=SimpleNamespace(model="text-only-startup"),
            cached_media_parts=[stale],
            media_capabilities={"modalities": []},
            confirm_handler=None, _paste_parts=[], context_window=None)
        with redirect_stdout(io.StringIO()):
            result = repl._run_user_turn(env, "hello")

        assert result == "continue", result
        assert len(control.streams) == 1, control.streams
        media_parts = control.streams[0].get("media_parts") or []
        assert len(media_parts) == 1, media_parts
        assert media_parts[0].media_base64, media_parts[0]
        assert media_parts[0] is not stale, media_parts[0]
    print("✅ REPL 回合按当前能力编码（不读 startup/cached 快照）")


def test_task_media_uses_same_turn_entry() -> None:
    """--task：与 REPL 同一入口；旧 cached 路径不参与。"""
    with tempfile.TemporaryDirectory(prefix="turn_media_task_") as tmp:
        wav = _touch(tmp, "a.wav")
        stale = Part(type="media", media_path=os.path.abspath(wav),
                     mime_type="audio/wav")
        control = _FakeControl(modalities=("audio",))
        env = SimpleNamespace(
            control=control, args=_args(audio=[wav]),
            startup=None, toml_config={},
            cached_media_parts=[stale], _paste_parts=[])

        parts = tasks_mod._task_media_parts(env)

        assert len(parts) == 1, parts
        assert parts[0].media_base64, parts[0]
        assert parts[0] is not stale, parts[0]
        assert len(control.media.calls) == 1, control.media.calls
        assert control.media.calls[0]["capabilities"].modalities == (
            "audio",), control.media.calls[0]
    print("✅ --task 与 REPL 共用 turn 媒体入口")


def test_turn_media_errors_do_not_fallback_to_cache() -> None:
    """错误可见：--task exit 2；REPL 不发送回合；均不静默回退旧缓存。"""
    with tempfile.TemporaryDirectory(prefix="turn_media_err_") as tmp:
        wav = _touch(tmp, "a.wav")
        stale = Part(type="media", media_path=os.path.abspath(wav),
                     mime_type="audio/wav")
        control = _FakeControl(
            modalities=("audio",),
            media=_FakeMediaAPI(errors=("音频文件不存在: gone.wav",)))
        env = SimpleNamespace(
            control=control, args=_args(audio=[wav]),
            startup=None, toml_config={},
            cached_media_parts=[stale], _paste_parts=[])

        out = io.StringIO()
        exit_code = None
        with redirect_stdout(out):
            try:
                tasks_mod._task_media_parts(env)
            except SystemExit as exc:
                exit_code = exc.code
        assert exit_code == 2, exit_code
        text = out.getvalue()
        assert "音频文件不存在" in text, text

        repl_control = _FakeControl(
            modalities=("audio",),
            media=_FakeMediaAPI(errors=("音频文件不存在: gone.wav",)))
        repl_env = SimpleNamespace(
            control=repl_control, args=_args(audio=[wav]),
            work_dir=tmp, history=None,
            executing={"flag": False, "force_exit": False,
                       "cancel_sent": False},
            startup=SimpleNamespace(model="text-only-startup"),
            cached_media_parts=[stale],
            confirm_handler=None, _paste_parts=[], context_window=None)
        out = io.StringIO()
        with redirect_stdout(out):
            result = repl._run_user_turn(repl_env, "hello")
        assert result == "continue", result
        assert repl_control.streams == [], repl_control.streams
        assert "音频文件不存在" in out.getvalue(), out.getvalue()
    print("✅ 构建错误可见（--task exit 2 / REPL 不发送回合，无旧缓存回退）")


def main() -> None:
    setup_stdout()
    tests = [
        test_turn_helper_uses_current_control_capabilities,
        test_repl_turn_ignores_startup_and_cached_snapshot,
        test_task_media_uses_same_turn_entry,
        test_turn_media_errors_do_not_fallback_to_cache,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nCLI turn 媒体测试失败 ❌（"
              f"{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"\nCLI turn 媒体测试全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
