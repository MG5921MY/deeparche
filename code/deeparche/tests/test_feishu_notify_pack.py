#!/usr/bin/env python3
"""feishu_notify Task 2 —— 3 工具 / 配置 / 发送 / 媒体 / 命令测试。

覆盖：
1. tool.toml 3 工具 + /feishu；schema 无旧 text/work_dir；元数据与资源声明；
2. [tools.feishu_notify] 配置、命名 target、enabled/default/互斥；
3. feishu_send text/markdown/post/card、target/显式目标、reply/thread/mentions；
4. webhook text/card 与不支持面可见错误；
5. feishu_send_media 图片/文件/音频/视频、caption、路径/大小/互斥；
6. /feishu targets list|discover|test + help/未知；
7. 零泄漏（secret / 原始 target ID 不出现在 targets 工具返回）。
"""

import contextlib
import json
import os
import sys
import tempfile
import threading
import tomllib
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
_pack_dir = code_dir / "deeparche" / "product" / "tools" / "packs" / "feishu_notify"
sys.path.insert(0, str(_pack_dir))

import test_feishu_client as fc  # noqa: E402  # 共用飞书 mock（单源）
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.orch.actions.base import CommandContext  # noqa: E402
from deeparche.product.tools.registry import register_product_tools  # noqa: E402
from feishu_config import load_pack_config  # noqa: E402
from feishu_targets import (  # noqa: E402
    Target,
    format_targets,
    parse_targets,
    resolve_target,
)
from feishu_transport import FeishuError  # noqa: E402

_SECRET = "APP-SECRET-MARKER-task2"
_CHAT = "oc_chat_1"
_USER = "ou_me_1"


def _cfg(base: str = "http://127.0.0.1:1", **over) -> dict:
    cfg = {
        "mode": "app",
        "app_id": "cli_test",
        "app_secret": _SECRET,
        "base_url": base,
        "timeout_s": 2,
        "default_target": "team",
        "max_chars": 4000,
        "max_file_bytes": 1024,
        "max_image_bytes": 1024,
        "max_opus_bytes": 1024,
        "max_video_bytes": 1024,
        "default_title": "T",
        "card_template": "blue",
        "targets": {
            "team": {"kind": "chat", "id": _CHAT, "label": "研发群",
                     "description": "团队", "tags": ["team", "dev"]},
            "me": {"kind": "user", "id": _USER, "label": "我"},
            "off": {"kind": "chat", "id": "oc_off", "label": "禁用",
                    "enabled": False},
        },
    }
    cfg.update(over)
    return cfg


def _registry(cfg: dict, work: Path | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    register_product_tools(
        reg, work_dir=str(work or tempfile.mkdtemp(prefix="fs_task2_")),
        tools_config={"feishu_notify": cfg})
    return reg


def _tool(reg: ToolRegistry, name: str):
    return reg.get(name).fn


def test_manifest_and_registration():
    with open(_pack_dir / "tool.toml", "rb") as f:
        manifest = tomllib.load(f)["tool"]
    assert manifest["tools"] == ["feishu_send", "feishu_send_media",
                                 "feishu_targets"], manifest
    assert manifest["commands"] == ["/feishu"], manifest
    reg = _registry(_cfg())
    names = sorted(n for n in reg.names if n.startswith("feishu"))
    assert names == ["feishu_send", "feishu_send_media", "feishu_targets"], names
    assert "/feishu" in reg.command_names()
    send = reg.get("feishu_send")
    assert send.parameters["required"] == ["content"]
    assert "text" not in send.parameters["properties"]
    assert "work_dir" not in send.parameters["properties"]
    for word in ("图片", "文件", "音频", "视频"):
        assert word not in send.description, (
            f"feishu_send 描述不得含媒体能力: {send.description!r}")
    assert send.network_access and send.risk_level == "medium"
    assert send.resource_args == {
        "target": "net", "chat_id": "net", "open_id": "net",
        "reply_to_message_id": "net", "mentions": "net"}, send.resource_args
    media = reg.get("feishu_send_media")
    assert media.risk_level == "high"
    assert "消息数 = (text?1:0) + 媒体条目数" in media.description, media.description
    assert media.resource_args["target"] == "net"
    assert media.parameters["properties"]["cover_path"]["type"] == "string"
    assert media.resource_args["image_paths"] == "fs"
    assert media.resource_args["file_paths"] == "fs"
    assert media.resource_args["cover_path"] == "fs"
    targets = reg.get("feishu_targets")
    assert targets.read_only and not targets.network_access
    assert targets.risk_level == "low"
    disabled = ToolRegistry()
    register_product_tools(disabled, work_dir=tempfile.mkdtemp(prefix="fs_off_"),
                           tools_config={"product_packs": False})
    assert not any(n.startswith("feishu") for n in disabled.names)
    assert "/feishu" not in disabled.command_names()
    print("✅ 3 工具 + /feishu 注册 / schema / 元数据 / 总闸")


def test_config_and_targets():
    cfg = load_pack_config({"feishu_notify": _cfg()}, _pack_dir)
    targets = parse_targets(cfg)
    assert set(targets) == {"team", "me", "off"}, targets
    assert targets["team"].id == _CHAT
    assert targets["off"].enabled is False
    assert targets["team"].receive_id_type == "chat_id"
    assert targets["me"].receive_id_type == "open_id"
    assert targets["team"].masked_id() == "oc_…t_1"
    assert targets["team"].missing_env_key == ""
    # 非 ${VAR} 的未解析：无 env key 可显示（通用 missing id）
    assert Target(name="x", kind="chat", id="", raw_id="literal",
                  label="L").missing_env_key == ""
    for bad in (
            {"default_target": "missing"},
            {"default_target": "off"},
            {"targets": {"x": {"kind": "bogus", "id": "i", "label": "L"}}},
            {"targets": {"x": {"kind": "chat", "label": "L"}}},
            {"targets": {"x": {"kind": "chat", "id": "i"}}}):
        raw = _cfg()
        raw.update(bad)
        try:
            parse_targets(load_pack_config(
                {"feishu_notify": raw}, _pack_dir))
        except Exception as exc:  # FeishuError
            assert "target" in str(exc).lower() or "label" in str(exc).lower(), exc
        else:
            raise AssertionError(f"非法目标配置应报错: {bad}")
    reg = _registry(_cfg())
    text = _tool(reg, "feishu_targets")()
    assert "team" in text and "研发群" in text and "default" in text, text
    assert "| ready |" in text, text
    assert "off" not in text, "disabled target 不得暴露"
    assert _CHAT not in text, "targets 列表不得返回原始 ID"
    assert _SECRET not in text
    print("✅ 配置 / enabled / default / 互斥 / targets 零 ID 泄漏")


def test_missing_env_target_status_and_error():
    """#7：缺失 env 的 target 显示变量名；错误不回显 raw ID。"""
    raw = _cfg()
    raw["targets"]["envteam"] = {
        "kind": "chat", "id": "${FEISHU_TEAM_CHAT_ID}", "label": "环境群"}
    with mock.patch.dict(os.environ, {"FEISHU_TEAM_CHAT_ID": ""}, clear=False):
        cfg = load_pack_config({"feishu_notify": raw}, _pack_dir)
        target = parse_targets(cfg)["envteam"]
        assert not target.ready
        assert target.missing_env_key == "FEISHU_TEAM_CHAT_ID"
        assert target.masked_id() == "(未解析)"
        lines = format_targets(cfg)
        assert any("missing FEISHU_TEAM_CHAT_ID" in line for line in lines), lines
        text = _tool(_registry(raw), "feishu_targets")()
        assert "missing FEISHU_TEAM_CHAT_ID" in text, text
        assert "${FEISHU_TEAM_CHAT_ID}" not in text, text
        try:
            resolve_target(cfg, "envteam")
            raise AssertionError("缺失 env 的 target 不应可解析")
        except FeishuError as exc:
            msg = str(exc)
            assert "FEISHU_TEAM_CHAT_ID 未设置" in msg, msg
            assert "${FEISHU_TEAM_CHAT_ID}" not in msg, msg
        # 已解析 target 的掩码不变
        assert parse_targets(cfg)["team"].masked_id() == "oc_…t_1"
    print("✅ 缺失 env target：status/工具错误含变量名 · 无 raw ID 泄漏")


def test_send_formats_targets_reply_mentions():
    with fc.feishu_mock() as (base, srv):
        reg = _registry(_cfg(base))
        send = _tool(reg, "feishu_send")
        out = send(content="hello", target="team")
        assert "message_id=" in out and _SECRET not in out, out
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["path"].endswith("receive_id_type=chat_id")
        assert req["body"]["receive_id"] == _CHAT
        assert json.loads(req["body"]["content"]) == {"text": "hello"}

        send(content="**md**", format="markdown", target="team")
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["body"]["msg_type"] == "interactive"
        card = json.loads(req["body"]["content"])
        assert card["elements"][0]["text"]["content"] == "**md**"

        send(content="post body", format="post", title="标题", target="team")
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["body"]["msg_type"] == "post"
        post = json.loads(req["body"]["content"])
        assert post["zh_cn"]["title"] == "标题"

        send(content="card body", format="card", title="C", target="team",
             card_json={"elements": [{"tag": "div"}]})
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["body"]["msg_type"] == "interactive"
        assert json.loads(req["body"]["content"]) == {
            "elements": [{"tag": "div"}]}

        # 默认 target + 显式 chat_id + open_id + reply/thread + mentions
        send(content="default")
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["body"]["receive_id"] == _CHAT
        send(content="explicit", chat_id="oc_other")
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["body"]["receive_id"] == "oc_other"
        send(content="dm", open_id=_USER)
        req = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert req["path"].endswith("receive_id_type=open_id")
        send(content="reply", reply_to_message_id="om_parent",
             reply_in_thread=True, mentions=["ou_a"])
        reply = [r for r in srv.requests if r["path"].endswith("/reply")][-1]
        assert "/om_parent/reply" in reply["path"]
        assert reply["body"]["reply_in_thread"] is True
        assert "<at user_id=\"ou_a\"></at>" in json.loads(
            reply["body"]["content"])["text"]

        assert send(content="x", target="team",
                    chat_id="oc_x").startswith("错误:")
        assert send(content="x", target="off").startswith("错误:")
        assert send(content="x", reply_in_thread=True).startswith("错误:")
        assert send(content="x", format="bogus").startswith("错误:")
    print("✅ text/markdown/post/card + target/显式目标 + reply/thread/mentions")


class _WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        self.server.payloads.append(json.loads(raw.decode("utf-8")))
        body = b'{"code":0,"msg":"success"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def _webhook():
    srv = HTTPServer(("127.0.0.1", 0), _WebhookHandler)
    srv.payloads = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/hook", srv
    finally:
        srv.shutdown()
        srv.server_close()


def test_webhook_text_card_and_rejections():
    with _webhook() as (url, srv):
        reg = _registry(_cfg(mode="webhook", webhook=url,
                             default_target=""))
        send = _tool(reg, "feishu_send")
        assert "已发送" in send(content="webhook text")
        assert srv.payloads[-1]["msg_type"] == "text"
        assert "已发送" in send(content="card body", format="card",
                                title="C")
        assert srv.payloads[-1]["msg_type"] == "interactive"
        assert send(content="x", target="team").startswith("错误:")
        assert send(content="x", format="markdown").startswith("错误:")
        assert send(content="x", mentions=["ou_a"]).startswith("错误:")
        assert send(content="x", reply_to_message_id="om").startswith("错误:")
    print("✅ webhook text/card + 不支持面可见错误")


class _UploadFailHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        if n:
            self.rfile.read(n)
        if self.path.startswith(fc._TOKEN_PATH):
            payload = {"code": 0, "tenant_access_token": "t",
                       "expire": 7200}
        elif self.path.startswith("/open-apis/im/v1/images"):
            payload = {"code": 230001, "msg": "upload failed"}
        elif self.path.startswith("/open-apis/im/v1/files"):
            payload = {"code": 230001, "msg": "upload failed"}
        elif self.path.startswith(fc._MSG_PATH):
            payload = {"code": 0, "msg": "success",
                       "data": {"message_id": "om_FAIL-1"}}
        else:
            payload = {"code": 404, "msg": "not found"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _VideoFailHandler(BaseHTTPRequestHandler):
    """封面图片上传成功，视频文件上传失败。"""

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", 0))
        if n:
            self.rfile.read(n)
        if self.path.startswith(fc._TOKEN_PATH):
            payload = {"code": 0, "tenant_access_token": "t", "expire": 7200}
        elif self.path.startswith("/open-apis/im/v1/images"):
            payload = {"code": 0, "msg": "ok",
                       "data": {"image_key": "img_cover"}}
        elif self.path.startswith("/open-apis/im/v1/files"):
            payload = {"code": 230001, "msg": "video upload failed"}
        elif self.path.startswith(fc._MSG_PATH):
            payload = {"code": 0, "msg": "success",
                       "data": {"message_id": "om_VIDEOFAIL-1"}}
        else:
            payload = {"code": 404, "msg": "not found"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def _video_fail_server():
    srv = HTTPServer(("127.0.0.1", 0), _VideoFailHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@contextlib.contextmanager
def _upload_fail_server():
    srv = HTTPServer(("127.0.0.1", 0), _UploadFailHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_media_images_files_audio_video_and_validation():
    with fc.feishu_mock() as (base, srv):
        work = Path(tempfile.mkdtemp(prefix="fs_media_"))
        cfg = _cfg(base)
        reg = _registry(cfg, work)
        media = _tool(reg, "feishu_send_media")
        (work / "a.png").write_bytes(b"PNG")
        (work / "cover.png").write_bytes(b"COVERPNG")
        (work / "big_cover.png").write_bytes(b"x" * 2000)
        (work / "a.txt").write_bytes(b"TXT")
        (work / "a.opus").write_bytes(b"OPUS")
        (work / "a.mp4").write_bytes(b"MP4")
        (work / "big.bin").write_bytes(b"x" * 2000)
        (work / "big.txt").write_bytes(b"x" * 2000)
        (work / "big.mp4").write_bytes(b"x" * 2000)
        (work / "big.opus").write_bytes(b"x" * 2000)

        out = media(image_paths=["a.png"], target="team")
        assert "图片" in out, out
        upload = [r for r in srv.requests
                  if r["path"].startswith("/open-apis/im/v1/images")][-1]
        assert b'name="image"' in upload["raw"]
        msg = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert msg["body"]["msg_type"] == "image"

        out = media(file_paths=["a.txt"], text="caption", target="team")
        assert "文件" in out
        assert [r for r in srv.requests
                if r["path"].startswith(fc._MSG_PATH)][-2]["body"]["msg_type"] == "text"

        out = media(audio_path="a.opus", target="team")
        assert "音频" in out and "已转 opus" not in out
        msg = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert msg["body"]["msg_type"] == "audio"

        # WAV → Ogg/Opus（av/libopus）→ 原生 audio；临时目录清理
        wav = work / "a.wav"
        with wave.open(str(wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(b"\x00\x00" * 48000)
        media_wav = _tool(_registry(
            _cfg(base, max_file_bytes=1_000_000, max_opus_bytes=1_000_000), work), "feishu_send_media")
        out = media_wav(audio_path="a.wav", text="cap", target="team")
        assert "音频" in out and "已转 opus" in out, out
        msg = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert msg["body"]["msg_type"] == "audio"
        upload = [r for r in srv.requests
                  if r["path"].startswith("/open-apis/im/v1/files")][-1]
        assert b'name="file_type"' in upload["raw"]
        assert b"opus" in upload["raw"]
        assert not list(work.glob("feishu_opus_*")), "转换临时目录必须清理"

        # 非 opus 输入：max_file_bytes 限制（零外发）
        media_in = _tool(_registry(
            _cfg(base, max_file_bytes=1024, max_opus_bytes=1_000_000),
            work), "feishu_send_media")
        before = len(srv.requests)
        out = media_in(audio_path="a.wav", text="cap", target="team")
        assert out.startswith("错误:") and "音频源" in out and "上限" in out, out
        assert len(srv.requests) == before, "音频源超限不得外发"
        assert not list(work.glob("feishu_opus_*"))

        # 转码输出：max_opus_bytes 限制（零外发）
        media_out = _tool(_registry(
            _cfg(base, max_file_bytes=1_000_000, max_opus_bytes=10),
            work), "feishu_send_media")
        before = len(srv.requests)
        out = media_out(audio_path="a.wav", text="cap", target="team")
        assert out.startswith("错误:") and "opus" in out.lower() and "上限" in out, out
        assert len(srv.requests) == before, "转码输出超限不得外发"
        assert not list(work.glob("feishu_opus_*"))

        # 转换失败：零外发 + 可见错误（不回退 file）
        bad = work / "bad.wav"
        bad.write_bytes(b"not an audio file")
        before = len(srv.requests)
        out = media_wav(audio_path="bad.wav", text="cap", target="team")
        assert out.startswith("错误:") and "opus" in out.lower(), out
        assert len(srv.requests) == before, "转换失败不得先发 caption/文件"
        assert not list(work.glob("feishu_opus_*"))

        # av 不可用：可见错误、不回退 file
        before = len(srv.requests)
        with mock.patch.dict(sys.modules, {"av": None}):
            out = media_wav(audio_path="a.wav", text="cap", target="team")
        assert out.startswith("错误:") and "av" in out.lower(), out
        assert len(srv.requests) == before, "av 不可用不得回退 file 外发"

        out = media(video_path="a.mp4", target="team")
        assert "视频" in out and "视频文件" not in out, out
        assert "不伪造" not in out, out
        msg = [r for r in srv.requests if r["path"].startswith(fc._MSG_PATH)][-1]
        assert msg["body"]["msg_type"] == "media", msg["body"]
        no_cover = json.loads(msg["body"]["content"])
        assert set(no_cover) == {"file_key"}, no_cover
        file_key = no_cover["file_key"]
        assert file_key == srv.last_file_key, (file_key, srv.last_file_key)
        upload = [r for r in srv.requests
                  if r["path"].startswith("/open-apis/im/v1/files")][-1]
        assert b'name="file_type"' in upload["raw"]
        assert b"mp4" in upload["raw"]

        # 可选封面：先上传 image（image_type=message），caption 后 media
        before = len(srv.requests)
        out = media(video_path="a.mp4", cover_path="cover.png",
                    text="cap", target="team")
        assert "视频" in out and "视频封面" in out, out
        img_upload = [r for r in srv.requests[before:]
                      if r["path"].startswith("/open-apis/im/v1/images")][-1]
        assert b'name="image"' in img_upload["raw"]
        assert b'name="image_type"' in img_upload["raw"]
        assert b"message" in img_upload["raw"]
        cover_msg = [r for r in srv.requests[before:]
                     if r["path"].startswith(fc._MSG_PATH)]
        assert [r["body"]["msg_type"] for r in cover_msg] == ["text", "media"]
        cover_content = json.loads(cover_msg[-1]["body"]["content"])
        assert set(cover_content) == {"file_key", "image_key"}, cover_content
        assert cover_content["file_key"] != cover_content["image_key"]

        # cover_path 只能配 video；非 video 零外发
        before = len(srv.requests)
        out = media(image_paths=["a.png"], cover_path="cover.png",
                    target="team")
        assert out.startswith("错误:") and "video" in out, out
        assert len(srv.requests) == before

        # 封面缺失/超 max_image：零外发
        for bad in ("missing.png", "big_cover.png"):
            before = len(srv.requests)
            out = media(video_path="a.mp4", cover_path=bad, target="team")
            assert out.startswith("错误:") and "视频封面" in out, (bad, out)
            assert len(srv.requests) == before, (bad, "封面失败不得外发")

        # 封面上传失败：不得发送 caption/video
        with _upload_fail_server() as base_cover:
            media_cover_fail = _tool(
                _registry(_cfg(base_cover), work), "feishu_send_media")
            out = media_cover_fail(video_path="a.mp4", cover_path="cover.png",
                                   text="cap", target="team")
        assert out.startswith("错误:") and "已发送" not in out, out

        # 封面成功、视频上传失败：可见错误 + 已发送 caption 条数
        with _video_fail_server() as base_video:
            media_video_fail = _tool(
                _registry(_cfg(base_video), work), "feishu_send_media")
            out = media_video_fail(video_path="a.mp4", cover_path="cover.png",
                                   text="cap", target="team")
        assert out.startswith("错误:") and "已发送 1 条" in out, out
        assert "上传文件失败" in out and "成功" not in out, out

        assert media(image_paths=["https://x/a.png"]).startswith("错误:")
        assert media(image_paths=["a.png"], file_paths=["a.txt"]).startswith("错误:")
        assert media(image_paths=["big.bin"]).startswith("错误:")
        for kwargs, label in (
                ({"image_paths": ["big.bin"]}, "图片"),
                ({"file_paths": ["big.txt"]}, "文件"),
                ({"video_path": "big.mp4"}, "视频"),
                ({"audio_path": "big.opus"}, "音频")):
            before = len(srv.requests)
            out = media(**kwargs)
            assert out.startswith("错误:"), (kwargs, out)
            assert label in out and "上限" in out, (kwargs, out)
            assert len(srv.requests) == before, (kwargs, "超限不得外发")
        outside = Path(tempfile.mkdtemp(prefix="fs_out_")) / "x.png"
        outside.write_bytes(b"x")
        assert media(image_paths=[str(outside)]).startswith("错误:")
        assert media(target="team").startswith("错误:")

        # P1-2：非法路径 + caption 必须零外发（校验先于 caption/媒体）
        before = len(srv.requests)
        out = media(image_paths=["missing.png"], text="caption", target="team")
        assert out.startswith("错误:") and "caption" not in out
        assert len(srv.requests) == before, "非法路径不得先发 caption/媒体"

        # P1-2：caption 超长必须零外发 + 可见错误
        short_cfg = _cfg(base, max_image_bytes=1024, max_chars=3)
        media_short = _tool(_registry(short_cfg, work), "feishu_send_media")
        before = len(srv.requests)
        out = media_short(image_paths=["a.png"], text="1234", target="team")
        assert out.startswith("错误:") and "caption" in out, out
        assert len(srv.requests) == before, "caption 超长不得外发"

        # P1-2：caption 已发后上传失败 → 返回文本必须标注已发送条数
        with _upload_fail_server() as base2:
            media_fail = _tool(_registry(_cfg(base2), work),
                               "feishu_send_media")
            out = media_fail(image_paths=["a.png"], text="cap", target="team")
        assert out.startswith("错误:") and "已发送 1 条" in out, out
    print("✅ 媒体 image/file/audio/video + caption + 路径/大小/互斥")


def test_pair_no_default_parsing():
    """`--no-default` 只作为本次 opt-out，不进入 label。"""
    from entry import _cmd_feishu

    class _FakePairing:
        def __init__(self):
            self.captured = None

        def existing_target(self, _name):
            return None

        def start(self, name, kind, label, *, replace=False,
                  auto_default=True):
            self.captured = (name, kind, label, replace, auto_default)
            return {"name": name, "kind": kind, "label": label,
                    "code": "123456", "status": "pending"}

    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=tempfile.mkdtemp(prefix="fs_nodef_"),
                         emit=lambda text, level="info": out.append(
                             (level, text)))
    fake = _FakePairing()
    _cmd_feishu({}, Path("."), fake, ctx,
                "pair team chat 研发群 --no-default")
    assert fake.captured == ("team", "chat", "研发群", False, False), fake.captured
    assert any("pair 123456" in text for _l, text in out), out
    fake2 = _FakePairing()
    _cmd_feishu({}, Path("."), fake2, ctx, "pair team chat 研发群")
    assert fake2.captured[4] is True, fake2.captured
    print("✅ `--no-default` 仅本次 opt-out，不进 label")


def test_command_targets_list_discover_test():
    with fc.feishu_mock() as (base, _srv):
        reg = _registry(_cfg(base))
        cmd = reg.find_command("/feishu").handler
        out: list[tuple[str, str]] = []
        ctx = CommandContext(work_dir=tempfile.mkdtemp(prefix="fs_cmd_"),
                             emit=lambda text, level="info": out.append(
                                 (level, text)))
        cmd(ctx, "help")
        assert any("targets" in text for _l, text in out)
        out.clear()
        cmd(ctx, "targets list")
        assert any("team" in text for _l, text in out)
        assert not any(_CHAT in text for _l, text in out)
        out.clear()
        cmd(ctx, "targets discover")
        assert any("oc_chat_1" in text for _l, text in out)
        out.clear()
        cmd(ctx, "targets test team")
        assert any("已发送测试消息" in text for _l, text in out)
        out.clear()
        cmd(ctx, "pair")
        assert out and out[-1][0] == "err"
        out.clear()
        cmd(ctx, "targets test missing")
        assert out and out[-1][0] == "err"
        out.clear()
        cmd(ctx, "pair status")
        assert any("当前无配对" in text for _l, text in out)
        out.clear()
        cmd(ctx, "pair team user")
        assert any("已取消" in text for _l, text in out), out
        out.clear()
        cmd(ctx, "pair new-user user")
        user_text = "\n".join(text for _l, text in out)
        assert "配对码" in user_text, out
        assert "目标用户私聊" in user_text, user_text
        assert "@本机器人" not in user_text, user_text
        out.clear()
        cmd(ctx, "pair cancel")
        out.clear()
        cmd(ctx, "pair new-chat chat")
        chat_text = "\n".join(text for _l, text in out)
        assert "请在目标群中 @本机器人 后发送" in chat_text, chat_text
        assert "群聊通常需要" in chat_text, chat_text
        assert "若发送后无响应" in chat_text, chat_text
        out.clear()
        cmd(ctx, "pair cancel")
        assert out and any("cancelled" in text or "当前无配对" in text
                           for _l, text in out), out
    print("✅ /feishu help|targets list|discover|test|pair + 未知/缺失/确认拒绝")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_manifest_and_registration,
        test_config_and_targets,
        test_missing_env_target_status_and_error,
        test_send_formats_targets_reply_mentions,
        test_webhook_text_card_and_rejections,
        test_media_images_files_audio_video_and_validation,
        test_pair_no_default_parsing,
        test_command_targets_list_discover_test,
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
        print(f"feishu_notify 测试失败 ❌（{len(tests) - failed}/{len(tests)}）")
        sys.exit(1)
    print(f"feishu_notify 测试全部通过 ✅（{len(tests)} 项）")
