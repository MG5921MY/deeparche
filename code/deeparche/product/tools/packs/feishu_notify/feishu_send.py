"""
飞书消息发送（im/v1/messages——出站单源；批 D2′ 2026-09-22）。

- `send_text` / `send_card`：POST `/open-apis/im/v1/messages`（`receive_id_type`
  默认 `chat_id`）→ 返回 `message_id`；
- `list_chats`：GET `/open-apis/im/v1/chats`（机器人所在群列表——用于确定
  测试/默认目标；需 `im:chat` 类 scope）；
- token 失效自愈：命中"token 失效"业务码 → `invalidate` + **重试一次**（单源
  在 `token.py`——本模块不缓存 token）；
- 失败 fail-visible（`FeishuError`——业务码/HTTP 状态；token/secret 不进消息）。

边界：仅**出站**；无长连接、无事件订阅、无入站。
"""

from __future__ import annotations

import json
from pathlib import Path

from feishu_token import TokenManager
from feishu_transport import (
    DEFAULT_TIMEOUT_S,
    FeishuError,
    check_business,
    delete_json,
    get_json,
    patch_json,
    post_json,
    post_multipart,
)

_MESSAGES_PATH = "/open-apis/im/v1/messages"
_CHATS_PATH = "/open-apis/im/v1/chats"

# token 失效业务码（命中 → 作废缓存重试一次；飞书文档常见值）
_TOKEN_EXPIRED_CODES = frozenset({99991661, 99991663, 99991664, 99991668})


def _auth_headers(token: str) -> dict:
    """Bearer 头（token 只在内存——不回显）。"""
    return {"Authorization": f"Bearer {token}"}


def _send(token_manager: TokenManager, *, receive_id: str,
          receive_id_type: str, msg_type: str, content: dict,
          base_url: str, timeout_s: float) -> str:
    """发送一次（含 token 失效自愈——重试一次）。返回 message_id。"""
    payload = {
        "receive_id": receive_id,
        "msg_type": msg_type,
        # 飞书要求 content 为 **JSON 字符串**（非嵌套对象）
        "content": json.dumps(content, ensure_ascii=False),
    }
    last_exc: FeishuError | None = None
    for attempt in (1, 2):
        token = token_manager.get_token()
        try:
            status, data = post_json(
                base_url, _MESSAGES_PATH, payload,
                query={"receive_id_type": receive_id_type},
                timeout=timeout_s, headers=_auth_headers(token),
                secrets=(token,))
            check_business(data, what="发送消息", status=status, secrets=(token,))
            message_id = str(((data.get("data") or {}) if isinstance(
                data.get("data"), dict) else {}).get("message_id") or "")
            if not message_id:
                raise FeishuError("发送响应缺 message_id", http_status=status)
            return message_id
        except FeishuError as exc:
            last_exc = exc
            if attempt == 1 and exc.code in _TOKEN_EXPIRED_CODES:
                token_manager.invalidate()   # 缓存作废——重试一次
                continue
            raise
    raise last_exc if last_exc else FeishuError("发送失败")  # 不可达（防御）


def send_text(token_manager: TokenManager, *, receive_id: str,
              text: str, receive_id_type: str = "chat_id",
              base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送文本消息 → message_id（失败 FeishuError——fail-visible）。"""
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="text",
                 content={"text": text}, base_url=base_url,
                 timeout_s=timeout_s)

def send_card(token_manager: TokenManager, *, receive_id: str, card: dict,
              receive_id_type: str = "chat_id",
              base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送交互卡片（`msg_type=interactive`——card 为卡片 JSON 对象）→ message_id。"""
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="interactive",
                 content=card, base_url=base_url,
                 timeout_s=timeout_s)


def send_post(token_manager: TokenManager, *, receive_id: str, post: dict,
              receive_id_type: str = "chat_id",
              base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送富文本 post（`msg_type=post`）→ message_id。"""
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="post",
                 content=post, base_url=base_url, timeout_s=timeout_s)


def send_image(token_manager: TokenManager, *, receive_id: str,
               image_key: str, receive_id_type: str = "chat_id",
               base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送图片消息（已上传 image_key）→ message_id。"""
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="image",
                 content={"image_key": image_key}, base_url=base_url,
                 timeout_s=timeout_s)


def send_file(token_manager: TokenManager, *, receive_id: str,
              file_key: str, receive_id_type: str = "chat_id",
              base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送文件消息（已上传 file_key）→ message_id。"""
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="file",
                 content={"file_key": file_key}, base_url=base_url,
                 timeout_s=timeout_s)


def send_audio(token_manager: TokenManager, *, receive_id: str,
               file_key: str, receive_id_type: str = "chat_id",
               base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送音频消息（已上传 file_key）→ message_id。"""
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="audio",
                 content={"file_key": file_key}, base_url=base_url,
                 timeout_s=timeout_s)


def send_media(token_manager: TokenManager, *, receive_id: str,
               file_key: str, image_key: str = "",
               receive_id_type: str = "chat_id",
               base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """发送视频消息（已上传 mp4 file_key；image_key 可选=封面）。"""
    content = {"file_key": file_key}
    if image_key:
        content["image_key"] = image_key
    return _send(token_manager, receive_id=receive_id,
                 receive_id_type=receive_id_type, msg_type="media",
                 content=content, base_url=base_url,
                 timeout_s=timeout_s)


def reply_message(token_manager: TokenManager, *, message_id: str,
                  msg_type: str, content: dict, reply_in_thread: bool = False,
                  base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """回复消息（`/messages/:id/reply`）→ 新 message_id。"""
    path = f"{_MESSAGES_PATH}/{message_id}/reply"
    payload = {
        "content": json.dumps(content, ensure_ascii=False),
        "msg_type": msg_type,
    }
    if reply_in_thread:
        payload["reply_in_thread"] = True
    last_exc: FeishuError | None = None
    for attempt in (1, 2):
        token = token_manager.get_token()
        try:
            status, data = post_json(
                base_url, path, payload, timeout=timeout_s,
                headers=_auth_headers(token), secrets=(token,))
            check_business(data, what="回复消息", status=status,
                           secrets=(token,))
            _d = data.get("data")
            mid = str((_d if isinstance(_d, dict) else {}).get(
                "message_id") or "")
            if not mid:
                raise FeishuError("回复响应缺 message_id", http_status=status)
            return mid
        except FeishuError as exc:
            last_exc = exc
            if attempt == 1 and exc.code in _TOKEN_EXPIRED_CODES:
                token_manager.invalidate()
                continue
            raise
    raise last_exc if last_exc else FeishuError("回复消息失败")


def upload_image(token_manager: TokenManager, *, path: str,
                 base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """上传图片（`/im/v1/images`）→ image_key。"""
    file_path = Path(path)
    raw = file_path.read_bytes()
    last_exc: FeishuError | None = None
    for attempt in (1, 2):
        token = token_manager.get_token()
        try:
            status, data = post_multipart(
                base_url, "/open-apis/im/v1/images",
                fields={"image_type": "message"},
                files=[("image", file_path.name, raw,
                        "application/octet-stream")],
                timeout=timeout_s, headers=_auth_headers(token),
                secrets=(token,))
            check_business(data, what="上传图片", status=status,
                           secrets=(token,))
            _d = data.get("data")
            key = str((_d if isinstance(_d, dict) else {}).get(
                "image_key") or "")
            if not key:
                raise FeishuError("上传图片响应缺 image_key", http_status=status)
            return key
        except FeishuError as exc:
            last_exc = exc
            if attempt == 1 and exc.code in _TOKEN_EXPIRED_CODES:
                token_manager.invalidate()
                continue
            raise
    raise last_exc if last_exc else FeishuError("上传图片失败")


def upload_file(token_manager: TokenManager, *, path: str,
                file_type: str = "stream", file_name: str = "",
                base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """上传文件（`/im/v1/files`）→ file_key。"""
    file_path = Path(path)
    raw = file_path.read_bytes()
    name = file_name or file_path.name
    last_exc: FeishuError | None = None
    for attempt in (1, 2):
        token = token_manager.get_token()
        try:
            status, data = post_multipart(
                base_url, "/open-apis/im/v1/files",
                fields={"file_type": file_type, "file_name": name},
                files=[("file", name, raw, "application/octet-stream")],
                timeout=timeout_s, headers=_auth_headers(token),
                secrets=(token,))
            check_business(data, what="上传文件", status=status,
                           secrets=(token,))
            _d = data.get("data")
            key = str((_d if isinstance(_d, dict) else {}).get(
                "file_key") or "")
            if not key:
                raise FeishuError("上传文件响应缺 file_key", http_status=status)
            return key
        except FeishuError as exc:
            last_exc = exc
            if attempt == 1 and exc.code in _TOKEN_EXPIRED_CODES:
                token_manager.invalidate()
                continue
            raise
    raise last_exc if last_exc else FeishuError("上传文件失败")


def update_card(token_manager: TokenManager, *, message_id: str, card: dict,
                base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """更新卡片消息（S6d——`PATCH /im/v1/messages/:message_id`；改态单源）。

    与发送同纪律：token 失效自愈（重试一次）；失败 FeishuError（fail-visible）。
    body 仅 `content`（飞书"更新卡片"契约——不带 receive_id/msg_type）。

    Returns: 更新后的 message_id（响应缺省时回传入参）。
    """
    path = f"{_MESSAGES_PATH}/{message_id}"
    payload = {"content": json.dumps(card, ensure_ascii=False)}
    last_exc: FeishuError | None = None
    for attempt in (1, 2):
        token = token_manager.get_token()
        try:
            status, data = patch_json(base_url, path, payload,
                                      timeout=timeout_s,
                                      headers=_auth_headers(token),
                                      secrets=(token,))
            check_business(data, what="更新卡片", status=status, secrets=(token,))
            mid = str(((data.get("data") or {}) if isinstance(
                data.get("data"), dict) else {}).get("message_id") or "")
            return mid or message_id
        except FeishuError as exc:
            last_exc = exc
            if attempt == 1 and exc.code in _TOKEN_EXPIRED_CODES:
                token_manager.invalidate()   # 缓存作废——重试一次
                continue
            raise
    raise last_exc if last_exc else FeishuError("更新卡片失败")  # 不可达（防御）


def add_reaction(token_manager: TokenManager, *, message_id: str,
                 emoji_type: str, base_url: str,
                 timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
    """给消息加**表情回复**（T33——应用身份 tenant token）→ reaction_id。

    与 send_* 同纪律：token 失效自愈（重试一次）；失败 FeishuError
    （fail-visible，**不静默**）。emoji_type 由调用方给（飞书枚举）。
    """
    path = f"{_MESSAGES_PATH}/{message_id}/reactions"
    payload = {"reaction_type": {"emoji_type": emoji_type}}
    last_exc: FeishuError | None = None
    for attempt in (1, 2):
        token = token_manager.get_token()
        try:
            status, data = post_json(
                base_url, path, payload, timeout=timeout_s,
                headers=_auth_headers(token), secrets=(token,))
            check_business(data, what="添加表情回复", status=status,
                           secrets=(token,))
            _d = data.get("data")
            rid = str((_d if isinstance(_d, dict) else {}).get(
                "reaction_id") or "")
            if not rid:
                raise FeishuError("添加表情回复响应缺 reaction_id",
                                  http_status=status)
            return rid
        except FeishuError as exc:
            last_exc = exc
            if attempt == 1 and exc.code in _TOKEN_EXPIRED_CODES:
                token_manager.invalidate()
                continue
            raise
    raise last_exc if last_exc else FeishuError("添加表情回复失败")


def delete_reaction(token_manager: TokenManager, *, message_id: str,
                    reaction_id: str, base_url: str,
                    timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
    """删除**自己**加的表情回复（T33 换态；失败 fail-visible）。"""
    path = f"{_MESSAGES_PATH}/{message_id}/reactions/{reaction_id}"
    token = token_manager.get_token()
    status, data = delete_json(
        base_url, path, {}, timeout=timeout_s,
        headers=_auth_headers(token), secrets=(token,))
    check_business(data, what="删除表情回复", status=status,
                   secrets=(token,))


def list_chats(token_manager: TokenManager, *, page_size: int = 20,
               base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> list[dict]:
    """机器人所在群列表（`im/v1/chats`——需 `im:chat` 类 scope）。

    Returns:
        [{"chat_id": ..., "name": ..., ...}, ...]（最多 page_size 条）
    """
    token = token_manager.get_token()
    status, data = get_json(base_url, _CHATS_PATH,
                            query={"page_size": int(page_size)},
                            timeout=timeout_s, headers=_auth_headers(token),
                            secrets=(token,))
    check_business(data, what="群列表查询", status=status, secrets=(token,))
    items = (data.get("data") or {}).get("items") or []
    return [it for it in items if isinstance(it, dict)]
