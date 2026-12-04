"""
飞书长连接协议层（pbbp2 Frame + 最小 WebSocket——批 D3 2026-09-22）。

定位：**入站协议单源**（从 `.tmp/feishu_real/sniff_open_id.py` 真实验证稿
**提炼**——非无脑复制）：端点发现 + RFC6455 客户端子集 + pbbp2 帧编解码 +
DATA 必 ACK + 控制 ping。零新依赖（stdlib：socket/ssl/struct/json/urllib）。

协议要点（真实链路验证所得）：
- 端点：`POST {base_url}/callback/ws/endpoint`（体含 AppID/AppSecret）→
  响应 `data.URL`（**含 device_id 查询串——不回显、不落日志**）；
- 帧：protobuf 风格 wire（字段 1 seq / 2 log_id / 3 service / 4 method /
  5 headers(1=key,2=value) / 8 payload）；`method=0` 控制、`method=1` 数据；
- **DATA 必须 ACK**（同 seq/log_id/service + `biz_rt` 头 + payload
  `{"code":200}`）——否则飞书可能重推/断连；
- 心跳：约 60s 发控制帧 `type=ping`（服务端回 `type=pong`）；
- WS：二进制帧 + 客户端掩码；ping(0x9)→pong(0xA) 自动回；close(0x8) 抛错。

零泄漏纪律：端点 URL / App Secret / token 原文不进日志、异常消息与返回值
（`FeishuError.detail` 统一过 `scrub_secrets`；URL 只以布尔/长度形式出现）。

边界：本模块只做配对所需的连接/编解码/心跳；配对语义与写回在
`feishu_pairing.py`。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import threading
import time
from dataclasses import dataclass
from typing import Iterator
from urllib.parse import urlparse

from feishu_transport import (
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT_S,
    FeishuError,
    scrub_secrets,
)

WS_ENDPOINT_PATH = "/callback/ws/endpoint"

METHOD_CONTROL = 0
METHOD_DATA = 1

# wire 类型（protobuf 风格）
_WIRE_VARINT = 0
_WIRE_FIXED64 = 1
_WIRE_LEN = 2
_WIRE_FIXED32 = 5

DEFAULT_PING_INTERVAL_S = 60.0
DEFAULT_RECV_TIMEOUT_S = 5.0


# ============================================================
# pbbp2 Frame 编解码（零 protobuf 依赖）
# ============================================================

def _enc_varint(n: int) -> bytes:
    out = bytearray()
    n &= (1 << 64) - 1
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _enc_key(field_no: int, wire: int) -> bytes:
    return _enc_varint((field_no << 3) | wire)


def _enc_uint64(field_no: int, n: int) -> bytes:
    return _enc_key(field_no, _WIRE_VARINT) + _enc_varint(n)


def _enc_int32(field_no: int, n: int) -> bytes:
    return _enc_key(field_no, _WIRE_VARINT) + _enc_varint(n & 0xFFFFFFFF)


def _enc_bytes(field_no: int, raw: bytes) -> bytes:
    return _enc_key(field_no, _WIRE_LEN) + _enc_varint(len(raw)) + raw


def _enc_str(field_no: int, text: str) -> bytes:
    return _enc_bytes(field_no, text.encode("utf-8"))


def _enc_header(key: str, value: str) -> bytes:
    return _enc_str(1, key) + _enc_str(2, value)


def encode_frame(*, seq: int = 0, log_id: int = 0, service: int = 0,
                 method: int = 0,
                 headers: list[tuple[str, str]] | None = None,
                 payload: bytes = b"") -> bytes:
    """编码 pbbp2 帧（字段序与真实链路一致）。"""
    body = b"".join((
        _enc_uint64(1, seq),
        _enc_uint64(2, log_id),
        _enc_int32(3, service),
        _enc_int32(4, method),
    ))
    for key, value in (headers or []):
        body += _enc_bytes(5, _enc_header(key, value))
    if payload:
        body += _enc_bytes(8, payload)
    return body


def _dec_varint(data: bytes, i: int) -> tuple[int, int]:
    """解 varint（截断/超长 → ValueError——调用方转 FeishuError）。"""
    n = 0
    shift = 0
    while True:
        if i >= len(data):
            raise ValueError("varint 截断")
        byte = data[i]
        i += 1
        n |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return n, i
        shift += 7
        if shift > 70:
            raise ValueError("varint 过长")


def _decode_header(data: bytes) -> tuple[str, str]:
    i, key, value = 0, "", ""
    while i < len(data):
        k, i = _dec_varint(data, i)
        field_no, wire = k >> 3, k & 7
        if wire == _WIRE_LEN:
            ln, i = _dec_varint(data, i)
            raw = data[i:i + ln]
            if len(raw) < ln:
                raise ValueError("header 值截断")
            i += ln
            text = raw.decode("utf-8", errors="replace")
            if field_no == 1:
                key = text
            elif field_no == 2:
                value = text
        elif wire == _WIRE_VARINT:
            _, i = _dec_varint(data, i)
        elif wire == _WIRE_FIXED32:
            i += 4
        elif wire == _WIRE_FIXED64:
            i += 8
        else:
            raise ValueError(f"header 未知 wire {wire}")
    return key, value


@dataclass(frozen=True)
class Frame:
    """pbbp2 帧（解码结果——headers 保序，便于 ACK 原样回带）。"""

    seq: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: tuple[tuple[str, str], ...] = ()
    payload: bytes = b""

    @property
    def is_data(self) -> bool:
        return self.method == METHOD_DATA

    @property
    def is_control(self) -> bool:
        return self.method == METHOD_CONTROL

    def header(self, name: str) -> str:
        """按名取头（首个匹配；无 = ""）。"""
        for key, value in self.headers:
            if key == name:
                return value
        return ""

    def json_payload(self) -> dict:
        """payload 解 JSON（失败 = {}——调用方按需报错）。"""
        try:
            data = json.loads(self.payload.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}


def decode_frame(data: bytes) -> Frame:
    """解码 pbbp2 帧（未知 wire 跳过固定宽度；异常 → FeishuError）。"""
    i = 0
    seq = log_id = service = method = 0
    headers: list[tuple[str, str]] = []
    payload = b""
    try:
        while i < len(data):
            key, i = _dec_varint(data, i)
            field_no, wire = key >> 3, key & 7
            if wire == _WIRE_VARINT:
                value, i = _dec_varint(data, i)
                if field_no == 1:
                    seq = value
                elif field_no == 2:
                    log_id = value
                elif field_no == 3:
                    service = value
                elif field_no == 4:
                    method = value
            elif wire == _WIRE_LEN:
                ln, i = _dec_varint(data, i)
                chunk = data[i:i + ln]
                if len(chunk) < ln:
                    raise ValueError("字段截断")
                i += ln
                if field_no == 5:
                    headers.append(_decode_header(chunk))
                elif field_no == 8:
                    payload = chunk
            elif wire == _WIRE_FIXED32:
                if i + 4 > len(data):
                    raise ValueError("fixed32 截断")
                i += 4
            elif wire == _WIRE_FIXED64:
                if i + 8 > len(data):
                    raise ValueError("fixed64 截断")
                i += 8
            else:
                raise ValueError(f"未知 wire {wire}")
    except ValueError as exc:
        raise FeishuError("帧解码失败", detail=str(exc)) from exc
    return Frame(seq=seq, log_id=log_id, service=service, method=method,
                 headers=tuple(headers), payload=payload)


def ack_frame(frame: Frame) -> bytes:
    """DATA 帧的 ACK（同 seq/log_id/service + `biz_rt` + `{"code":200}`）。"""
    headers = list(frame.headers)
    if not any(key == "biz_rt" for key, _ in headers):
        headers.append(("biz_rt", "1"))
    return encode_frame(seq=frame.seq, log_id=frame.log_id,
                        service=frame.service, method=METHOD_DATA,
                        headers=headers,
                        payload=json.dumps({"code": 200}).encode("utf-8"))


def ping_frame(service_id: int) -> bytes:
    """控制 ping（约 60s 一次——保活）。"""
    return encode_frame(service=service_id, method=METHOD_CONTROL,
                        headers=[("type", "ping")])


# ============================================================
# 端点发现
# ============================================================

def fetch_ws_endpoint(app_id: str, app_secret: str,
                      base_url: str = DEFAULT_BASE_URL, *,
                      timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """取长连接端点 URL（`POST /callback/ws/endpoint`）。

    **零泄漏**：App Secret 只出现在请求体；URL（含 device_id）不在异常/
    日志中出现——异常只带业务码/HTTP 状态。
    """
    import urllib.error
    import urllib.request

    url = base_url.rstrip("/") + WS_ENDPOINT_PATH
    body = json.dumps({"AppID": app_id, "AppSecret": app_secret}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise FeishuError(f"长连接端点 HTTP {exc.code}",
                          http_status=int(exc.code)) from exc
    except urllib.error.URLError as exc:
        raise FeishuError("长连接端点网络失败",
                          detail=scrub_secrets(str(exc.reason), app_secret)) from exc
    except TimeoutError as exc:
        raise FeishuError(f"长连接端点超时（{timeout_s:g}s）") from exc
    try:
        data = json.loads(text or "{}")
    except Exception as exc:
        raise FeishuError("长连接端点响应非 JSON",
                          detail=scrub_secrets(text[:200], app_secret)) from exc
    if not isinstance(data, dict):
        raise FeishuError("长连接端点响应结构异常")
    code = data.get("code")
    if code not in (0, None):
        raise FeishuError(f"长连接端点业务失败 code={code}",
                          code=(int(code) if isinstance(code, int) else None),
                          detail=scrub_secrets(str(data.get("msg") or "")[:200],
                                               app_secret))
    ws_url = str(((data.get("data") or {}) if isinstance(data.get("data"), dict)
                  else {}).get("URL") or "")
    if not ws_url.startswith("ws"):
        raise FeishuError("长连接端点响应缺 URL")
    return ws_url


def service_id_of(ws_url: str) -> int:
    """从端点 URL 查询串取 service_id（缺 = 0）。"""
    query = urlparse(ws_url).query
    for part in query.split("&"):
        if part.startswith("service_id="):
            try:
                return int(part.split("=", 1)[1])
            except ValueError:
                return 0
    return 0


# ============================================================
# 最小 WebSocket 客户端（RFC6455 子集——binary/text/ping/pong/close）
# ============================================================

class MiniWS:
    """RFC6455 客户端子集（**仅** wss/ws 单帧；分片暂不支持——飞书未用）。

    线程模型：单线程读循环（`recv_binary`）；发送加锁（ACK/ping 与读并发）。
    """

    def __init__(self, url: str, *, timeout_s: float = 20.0) -> None:
        self._url = url
        self._timeout = float(timeout_s)
        self._sock: socket.socket | ssl.SSLSocket | None = None
        self._pending = b""
        self._send_lock = threading.Lock()

    # -- 连接 / 关闭 --------------------------------------------------
    def connect(self) -> None:
        """握手（失败 → FeishuError——**不含 URL/凭证**）。"""
        parsed = urlparse(self._url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        try:
            raw = socket.create_connection((host, port), timeout=self._timeout)
        except OSError as exc:
            raise FeishuError("长连接建立失败",
                              detail=scrub_secrets(str(exc))) from exc
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            try:
                self._sock = ctx.wrap_socket(raw, server_hostname=host)
            except OSError as exc:
                raw.close()
                raise FeishuError("长连接 TLS 握手失败",
                                  detail=scrub_secrets(str(exc))) from exc
        else:
            self._sock = raw
        self._sock.settimeout(self._timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(request)
        head = self._recv_until(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b"101" not in status:
            self.close()
            raise FeishuError("WebSocket 握手失败",
                              detail=status.decode("utf-8", "replace")[:200])

    def close(self) -> None:
        """发 close 帧并关连接（幂等；异常吞掉——收尾路径）。"""
        if self._sock is None:
            return
        try:
            self._send_ctrl(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass
        self._sock = None

    @property
    def connected(self) -> bool:
        return self._sock is not None

    # -- 收 ------------------------------------------------------------
    def _recv_until(self, sep: bytes) -> bytes:
        assert self._sock is not None
        buf = b""
        while sep not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise FeishuError("WebSocket 连接已关闭")
            buf += chunk
        head, rest = buf.split(sep, 1)
        self._pending = rest
        return head

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf, self._pending = self._pending, b""
        while len(buf) < n:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise FeishuError("WebSocket 连接已关闭")
            buf += chunk
        out, self._pending = buf[:n], buf[n:]
        return out

    def recv_binary(self, timeout_s: float | None = None) -> bytes:
        """读一条 binary/text 消息（ping 自动回 pong；close → FeishuError）。"""
        assert self._sock is not None
        if timeout_s is not None:
            self._sock.settimeout(float(timeout_s))
        try:
            while True:
                b0, b1 = self._recv_exact(2)
                opcode = b0 & 0x0F
                length = b1 & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._recv_exact(8))[0]
                masked = bool(b1 & 0x80)
                mask = self._recv_exact(4) if masked else b""
                data = self._recv_exact(length) if length else b""
                if masked:
                    data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                if opcode in (0x1, 0x2):        # text / binary
                    return data
                if opcode == 0x8:               # close
                    raise FeishuError("WebSocket 对端关闭")
                if opcode == 0x9:               # ping → pong
                    self._send_ctrl(0xA, data)
                    continue
                if opcode == 0xA:               # pong
                    continue
                # 其余（分片/保留）忽略——飞书未用
        finally:
            if timeout_s is not None and self._sock is not None:
                self._sock.settimeout(self._timeout)

    # -- 发 ------------------------------------------------------------
    def send_binary(self, payload: bytes) -> None:
        """发一条 binary 消息（客户端掩码——RFC6455 要求）。"""
        assert self._sock is not None
        with self._send_lock:
            header = bytearray([0x82])          # FIN + binary
            n = len(payload)
            if n < 126:
                header.append(0x80 | n)
            elif n < (1 << 16):
                header.append(0x80 | 126)
                header += struct.pack(">H", n)
            else:
                header.append(0x80 | 127)
                header += struct.pack(">Q", n)
            mask = os.urandom(4)
            header += mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            self._sock.sendall(bytes(header) + masked)

    def _send_ctrl(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        with self._send_lock:
            header = bytearray([0x80 | opcode])
            n = len(payload)
            if n < 126:
                header.append(0x80 | n)
            else:
                header.append(0x80 | 126)
                header += struct.pack(">H", n)
            mask = os.urandom(4)
            header += mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            self._sock.sendall(bytes(header) + masked)


# ============================================================
# 帧流（连接 → ping 保活 → 解码；ACK 由调用方决定）
# ============================================================

def iter_frames(ws: MiniWS, *, service_id: int,
                ping_interval_s: float = DEFAULT_PING_INTERVAL_S,
                recv_timeout_s: float = DEFAULT_RECV_TIMEOUT_S,
                stop: threading.Event | None = None,
                max_idle_s: float | None = None) -> Iterator[Frame]:
    """帧迭代器（生成器）：产出 DATA 帧；控制帧跳过；定时 ping。

    Args:
        ws: 已连接 MiniWS
        service_id: 端点查询串里的 service_id（ping/ACK 回带）
        ping_interval_s: 保活间隔（默认 60s——真实链路口径）
        recv_timeout_s: 单次读超时（超时 → 继续循环——不视为错误）
        stop: 可选 `threading.Event`——置位后返回（优雅退出）
        max_idle_s: 可选空闲上限（秒——**只按 DATA 帧计**；控制帧/pong 不计，
            否则自身 ping 的 pong 会不断重置空闲；None = 不限）

    Yields:
        Frame（method=DATA）
    """
    last_ping = time.time()
    last_frame = time.time()
    while True:
        if stop is not None and stop.is_set():
            return
        if max_idle_s is not None and time.time() - last_frame > max_idle_s:
            return
        now = time.time()
        if now - last_ping >= ping_interval_s:
            ws.send_binary(ping_frame(service_id))
            last_ping = now
        try:
            raw = ws.recv_binary(timeout_s=recv_timeout_s)
        except (socket.timeout, TimeoutError):
            continue
        frame = decode_frame(raw)
        if frame.is_control:
            continue                # 控制帧（含 pong）不计空闲——见 docstring
        if frame.is_data:
            last_frame = time.time()
            yield frame
