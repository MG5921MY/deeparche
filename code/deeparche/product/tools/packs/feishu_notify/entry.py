"""feishu_notify —— 飞书自包含出站通知工具（PLAN-000084 Task 2）。

能力：
- `feishu_send`：text / markdown / post / card，target / 显式 chat_id/open_id，
  reply / thread / mentions；
- `feishu_send_media`：本地图片 / 文件 / 音频 / 视频（视频原生 media 消息）；
- `feishu_targets`：列出 enabled 命名目标；
- `/feishu targets list|discover|test`。

配置唯一来源：`[tools.feishu_notify]`（含 `targets.*`）。本包不读顶层
`[feishu]` / `[feishu_notify]`，不 import 归档渠道。模块导入零副作用。
"""

from __future__ import annotations

from deeparche.core.command_grammar import CommandResult

import base64
import hashlib
import hmac
import json
import shutil
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from feishu_client import FeishuClient, resolve_app_credentials, resolve_env_ref
from feishu_audio import FeishuAudioError, to_opus
from feishu_config import load_pack_config
from feishu_pairing import (
    FeishuPairingManager,
    PairingError,
    PairingNeedsConfirm,
)
from feishu_send import send_media
from feishu_targets import (
    Target,
    format_targets,
    parse_targets,
    resolve_destination,
    resolve_target,
)
from feishu_transport import FeishuError, scrub_secrets

_PACK_DIR = Path(__file__).resolve().parent
_FORMATS = ("text", "markdown", "post", "card")


class FeishuNotifyError(Exception):
    """工具内错误（fail-visible——转成模型可读原因）。"""


# ============================================================
# 基础校验 / webhook
# ============================================================

def _manifest_description() -> str:
    with open(_PACK_DIR / "tool.toml", "rb") as f:
        desc = ((tomllib.load(f).get("tool") or {}).get("description") or "")
    if not desc.strip():
        raise FeishuNotifyError("feishu_notify: tool.toml 缺 description")
    return desc.strip()


def _resolve_webhook(cfg: dict) -> tuple[str, str]:
    url = resolve_env_ref(cfg.get("webhook") or "")
    secret = resolve_env_ref(cfg.get("webhook_secret") or "")
    return url, secret


def _validate_webhook_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise FeishuNotifyError(
            "webhook URL 非法（应为 http(s):// 完整地址）——请检查配置；"
            "错误信息不回显 URL")


def _sign(secret: str, timestamp: int) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"),
                      digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _webhook_payload(text: str, title: str, card: bool, cfg: dict,
                     secret: str) -> dict:
    if card:
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": str(cfg.get("card_template") or "blue"),
                },
                "elements": [{
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": text},
                }],
            },
        }
    else:
        payload = {"msg_type": "text", "content": {"text": text}}
    if secret:
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = _sign(secret, ts)
    return payload


def _webhook_post(url: str, payload: dict, timeout: float) -> tuple[int, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8", errors="replace")


def _webhook_response_error(status: int, body: str) -> str | None:
    if not (200 <= status < 300):
        return f"HTTP {status}（响应片段: {(body or '')[:200]}）"
    try:
        data = json.loads(body or "{}")
    except Exception:
        return f"响应非 JSON（片段: {(body or '')[:200]}）"
    if not isinstance(data, dict):
        return f"响应结构异常（片段: {(body or '')[:200]}）"
    code = data.get("code", data.get("StatusCode"))
    msg = data.get("msg", data.get("StatusMessage")) or ""
    if code in (0, None) and str(msg) in ("", "success"):
        return None
    if code is not None:
        return f"飞书返回错误 code={code}: {msg}"
    return f"响应无法识别为成功（片段: {(body or '')[:200]}）"


def _send_via_webhook(content: str, title: str, card: bool, cfg: dict,
                      timeout: float) -> str:
    url, secret = _resolve_webhook(cfg)
    if not url:
        raise FeishuNotifyError(
            "webhook 未配置——请设置 [tools.feishu_notify].webhook")
    _validate_webhook_url(url)
    payload = _webhook_payload(content, title, card, cfg, secret)
    try:
        status, resp_body = _webhook_post(url, payload, timeout)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = ""
        raise FeishuNotifyError(f"HTTP {exc.code}（响应片段: {detail}）") from exc
    except urllib.error.URLError as exc:
        raise FeishuNotifyError(
            f"网络失败: {scrub_secrets(str(exc.reason), url, secret)}") from exc
    except TimeoutError as exc:
        raise FeishuNotifyError(
            f"请求超时（{timeout:g}s）——网络不可达或飞书未响应") from exc
    except OSError as exc:
        raise FeishuNotifyError(
            f"网络错误: {scrub_secrets(str(exc), url, secret)}") from exc
    reason = _webhook_response_error(status, resp_body)
    if reason is not None:
        raise FeishuNotifyError(scrub_secrets(reason, url, secret))
    kind = "卡片" if card else "文本"
    sign_note = " · 加签" if secret else ""
    return (f"已发送（飞书自定义机器人 · {kind} · {len(content)} 字符 · "
            f"{time.strftime('%Y-%m-%d %H:%M:%S')}{sign_note}）")


# ============================================================
# 消息构造
# ============================================================

def _mention_text(mentions: list[str], *, post: bool = False) -> str:
    parts = []
    for uid in mentions:
        if post:
            parts.append(f'<at user_id="{uid}"></at>')
        else:
            parts.append(f'<at user_id="{uid}"></at>')
    return " ".join(parts)


def _build_card(content: str, title: str, cfg: dict,
                card_json: Any = None) -> dict:
    if card_json is not None:
        if isinstance(card_json, str):
            try:
                card_json = json.loads(card_json)
            except Exception as exc:
                raise FeishuNotifyError(f"card_json 不是合法 JSON: {exc}") from exc
        if not isinstance(card_json, dict):
            raise FeishuNotifyError("card_json 必须是对象")
        return card_json
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text",
                      "content": title or str(cfg.get("default_title") or "")},
            "template": str(cfg.get("card_template") or "blue"),
        },
        "elements": [{
            "tag": "div",
            "text": {"tag": "lark_md", "content": content},
        }],
    }


def _build_markdown_card(content: str, title: str, cfg: dict) -> dict:
    card: dict[str, Any] = {
        "config": {"wide_screen_mode": True},
        "elements": [{
            "tag": "div",
            "text": {"tag": "lark_md", "content": content},
        }],
    }
    if title:
        card["header"] = {
            "title": {"tag": "plain_text", "content": title},
            "template": str(cfg.get("card_template") or "blue"),
        }
    return card


def _build_post(content: str, title: str, mentions: list[str]) -> dict:
    paragraphs: list[list[dict]] = []
    for line in content.splitlines() or [""]:
        paragraphs.append([{"tag": "text", "text": line}])
    if mentions:
        if not paragraphs:
            paragraphs = [[]]
        paragraphs[-1].extend(
            {"tag": "at", "user_id": uid} for uid in mentions)
    return {"zh_cn": {"title": title, "content": paragraphs}}


def _build_message(content: str, fmt: str, title: str, mentions: list[str],
                   cfg: dict, card_json: Any = None
                   ) -> tuple[str, dict]:
    max_chars = int(cfg.get("max_chars") or 4000)
    if not content.strip():
        raise FeishuNotifyError("content 为空——必须提供通知正文")
    if len(content) > max_chars:
        raise FeishuNotifyError(
            f"正文过长（{len(content)} 字符 > 上限 {max_chars}）——"
            "请缩短或拆分（不静默截断）")
    mention_text = _mention_text(mentions)
    if fmt == "text":
        text = content + (f" {mention_text}" if mention_text else "")
        return "text", {"text": text}
    if fmt == "markdown":
        mention_card = " ".join(
            f'<at id="{uid}"></at>' for uid in mentions)
        text = content + (f" {mention_card}" if mention_card else "")
        return "interactive", _build_markdown_card(text, title, cfg)
    if fmt == "post":
        return "post", _build_post(content, title, mentions)
    if fmt == "card":
        mention_card = " ".join(
            f'<at id="{uid}"></at>' for uid in mentions)
        text = content + (f" {mention_card}" if mention_card else "")
        return "interactive", _build_card(text, title, cfg, card_json)
    raise FeishuNotifyError(
        f"format 非法：{fmt!r}（可用 {'/'.join(_FORMATS)}）")


# ============================================================
# 发送实现
# ============================================================

def _app_client(cfg: dict) -> FeishuClient:
    creds = resolve_app_credentials(cfg)
    if creds is None:
        raise FeishuNotifyError(
            "未配置飞书应用凭证——请设置 app_id/app_secret（支持 ${ENV}）")
    return FeishuClient(creds, base_url=str(cfg.get("base_url") or ""),
                        timeout_s=float(cfg.get("timeout_s") or 10.0))


def _dispatch_app(client: FeishuClient, *, receive_id: str,
                  receive_id_type: str, msg_type: str, content: dict,
                  reply_to: str = "", reply_in_thread: bool = False) -> str:
    if reply_to:
        return client.reply_message(
            message_id=reply_to, msg_type=msg_type, content=content,
            reply_in_thread=reply_in_thread)
    if msg_type == "text":
        return client.send_text(receive_id=receive_id,
                                text=str(content.get("text") or ""),
                                receive_id_type=receive_id_type)
    if msg_type == "interactive":
        return client.send_card(receive_id=receive_id, card=content,
                                receive_id_type=receive_id_type)
    if msg_type == "post":
        return client.send_post(receive_id=receive_id, post=content,
                                receive_id_type=receive_id_type)
    if msg_type == "image":
        return client.send_image(receive_id=receive_id,
                                 image_key=str(content.get("image_key") or ""),
                                 receive_id_type=receive_id_type)
    if msg_type == "file":
        return client.send_file(receive_id=receive_id,
                                file_key=str(content.get("file_key") or ""),
                                receive_id_type=receive_id_type)
    if msg_type == "audio":
        return client.send_audio(receive_id=receive_id,
                                 file_key=str(content.get("file_key") or ""),
                                 receive_id_type=receive_id_type)
    if msg_type == "media":
        return send_media(client.tokens, receive_id=receive_id,
                          file_key=str(content.get("file_key") or ""),
                          image_key=str(content.get("image_key") or ""),
                          receive_id_type=receive_id_type,
                          base_url=client.base_url,
                          timeout_s=client.timeout_s)
    raise FeishuNotifyError(f"不支持的 app 消息类型: {msg_type}")


def _target_label(name: str, target: Target | None) -> str:
    if target is None:
        return "显式目标"
    return f"{target.name}（{target.label}）"


def _send(pack_cfg: dict, work_dir: Path, *, content: str = "",
          format: str = "text", title: str = "", target: str = "",
          chat_id: str = "", open_id: str = "",
          reply_to_message_id: str = "", reply_in_thread: bool = False,
          mentions: list[str] | None = None,
          card_json: Any = None) -> str:
    """`feishu_send` 实现（永不向调用方抛异常）。"""
    try:
        cfg = pack_cfg
        mode = str(cfg.get("mode") or "app").lower()
        fmt = str(format or "text").strip().lower()
        if fmt not in _FORMATS:
            raise FeishuNotifyError(
                f"format 非法：{format!r}（可用 {'/'.join(_FORMATS)}）")
        if reply_in_thread and not reply_to_message_id:
            raise FeishuNotifyError(
                "reply_in_thread 需要同时提供 reply_to_message_id")
        mention_list = [str(x).strip() for x in (mentions or [])
                        if str(x).strip()]
        title = str(title or "").strip()
        if fmt in ("text", "markdown") and title:
            # 规格：title 仅 post/card 生效；此处忽略而非报错。
            title = ""
        msg_type, body = _build_message(
            content, fmt, title, mention_list, cfg, card_json)
        target_name = str(target or "").strip()
        explicit = bool(str(chat_id or "").strip() or str(open_id or "").strip())

        if mode == "webhook":
            if target_name or explicit:
                raise FeishuNotifyError(
                    "webhook 模式不支持 target/chat_id/open_id（webhook "
                    "绑定固定群）")
            if reply_to_message_id or reply_in_thread:
                raise FeishuNotifyError("webhook 模式不支持 reply/thread")
            if mention_list:
                raise FeishuNotifyError("webhook 模式不支持 mentions")
            if fmt not in ("text", "card"):
                raise FeishuNotifyError(
                    "webhook 模式只支持 text/card（markdown/post 请用 app）")
            if card_json is not None:
                raise FeishuNotifyError("webhook 模式不支持 card_json")
            return _send_via_webhook(content, title, fmt == "card", cfg,
                                     float(cfg.get("timeout_s") or 10.0))

        # app / auto：先解析目标；auto 在有显式目标时不允许 webhook 回退
        try:
            receive_id, receive_id_type, name, hit = resolve_destination(
                cfg, target=target_name, chat_id=chat_id, open_id=open_id)
            app_err = ""
        except FeishuError as exc:
            if mode == "webhook":
                raise
            receive_id = receive_id_type = name = ""
            hit = None
            app_err = str(exc)

        if mode == "auto":
            creds = resolve_app_credentials(cfg)
            if creds is not None and receive_id:
                client = _app_client(cfg)
                message_id = _dispatch_app(
                    client, receive_id=receive_id,
                    receive_id_type=receive_id_type, msg_type=msg_type,
                    content=body, reply_to=reply_to_message_id,
                    reply_in_thread=reply_in_thread)
                return (f"已发送（飞书 App Bot · {fmt} · message_id={message_id} · "
                        f"目标 {_target_label(name, hit)} · "
                        f"{time.strftime('%Y-%m-%d %H:%M:%S')}）")
            if explicit or target_name:
                raise FeishuNotifyError(
                    f"app 不可用且存在显式目标，不能用 webhook 冒充：{app_err}")
            url, _ = _resolve_webhook(cfg)
            if not url:
                raise FeishuNotifyError(
                    f"app 与 webhook 均未就绪：{app_err or 'app 凭证缺失'}")
            if reply_to_message_id or reply_in_thread or mention_list:
                raise FeishuNotifyError(
                    "webhook 回退不支持 reply/thread/mentions")
            if fmt not in ("text", "card"):
                raise FeishuNotifyError(
                    "webhook 回退只支持 text/card")
            return _send_via_webhook(content, title, fmt == "card", cfg,
                                     float(cfg.get("timeout_s") or 10.0))

        # mode == app
        if app_err:
            raise FeishuNotifyError(app_err)
        client = _app_client(cfg)
        message_id = _dispatch_app(
            client, receive_id=receive_id, receive_id_type=receive_id_type,
            msg_type=msg_type, content=body,
            reply_to=reply_to_message_id, reply_in_thread=reply_in_thread)
        return (f"已发送（飞书 App Bot · {fmt} · message_id={message_id} · "
                f"目标 {_target_label(name, hit)} · "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')}）")
    except (FeishuNotifyError, FeishuError, ValueError) as exc:
        return f"错误: {exc}"


# ============================================================
# 媒体
# ============================================================

_AUDIO_EXTS = {".opus", ".mp3", ".m4a", ".wav"}


def _local_file(work_dir: Path, raw: str, max_bytes: int,
                label: str = "媒体") -> Path:
    text = str(raw or "").strip()
    if not text:
        raise FeishuNotifyError(f"{label}路径为空")
    if "://" in text:
        raise FeishuNotifyError("只接受本地文件路径，不接受 URL")
    p = Path(text).expanduser()
    if not p.is_absolute():
        p = work_dir / p
    p = p.resolve()
    try:
        p.relative_to(work_dir.resolve())
    except ValueError as exc:
        raise FeishuNotifyError(
            f"媒体路径必须位于 work_dir 内：{text}") from exc
    if not p.is_file():
        raise FeishuNotifyError(f"{label}文件不存在或不是文件：{text}")
    if p.stat().st_size > max_bytes:
        raise FeishuNotifyError(
            f"{label}过大（{p.stat().st_size} bytes > 上限 "
            f"{max_bytes} bytes）：{text}")
    return p


def _send_media(pack_cfg: dict, work_dir: Path, *,
                image_paths: list[str] | None = None,
                file_paths: list[str] | None = None,
                audio_path: str = "", video_path: str = "",
                cover_path: str = "",
                text: str = "", target: str = "", chat_id: str = "",
                open_id: str = "", reply_to_message_id: str = "",
                reply_in_thread: bool = False) -> str:
    """`feishu_send_media` 实现（先全量校验，再发送；失败标注已发条数）。"""
    sent: list[str] = []
    converted_dir: Path | None = None
    audio_upload_path: Path | None = None
    try:
        cfg = pack_cfg
        mode = str(cfg.get("mode") or "app").lower()
        if mode == "webhook":
            raise FeishuNotifyError("webhook 模式不支持媒体发送")
        if reply_in_thread and not reply_to_message_id:
            raise FeishuNotifyError(
                "reply_in_thread 需要同时提供 reply_to_message_id")
        categories = [
            ("image", list(image_paths or [])),
            ("file", list(file_paths or [])),
            ("audio", [audio_path] if str(audio_path or "").strip() else []),
            ("video", [video_path] if str(video_path or "").strip() else []),
        ]
        chosen = [(name, paths) for name, paths in categories if paths]
        if len(chosen) != 1:
            raise FeishuNotifyError(
                "image_paths / file_paths / audio_path / video_path 四类媒体"
                "必须且只能给一类")
        category, paths = chosen[0]
        cover_requested = bool(str(cover_path or "").strip())
        if cover_requested and category != "video":
            raise FeishuNotifyError(
                "cover_path 只能与 video_path 一起使用")
        receive_id, receive_id_type, name, hit = resolve_destination(
            cfg, target=target, chat_id=chat_id, open_id=open_id)
        client = _app_client(cfg)
        max_file = int(cfg.get("max_file_bytes") or 31457280)
        max_image = int(cfg.get("max_image_bytes") or 10485760)
        max_opus = int(cfg.get("max_opus_bytes") or 31457280)
        max_video = int(cfg.get("max_video_bytes") or 31457280)
        cover_file = (_local_file(work_dir, cover_path, max_image, "视频封面")
                      if cover_requested else None)

        # 先全量校验媒体路径；任何失败都不得先发 caption。
        if category == "image":
            resolved: list[Path] = [
                _local_file(work_dir, raw, max_image, "图片")
                for raw in paths]
        elif category == "file":
            resolved = [
                _local_file(work_dir, raw, max_file, "文件")
                for raw in paths]
        elif category == "audio":
            source_limit = (max_opus
                            if paths[0].lower().endswith(".opus")
                            else max_file)
            label = "音频" if source_limit == max_opus else "音频源"
            resolved = [_local_file(work_dir, paths[0], source_limit, label)]
        else:
            resolved = [_local_file(work_dir, paths[0], max_video, "视频")]
        caption = str(text or "").strip()
        max_chars = int(cfg.get("max_chars") or 4000)
        if len(caption) > max_chars:
            raise FeishuNotifyError(
                f"caption 过长（{len(caption)} 字符 > 上限 {max_chars}）——"
                "未发送任何内容")

        # 非 opus 音频先转换（成功后才允许发 caption；失败零外发）。
        if category == "audio" and resolved[0].suffix.lower() != ".opus":
            converted = to_opus(
                resolved[0], work_dir=work_dir, max_bytes=max_opus)
            converted_dir = converted.parent
            audio_upload_path = converted

        def _send_one(msg_type: str, content: dict) -> str:
            return _dispatch_app(
                client, receive_id=receive_id,
                receive_id_type=receive_id_type, msg_type=msg_type,
                content=content, reply_to=reply_to_message_id,
                reply_in_thread=reply_in_thread)

        cover_key = ""
        if cover_file is not None:
            # 封面先上传；失败时异常在发送 caption 之前抛出——零消息外发。
            cover_key = client.upload_image(path=str(cover_file))

        if caption:
            sent.append(_dispatch_app(
                client, receive_id=receive_id,
                receive_id_type=receive_id_type, msg_type="text",
                content={"text": caption},
                reply_to=reply_to_message_id,
                reply_in_thread=reply_in_thread))

        notes: list[str] = []
        if category == "image":
            for p in resolved:
                key = client.upload_image(path=str(p))
                sent.append(_send_one("image", {"image_key": key}))
            kind = "图片"
        elif category == "file":
            for p in resolved:
                key = client.upload_file(path=str(p), file_type="stream",
                                         file_name=p.name)
                sent.append(_send_one("file", {"file_key": key}))
            kind = "文件"
        elif category == "audio":
            p = audio_upload_path or resolved[0]
            key = client.upload_file(path=str(p), file_type="opus",
                                     file_name=p.name)
            sent.append(_send_one("audio", {"file_key": key}))
            kind = "音频"
            if converted_dir is not None:
                notes.append("已转 opus")
        else:
            p = resolved[0]
            key = client.upload_file(path=str(p), file_type="mp4",
                                     file_name=p.name)
            content = {"file_key": key}
            if cover_key:
                content["image_key"] = cover_key
            sent.append(_send_one("media", content))
            kind = "视频"
            notes.append("原生视频消息")
            if cover_key:
                notes.append("视频封面")

        note = f"；{'；'.join(notes)}" if notes else ""
        if converted_dir is not None:
            shutil.rmtree(converted_dir, ignore_errors=True)
        return (f"已发送（飞书 App Bot · {kind} · {len(sent)} 条 · "
                f"message_id={','.join(sent)} · 目标 {_target_label(name, hit)} · "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')}{note}）")
    except (FeishuNotifyError, FeishuAudioError, FeishuError,
            ValueError, OSError) as exc:
        if converted_dir is not None:
            shutil.rmtree(converted_dir, ignore_errors=True)
        partial = f"（已发送 {len(sent)} 条）" if sent else ""
        return f"错误: {exc}{partial}"


# ============================================================
# targets / 命令
# ============================================================

def _targets_text(cfg: dict) -> str:
    lines = format_targets(cfg)
    if not lines:
        return "没有 enabled target（请配置 [tools.feishu_notify.targets.*]）"
    return "name | kind | label | description | tags | status | default\n" + \
        "\n".join(lines)


def _cmd_targets_discover(cfg: dict) -> str:
    client = _app_client(cfg)
    chats = client.list_chats(page_size=50)
    if not chats:
        return "机器人当前不在任何群中（或缺少 im:chat 权限）"
    lines = ["chat_id | name"]
    for chat in chats:
        lines.append(f"{chat.get('chat_id', '')} | {chat.get('name', '')}")
    return "\n".join(lines)


def _cmd_targets_test(cfg: dict, name: str) -> str:
    target = resolve_target(cfg, name)
    client = _app_client(cfg)
    mid = client.send_text(
        receive_id=target.id, text=f"DeepArche 飞书目标测试：{target.label}",
        receive_id_type=target.receive_id_type)
    return f"已发送测试消息到 {target.name}（{target.label}）· message_id={mid}"


def _format_pair_status(state: dict) -> str:
    status = str(state.get("status") or "idle")
    if status == "idle":
        return "当前无配对"
    if status == "pending":
        return (
            f"pending: name={state.get('name')} kind={state.get('kind')} "
            f"label={state.get('label')} 剩余={state.get('remaining_s', 0)}s "
            f"尝试={state.get('attempts', 0)}/{state.get('max_attempts', 5)}")
    if status == "success":
        written = state.get("written") or {}
        out = (
            f"success: target={state.get('name')} kind={state.get('kind')} "
            f"label={state.get('label')} id={written.get('id_masked', '')} "
            f"env={written.get('env', '')} toml={written.get('toml', '')}")
        if written.get("default_target"):
            out += (f'\n已将首个 target "{written["default_target"]}" '
                    "自动设为默认 target")
        return out
    if status == "timeout":
        return f"timeout: {state.get('reason') or '配对超时'}"
    if status == "cancelled":
        return f"cancelled: {state.get('reason') or '配对已取消'}"
    return status


def _cmd_feishu(pack_cfg: dict, work_dir: Path, pairing: FeishuPairingManager,
                ctx, arg: str) -> CommandResult:
    from deeparche.core.command_grammar import (
        CommandResult, has_unclosed_quote, tokenize)
    _tokens = tokenize(arg or "")
    if has_unclosed_quote(_tokens):
        ctx.emit("引号未闭合——请补全引号后重试", "err")
        return CommandResult.user_error("unexpected_argument", "")
    parts = [token.value for token in _tokens]
    if not parts or parts[0] in ("help", "-h", "--help"):
        ctx.emit(
            "用法：/feishu targets list|discover|test <name>；"
            "/feishu pair <name> <chat|user> [label] [--no-default] | pair status | pair cancel；"
            "配置见 [tools.feishu_notify]", "info")
        return CommandResult.ok_result()
    if parts[0] == "pair":
        if len(parts) == 2 and parts[1] in ("status", "cancel"):
            try:
                state = (pairing.status() if parts[1] == "status"
                         else pairing.cancel())
            except PairingError as exc:
                ctx.emit(f"错误: {exc}", "err")
                return CommandResult.user_error("pairing_failed", str(exc))
            ctx.emit(_format_pair_status(state),
                     "info" if parts[1] == "status" else "ok")
            return CommandResult.ok_result()
        if len(parts) >= 3:
            name, kind = parts[1], parts[2]
            auto_default = "--no-default" not in parts[3:]
            label = " ".join(
                token for token in parts[3:] if token != "--no-default").strip()
            try:
                existing = pairing.existing_target(name)
            except (PairingError, FeishuError) as exc:
                ctx.emit(f"错误: {exc}", "err")
                return CommandResult.user_error("pairing_failed", str(exc))
            if existing is not None:
                ctx.emit(
                    f"target {name} 已存在：kind={existing.kind} "
                    f"label={existing.label} id={existing.masked_id()}", "info")
                if not ctx.confirm(f"确认重新配对并覆盖 target {name}？"):
                    ctx.emit("已取消（未修改既有 target）", "err")
                    return CommandResult.ok_result()
            try:
                state = pairing.start(
                    name, kind, label, replace=existing is not None,
                    auto_default=auto_default)
            except PairingNeedsConfirm as exc:
                ctx.emit(f"错误: {exc}", "err")
                return CommandResult.user_error("confirmation_required", str(exc))
            except PairingError as exc:
                ctx.emit(f"错误: {exc}", "err")
                return CommandResult.user_error("pairing_failed", str(exc))
            ctx.emit(
                f"配对已开始：name={state['name']}, kind={state['kind']}",
                "ok")
            ctx.emit(
                f"配对码：{state['code']}（5 分钟有效，最多 5 次尝试）",
                "info")
            if state["kind"] == "chat":
                ctx.emit(
                    f"请在目标群中 @本机器人 后发送：pair {state['code']}",
                    "info")
                ctx.emit(
                    "（群聊通常需要 @ 机器人才会转发；若发送后无响应，"
                    "请确认 @ 的是本机器人）", "info")
            else:
                ctx.emit(
                    f"请在目标用户私聊中发送：pair {state['code']}", "info")
            ctx.emit("查看状态：/feishu pair status；取消：/feishu pair cancel",
                     "info")
            return CommandResult.ok_result()
        ctx.emit("用法：/feishu pair <name> <chat|user> [label] [--no-default] | "
                 "pair status | pair cancel", "err")
        return CommandResult.user_error("missing_value", "")
    if parts[0] != "targets" or len(parts) < 2:
        ctx.emit("用法：/feishu targets list|discover|test <name> | "
                 "pair <name> <chat|user> [label] [--no-default]", "err")
        return CommandResult.user_error("unknown_subcommand", "")
    sub = parts[1].lower()
    try:
        if sub == "list" and len(parts) == 2:
            ctx.emit(_targets_text(pack_cfg), "info")
            return CommandResult.ok_result()
        if sub == "discover" and len(parts) == 2:
            ctx.emit(_cmd_targets_discover(pack_cfg), "info")
            return CommandResult.ok_result()
        if sub == "test" and len(parts) == 3:
            ctx.emit(_cmd_targets_test(pack_cfg, parts[2]), "ok")
            return CommandResult.ok_result()
        ctx.emit("用法：/feishu targets list|discover|test <name>", "err")
        return CommandResult.user_error("missing_value", "")
    except (FeishuNotifyError, FeishuError, ValueError) as exc:
        ctx.emit(f"错误: {exc}", "err")
        return CommandResult.user_error("feishu_failed", str(exc))


# ============================================================
# 注册
# ============================================================

def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    """注册 3 工具 + `/feishu`（pack 自持；配置唯一来源 tools.feishu_notify）。"""
    cfg = load_pack_config(tools_config, _PACK_DIR)
    parse_targets(cfg)  # 配置结构/default_target 早期 fail-visible
    work = Path(work_dir).expanduser().resolve()
    description = _manifest_description()

    def _refresh_target(name: str, kind: str, key: str, label: str,
                        _target_id: str, _env_path: str, _toml_path: str) -> None:
        targets = cfg.setdefault("targets", {})
        current = dict(targets.get(name) or {})
        current.update({
            "kind": kind, "id": "${" + key + "}",
            "label": label, "enabled": True,
        })
        targets[name] = current

    pairing = FeishuPairingManager(cfg, work, on_written=_refresh_target)

    def _tool_send(**kwargs) -> str:
        return _send(cfg, work, **kwargs)

    def _tool_media(**kwargs) -> str:
        return _send_media(cfg, work, **kwargs)

    def _tool_targets(**_kwargs) -> str:
        try:
            return _targets_text(cfg)
        except (FeishuNotifyError, FeishuError, ValueError) as exc:
            return f"错误: {exc}"

    def _tool_cmd(ctx, arg: str) -> CommandResult:
        return _cmd_feishu(cfg, work, pairing, ctx, arg)

    registry.add(
        name="feishu_send",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "content": {"type": "string",
                            "description": "通知正文（text/markdown/post/card "
                                           "的唯一正文源）"},
                "format": {"type": "string",
                           "enum": ["text", "markdown", "post", "card"],
                           "default": "text"},
                "title": {"type": "string",
                          "description": "标题（仅 post/card 生效）"},
                "target": {"type": "string",
                           "description": "命名目标；缺省 default_target"},
                "chat_id": {"type": "string",
                            "description": "显式群目标；与 target/open_id 互斥"},
                "open_id": {"type": "string",
                            "description": "显式私聊目标；与 target/chat_id 互斥"},
                "reply_to_message_id": {"type": "string"},
                "reply_in_thread": {"type": "boolean", "default": False},
                "mentions": {"type": "array",
                              "items": {"type": "string"},
                              "description": "用户 open_id 列表"},
                "card_json": {"type": "object",
                              "description": "仅 format=card；覆盖默认卡片"},
            },
            "required": ["content"],
        },
        fn=_tool_send,
        network_access=True,
        writes_local=False,
        read_only=False,
        risk_level="medium",
        resource_args={
            "target": "net", "chat_id": "net", "open_id": "net",
            "reply_to_message_id": "net", "mentions": "net",
        },
    )

    registry.add(
        name="feishu_send_media",
        description=("经飞书发送本地图片/文件/音频/视频（视频原生 media 消息；"
                     "可选 cover_path 作为视频封面）；"
                     "路径只能是 work_dir 内本地文件，不接受 URL。"
                     "若提供 text，会先单独发送一条文本，再发送媒体；"
                     "每个媒体条目各发一条消息"
                     "（消息数 = (text?1:0) + 媒体条目数）。"),
        parameters={
            "type": "object",
            "properties": {
                "image_paths": {"type": "array",
                                "items": {"type": "string"}},
                "file_paths": {"type": "array",
                               "items": {"type": "string"}},
                "audio_path": {"type": "string"},
                "video_path": {"type": "string"},
                "cover_path": {
                    "type": "string",
                    "description": "可选视频封面图片路径；仅与 video_path 一起使用",
                },
                "text": {"type": "string",
                         "description": "媒体附带说明（先发文本）"},
                "target": {"type": "string"},
                "chat_id": {"type": "string"},
                "open_id": {"type": "string"},
                "reply_to_message_id": {"type": "string"},
                "reply_in_thread": {"type": "boolean", "default": False},
            },
            "anyOf": [
                {"required": ["image_paths"]},
                {"required": ["file_paths"]},
                {"required": ["audio_path"]},
                {"required": ["video_path"]},
            ],
        },
        fn=_tool_media,
        network_access=True,
        writes_local=False,
        read_only=False,
        risk_level="high",
        resource_args={
            "target": "net",
            "image_paths": "fs", "file_paths": "fs",
            "audio_path": "fs", "video_path": "fs", "cover_path": "fs",
            "chat_id": "net", "open_id": "net",
        },
    )

    registry.add(
        name="feishu_targets",
        description="列出飞书 enabled 命名目标（name/kind/label/tags/default）。",
        parameters={"type": "object", "properties": {},
                    "additionalProperties": False},
        fn=_tool_targets,
        network_access=False,
        writes_local=False,
        read_only=True,
        risk_level="low",
    )

    from deeparche.core.tools import CommandDef
    from deeparche.core.command_grammar import A, F, G
    registry.add_command(CommandDef(
        "/feishu",
        "飞书目标：help | targets list|discover|test <name> | "
        "pair <name> <chat|user> [label] [--no-default] | pair status | pair cancel",
        _tool_cmd,
        grammar=G(subs={
            "help": G(),
            "targets": G(subs={
                "list": G(), "discover": G(),
                "test": G(positionals=(A("feishu_targets", name="name",
                                          required=True),)),
            }, label_source="feishu_args"),
            "pair": G(
                subs={"status": G(), "cancel": G()},
                positionals=(A("feishu_targets", name="name",
                               required=True),
                             A("feishu_kinds", name="kind", required=True,
                               choices=("chat", "user")),
                             A("none", name="label", free_text=True)),
                flags=(F("--no-default"),), label_source="feishu_args"),
        }, label_source="feishu_args")))
