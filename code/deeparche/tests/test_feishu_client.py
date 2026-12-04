#!/usr/bin/env python3
"""批 D2′ feishu_client 测试（2026-09-22）。

覆盖：
1. token：获取/缓存命中（第二次零 HTTP）/过期前刷新/invalidate/缺 expire 保守缓存
2. token 失败：业务码≠0 / HTTP 500 / 非 JSON → FeishuError（带 code/status）
3. 发送：文本/卡片 payload 结构（content 为 JSON 字符串）+ message_id 回传
4. token 失效自愈：业务码 99991663 → invalidate + 重试一次成功
5. 群列表：im/v1/chats 解析
6. 零泄漏：secret/token 特征串不进异常/返回值/repr
7. 配置解析：[tools.feishu_notify] 默认值/覆盖 + ${VAR} 凭证

运行：python tests/test_feishu_client.py
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
_pack_dir = code_dir / "deeparche" / "product" / "tools" / "packs" / "feishu_notify"
sys.path.insert(0, str(_pack_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from feishu_client import (  # noqa: E402
    FeishuClient,
    resolve_app_credentials,
)
from feishu_config import load_pack_config  # noqa: E402
from feishu_send import send_media  # noqa: E402
from feishu_token import AppCredentials, TokenManager  # noqa: E402
from feishu_transport import FeishuError  # noqa: E402

_SECRET_MARK = "APP-SECRET-MARKER-xyz"
_TOKEN_MARK = "t-TOKEN-MARKER-abc"
_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
_MSG_PATH = "/open-apis/im/v1/messages"
_CHATS_PATH = "/open-apis/im/v1/chats"


class _FeishuMock(BaseHTTPRequestHandler):
    """假飞书开放平台（token + messages + reply + uploads + chats）。"""

    def _read_raw(self) -> bytes:
        n = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(n) if n else b""

    def _read(self):
        raw = self._read_raw()
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        srv = self.server
        content_type = self.headers.get("Content-Type", "")
        multipart = content_type.startswith("multipart/form-data")
        raw = self._read_raw()
        data = None if multipart else (
            json.loads(raw.decode("utf-8")) if raw else {})
        with srv.lock:
            srv.requests.append({
                "path": self.path, "body": data, "raw": raw,
                "content_type": content_type,
                "auth": self.headers.get("Authorization", ""),
            })
        if self.path.startswith(_TOKEN_PATH):
            if srv.mode == "token_biz_error":
                return self._json({"code": 10003, "msg": "invalid param"})
            if srv.mode == "token_http_500":
                return self._json({"msg": "boom"}, status=500)
            if srv.mode == "token_not_json":
                body = b"<html>nope</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            srv.token_seq += 1
            return self._json({"code": 0, "msg": "ok",
                               "tenant_access_token": f"{_TOKEN_MARK}-{srv.token_seq}",
                               "expire": srv.expire})
        if self.path.startswith("/open-apis/im/v1/images"):
            srv.msg_seq += 1
            return self._json({"code": 0, "msg": "ok",
                               "data": {"image_key": f"img_KEY-{srv.msg_seq}"}})
        if self.path.startswith("/open-apis/im/v1/files"):
            srv.msg_seq += 1
            srv.last_file_key = f"file_KEY-{srv.msg_seq}"
            return self._json({"code": 0, "msg": "ok",
                               "data": {"file_key": srv.last_file_key}})
        if (self.path.startswith(_MSG_PATH + "/")
                and self.path.endswith("/reply")):
            if srv.mode == "msg_biz_error":
                return self._json({"code": 230001, "msg": "param invalid"})
            srv.msg_seq += 1
            return self._json({"code": 0, "msg": "success",
                               "data": {"message_id": f"om_REPLY-{srv.msg_seq}"}})
        if self.path.startswith(_MSG_PATH):
            if srv.mode == "msg_http_400_biz":
                return self._json({"code": 230013,
                                   "msg": "Bot has NO availability to this user."},
                                  status=400)
            if srv.mode == "msg_biz_error":
                return self._json({"code": 230001, "msg": "param invalid"})
            if srv.mode == "msg_token_expired_once" and srv.expired_once < 1:
                srv.expired_once += 1
                return self._json({"code": 99991663, "msg": "token expired"})
            srv.msg_seq += 1
            return self._json({"code": 0, "msg": "success",
                               "data": {"message_id": f"om_MSG-{srv.msg_seq}"}})
        return self._json({"code": 404, "msg": "not found"})

    def do_GET(self):  # noqa: N802
        srv = self.server
        with srv.lock:
            srv.requests.append({"path": self.path, "body": None,
                                 "auth": self.headers.get("Authorization", "")})
        if self.path.startswith(_CHATS_PATH):
            if srv.mode == "chats_scope_denied":
                return self._json({"code": 99991672,
                                   "msg": "no permission: im:chat"})
            return self._json({"code": 0, "msg": "success",
                               "data": {"items": [
                                   {"chat_id": "oc_chat_1", "name": "测试群"},
                                   {"chat_id": "oc_chat_2", "name": "开发群"}]}})
        return self._json({"code": 404, "msg": "not found"})

    def log_message(self, *args):  # 静音
        pass


class _QuietServer(HTTPServer):
    def handle_error(self, request, client_address):
        pass


@contextlib.contextmanager
def feishu_mock(mode: str = "ok", expire: int = 7200):
    """本地假飞书服务 → (base_url, server)。"""
    server = _QuietServer(("127.0.0.1", 0), _FeishuMock)
    server.mode = mode
    server.expire = expire
    server.requests = []
    server.lock = threading.Lock()
    server.token_seq = 0
    server.msg_seq = 0
    server.expired_once = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server
    finally:
        server.shutdown()
        server.server_close()


def _creds() -> AppCredentials:
    return AppCredentials(app_id="cli_test_app", app_secret=_SECRET_MARK)


def _token_path_requests(server) -> list:
    return [r for r in server.requests if r["path"].startswith(_TOKEN_PATH)]


def test_token_cache_refresh_and_invalidate():
    """token：获取/缓存命中/过期前刷新/invalidate/缺 expire 保守缓存。"""
    with feishu_mock(expire=7200) as (base, srv):
        tm = TokenManager(_creds(), base_url=base)
        t1 = tm.get_token()
        assert t1.startswith(_TOKEN_MARK), "token 应来自 mock"
        t2 = tm.get_token()
        assert t2 == t1 and tm.fetches == 1, "缓存命中不应再请求"
        assert len(_token_path_requests(srv)) == 1
        tm.invalidate()
        t3 = tm.get_token()
        assert t3 != t1 and tm.fetches == 2, "invalidate 后应重新获取"
    # expire 很小（< 刷新余量）→ 每次调用都刷新（过期前刷新语义）
    with feishu_mock(expire=1) as (base, srv):
        tm = TokenManager(_creds(), base_url=base, refresh_margin_s=300)
        tm.get_token()
        tm.get_token()
        assert tm.fetches == 2, "剩余寿命 < 余量 → 刷新"
    # 缺 expire → 保守短缓存（60s——命中一次）
    with feishu_mock(expire=0) as (base, _s):
        tm = TokenManager(_creds(), base_url=base)
        tm.get_token()
        tm.get_token()
        assert tm.fetches == 1, "缺 expire 应保守缓存 60s"
    print("✅ token 获取/缓存/过期前刷新/invalidate/缺 expire 保守缓存")


def test_token_failures_and_zero_leak():
    """token 失败 fail-visible（业务码/HTTP/非 JSON）——且零泄漏。"""
    for mode, want in (("token_biz_error", "code=10003"),
                       ("token_http_500", "HTTP 500"),
                       ("token_not_json", "非 JSON")):
        with feishu_mock(mode) as (base, _s):
            tm = TokenManager(_creds(), base_url=base)
            try:
                tm.get_token()
                assert False, f"{mode} 应失败"
            except FeishuError as exc:
                text = f"{exc} {exc.detail} {exc.code} {exc.http_status}"
                assert want in text, (mode, text)
                assert _SECRET_MARK not in text, "异常泄漏 secret"
    # HTTP 错误体带业务码 → 提取（真实端点验收发现：如 230013）
    with feishu_mock("msg_http_400_biz") as (base, _s):
        client = FeishuClient(_creds(), base_url=base)
        try:
            client.send_text(receive_id="ou_x", text="x")
            assert False, "HTTP 400 应失败"
        except FeishuError as exc:
            assert exc.http_status == 400 and exc.code == 230013, (exc.code,
                                                                  exc.http_status)
            assert "NO availability" in str(exc), exc
    # repr 脱敏
    assert _SECRET_MARK not in repr(_creds())
    assert _SECRET_MARK not in str(_creds())
    print("✅ token 失败可见（业务码/HTTP/非 JSON）+ repr/异常零泄漏")


def test_send_text_card_and_chats():
    """发送：文本/卡片 payload 结构 + message_id；群列表解析。"""
    with feishu_mock() as (base, srv):
        client = FeishuClient(_creds(), base_url=base)
        mid = client.send_text(receive_id="oc_chat_1", text="你好 D2′")
        assert mid.startswith("om_MSG-"), mid
        msg = [r for r in srv.requests if r["path"].startswith(_MSG_PATH)][0]
        assert "receive_id_type=chat_id" in msg["path"], msg["path"]
        assert msg["body"]["receive_id"] == "oc_chat_1"
        assert msg["body"]["msg_type"] == "text"
        content = json.loads(msg["body"]["content"])   # content 是 JSON 字符串
        assert content == {"text": "你好 D2′"}, content
        assert msg["auth"].startswith("Bearer t-TOKEN-MARKER"), "应带 Bearer 头"
        mid2 = client.send_card(receive_id="oc_chat_1",
                                card={"header": {"title": {"content": "T"}}})
        assert mid2.startswith("om_MSG-") and mid2 != mid
        msg2 = [r for r in srv.requests if r["path"].startswith(_MSG_PATH)][-1]
        assert msg2["body"]["msg_type"] == "interactive"
        assert json.loads(msg2["body"]["content"])["header"]["title"]["content"] == "T"
        chats = client.list_chats()
        assert [c["chat_id"] for c in chats] == ["oc_chat_1", "oc_chat_2"], chats
    print("✅ 文本/卡片发送（payload 结构 + message_id）+ 群列表")


def test_send_failure_and_token_selfheal():
    """发送失败可见；token 失效业务码 → 自愈重试一次。"""
    with feishu_mock("msg_biz_error") as (base, _s):
        client = FeishuClient(_creds(), base_url=base)
        try:
            client.send_text(receive_id="oc_x", text="x")
            assert False, "业务码≠0 应失败"
        except FeishuError as exc:
            assert exc.code == 230001 and "param invalid" in str(exc), exc
            assert _SECRET_MARK not in str(exc) and _TOKEN_MARK not in str(exc)
    with feishu_mock("msg_token_expired_once") as (base, srv):
        client = FeishuClient(_creds(), base_url=base)
        mid = client.send_text(receive_id="oc_x", text="自愈")
        assert mid.startswith("om_MSG-"), mid
        assert len(_token_path_requests(srv)) == 2, "失效后应重新取 token"
        assert len([r for r in srv.requests
                    if r["path"].startswith(_MSG_PATH)]) == 2, "应重试一次"
    with feishu_mock("chats_scope_denied") as (base, _s):
        client = FeishuClient(_creds(), base_url=base)
        try:
            client.list_chats()
            assert False, "scope 不足应失败"
        except FeishuError as exc:
            assert exc.code == 99991672 and "im:chat" in str(exc), exc
    print("✅ 发送失败可见 + token 失效自愈（重试一次）+ scope 不足可见")


def test_send_formats_media_upload_and_reply():
    """post / image / file / audio / upload / reply（新出站能力）。"""
    with feishu_mock() as (base, srv):
        client = FeishuClient(_creds(), base_url=base)
        mid = client.send_post(
            receive_id="oc_chat_1",
            post={"zh_cn": {"title": "T", "content": [[{"tag": "text",
                                                        "text": "body"}]]}})
        assert mid.startswith("om_MSG-")
        msg = [r for r in srv.requests
               if r["path"].startswith(_MSG_PATH)][-1]
        assert msg["body"]["msg_type"] == "post"
        assert json.loads(msg["body"]["content"])["zh_cn"]["title"] == "T"

        tmp = Path(tempfile.mkdtemp(prefix="feishu_media_"))
        img = tmp / "a.png"
        img.write_bytes(b"PNG-DATA")
        img_key = client.upload_image(path=str(img))
        assert img_key.startswith("img_KEY-"), img_key
        upload = [r for r in srv.requests
                  if r["path"].startswith("/open-apis/im/v1/images")][-1]
        assert upload["content_type"].startswith("multipart/form-data")
        assert b'name="image"' in upload["raw"]
        mid_img = client.send_image(receive_id="oc_chat_1", image_key=img_key)
        assert mid_img.startswith("om_MSG-")
        msg_img = [r for r in srv.requests
                   if r["path"].startswith(_MSG_PATH)][-1]
        assert msg_img["body"]["msg_type"] == "image"
        assert json.loads(msg_img["body"]["content"])["image_key"] == img_key

        f = tmp / "a.txt"
        f.write_bytes(b"hello")
        file_key = client.upload_file(path=str(f), file_type="stream")
        assert file_key.startswith("file_KEY-"), file_key
        assert client.send_file(receive_id="oc_chat_1",
                                file_key=file_key).startswith("om_MSG-")
        assert client.send_audio(receive_id="oc_chat_1",
                                 file_key=file_key).startswith("om_MSG-")
        msg_audio = [r for r in srv.requests
                     if r["path"].startswith(_MSG_PATH)][-1]
        assert msg_audio["body"]["msg_type"] == "audio"
        assert send_media(client.tokens, receive_id="oc_chat_1",
                          file_key=file_key, image_key="img_cover",
                          base_url=base).startswith(
                              "om_MSG-")
        msg_media = [r for r in srv.requests
                     if r["path"].startswith(_MSG_PATH)][-1]
        assert msg_media["body"]["msg_type"] == "media"
        content = json.loads(msg_media["body"]["content"])
        assert content == {"file_key": file_key, "image_key": "img_cover"}, content

        reply_id = client.reply_message(
            message_id="om_parent", msg_type="text",
            content={"text": "reply"}, reply_in_thread=True)
        assert reply_id.startswith("om_REPLY-"), reply_id
        reply = [r for r in srv.requests
                 if r["path"].endswith("/reply")][-1]
        assert "/om_parent/reply" in reply["path"], reply["path"]
        assert reply["body"]["msg_type"] == "text"
        assert reply["body"]["reply_in_thread"] is True
        assert json.loads(reply["body"]["content"]) == {"text": "reply"}
    print("✅ post/image/file/audio/upload/reply（multipart + reply/thread）")


def test_config_resolution():
    """`[tools.feishu_notify]` 配置：默认值 / 覆盖 / `${VAR}` 凭证。"""
    cfg = load_pack_config({"feishu_notify": {
        "mode": "auto",
        "app_id": "${FS_TEST_ID}",
        "app_secret": "${FS_TEST_SECRET}",
        "default_target": "team",
        "targets": {"team": {"kind": "chat", "id": "${FS_TEST_CHAT}",
                             "label": "群"}},
    }}, _pack_dir)
    assert cfg["mode"] == "auto", cfg
    assert cfg["app_id"] == "${FS_TEST_ID}", cfg
    default = load_pack_config(None, _pack_dir)
    assert default["mode"] == "app", default
    assert default["max_file_bytes"] == 31457280, default
    assert default["max_image_bytes"] == 10485760, default
    assert default["max_opus_bytes"] == 31457280, default
    assert default["max_video_bytes"] == 31457280, default
    assert "max_media_bytes" not in default, default
    assert default["targets"] == {}, default
    over = load_pack_config({"feishu_notify": {"max_image_bytes": 1234}},
                            _pack_dir)
    assert over["max_image_bytes"] == 1234, over
    for key, val in (("max_file_bytes", 31457281),
                     ("max_image_bytes", 10485761),
                     ("max_opus_bytes", 31457281),
                     ("max_video_bytes", 31457281)):
        try:
            load_pack_config({"feishu_notify": {key: val}}, _pack_dir)
        except Exception as exc:  # FeishuError
            assert key in str(exc) and "上限" in str(exc), exc
        else:
            raise AssertionError(f"{key} 超平台上限应报错")
    saved = {k: os.environ.get(k) for k in
             ("FS_TEST_ID", "FS_TEST_SECRET")}
    try:
        for k in saved:
            os.environ.pop(k, None)
        assert resolve_app_credentials(cfg) is None, "未设 → None（不静默）"
        os.environ["FS_TEST_ID"] = "cli_x"
        os.environ["FS_TEST_SECRET"] = _SECRET_MARK
        creds = resolve_app_credentials(cfg)
        assert creds is not None and creds.app_id == "cli_x", creds
        assert creds.app_secret == _SECRET_MARK
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("✅ [tools.feishu_notify] 配置解析（默认/覆盖/${VAR}）")


if __name__ == "__main__":
    tests = [
        test_token_cache_refresh_and_invalidate,
        test_token_failures_and_zero_leak,
        test_send_text_card_and_chats,
        test_send_formats_media_upload_and_reply,
        test_send_failure_and_token_selfheal,
        test_config_resolution,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nfeishu_client 测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\nfeishu_client 测试全部通过 ✅（{len(tests)} 项）")
