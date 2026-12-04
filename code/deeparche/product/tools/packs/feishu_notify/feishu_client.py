"""
飞书客户端（feishu_notify pack 自包含——PLAN-000084 Task 2）。

- `FeishuClient`：app bot 出站门面（token + send 组合——不重复实现）；
- 配置由 `feishu_config.py` 从 `[tools.feishu_notify]` 解析；本模块不读 TOML；
- 取值一律为**环境变量加载语句** `${VAR}` 或明文。

设计纪律：
- **一套 token 逻辑**（`feishu_token.py`）——禁止各工具各自实现；
- 凭证经 `${VAR}` 从环境读（或明文）——**不进日志/返回/提交**；
- 失败 fail-visible（`FeishuError`）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from deeparche.orch.providers import resolve_env_ref as _resolve_env_ref
from feishu_send import (
    list_chats,
    reply_message,
    send_audio,
    send_card,
    send_file,
    send_image,
    send_post,
    send_text,
    update_card,
    upload_file,
    upload_image,
)
from feishu_token import AppCredentials, TokenManager
from feishu_transport import (
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT_S,
    FeishuError,
)

FEISHU_SECTION = "feishu_notify"
#: 默认取值表达式（**环境变量加载语句**——`${VAR}` 从环境读；也可直接写明文）
DEFAULT_APP_ID = "${FEISHU_APP_ID}"
DEFAULT_APP_SECRET = "${FEISHU_APP_SECRET}"

#: `${VAR}` 解析**复用平台单源**（`orch.providers.resolve_env_ref`）——
#: `[收敛 2026-10-14 用户裁定]` 本模块此前自带一份；收敛到 `orch`（**不是 `core`**：
#: 内核只接收**已解析的明确值**）。这里**再导出**，供产品内部（pack 等）从本模块取用，
#: 免得到处找入口。
resolve_env_ref = _resolve_env_ref


def resolve_app_credentials(cfg: dict) -> AppCredentials | None:
    """凭证（`app_id` / `app_secret` 取值——`${VAR}` 读环境变量，或明文）。

    Returns:
        AppCredentials；取不到 → None（调用方给可见引导——不静默）
    """
    app_id = resolve_env_ref(cfg.get("app_id") or DEFAULT_APP_ID)
    app_secret = resolve_env_ref(cfg.get("app_secret") or DEFAULT_APP_SECRET)
    if not app_id or not app_secret:
        return None
    return AppCredentials(app_id=app_id, app_secret=app_secret)


class FeishuClient:
    """飞书 app bot 出站门面（token 缓存 + 发送；pack 自包含）。

    Args:
        credentials: 应用凭证
        base_url: 开放平台基址（测试指向本地 mock）
        timeout_s: 单次请求超时
        refresh_margin_s: token 过期前刷新余量
    """

    def __init__(self, credentials: AppCredentials, *,
                 base_url: str = DEFAULT_BASE_URL,
                 timeout_s: float = DEFAULT_TIMEOUT_S,
                 refresh_margin_s: float = 300.0) -> None:
        self.credentials = credentials
        self.base_url = base_url
        self.timeout_s = float(timeout_s)
        self.tokens = TokenManager(credentials, base_url=base_url,
                                   timeout_s=float(timeout_s),
                                   refresh_margin_s=refresh_margin_s)

    def send_text(self, *, receive_id: str, text: str,
                  receive_id_type: str = "chat_id") -> str:
        """发文本 → message_id。"""
        return send_text(self.tokens, receive_id=receive_id, text=text,
                         receive_id_type=receive_id_type,
                         base_url=self.base_url, timeout_s=self.timeout_s)

    def send_card(self, *, receive_id: str, card: dict,
                  receive_id_type: str = "chat_id") -> str:
        """发交互卡片 → message_id。"""
        return send_card(self.tokens, receive_id=receive_id, card=card,
                         receive_id_type=receive_id_type,
                         base_url=self.base_url, timeout_s=self.timeout_s)

    def send_post(self, *, receive_id: str, post: dict,
                  receive_id_type: str = "chat_id") -> str:
        """发富文本 post → message_id。"""
        return send_post(self.tokens, receive_id=receive_id, post=post,
                         receive_id_type=receive_id_type,
                         base_url=self.base_url, timeout_s=self.timeout_s)

    def send_image(self, *, receive_id: str, image_key: str,
                   receive_id_type: str = "chat_id") -> str:
        """发图片消息 → message_id。"""
        return send_image(self.tokens, receive_id=receive_id,
                          image_key=image_key,
                          receive_id_type=receive_id_type,
                          base_url=self.base_url, timeout_s=self.timeout_s)

    def send_file(self, *, receive_id: str, file_key: str,
                  receive_id_type: str = "chat_id") -> str:
        """发文件消息 → message_id。"""
        return send_file(self.tokens, receive_id=receive_id,
                         file_key=file_key,
                         receive_id_type=receive_id_type,
                         base_url=self.base_url, timeout_s=self.timeout_s)

    def send_audio(self, *, receive_id: str, file_key: str,
                   receive_id_type: str = "chat_id") -> str:
        """发音频消息 → message_id。"""
        return send_audio(self.tokens, receive_id=receive_id,
                          file_key=file_key,
                          receive_id_type=receive_id_type,
                          base_url=self.base_url, timeout_s=self.timeout_s)

    def reply_message(self, *, message_id: str, msg_type: str, content: dict,
                      reply_in_thread: bool = False) -> str:
        """回复消息 → message_id。"""
        return reply_message(
            self.tokens, message_id=message_id, msg_type=msg_type,
            content=content, reply_in_thread=reply_in_thread,
            base_url=self.base_url, timeout_s=self.timeout_s)

    def upload_image(self, *, path: str) -> str:
        """上传图片 → image_key。"""
        return upload_image(self.tokens, path=path, base_url=self.base_url,
                            timeout_s=self.timeout_s)

    def upload_file(self, *, path: str, file_type: str = "stream",
                    file_name: str = "") -> str:
        """上传文件 → file_key。"""
        return upload_file(self.tokens, path=path, file_type=file_type,
                           file_name=file_name, base_url=self.base_url,
                           timeout_s=self.timeout_s)

    def update_card(self, *, message_id: str, card: dict) -> str:
        """更新卡片消息（S6d——改态：已决/失效只读卡）→ message_id。"""
        return update_card(self.tokens, message_id=message_id, card=card,
                           base_url=self.base_url, timeout_s=self.timeout_s)

    def add_reaction(self, *, message_id: str, emoji_type: str) -> str:
        """加表情回复（T33——👀"已收到" / ✅"已完成"）→ reaction_id。"""
        from feishu_send import add_reaction
        return add_reaction(self.tokens, message_id=message_id,
                            emoji_type=emoji_type,
                            base_url=self.base_url,
                            timeout_s=self.timeout_s)

    def delete_reaction(self, *, message_id: str,
                        reaction_id: str) -> None:
        """删除自己的表情回复（T33 换态用）。"""
        from feishu_send import delete_reaction
        return delete_reaction(self.tokens, message_id=message_id,
                               reaction_id=reaction_id,
                               base_url=self.base_url,
                               timeout_s=self.timeout_s)

    def list_chats(self, *, page_size: int = 20) -> list[dict]:
        """机器人所在群列表（确定默认/测试目标用）。"""
        return list_chats(self.tokens, page_size=page_size,
                          base_url=self.base_url, timeout_s=self.timeout_s)

    def close(self) -> None:
        """释放（无长连接——对称性 no-op）。"""
        return None
