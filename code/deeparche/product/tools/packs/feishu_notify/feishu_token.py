"""
tenant_access_token 管理（飞书 App Bot——**单源**；批 D2′ 2026-09-22）。

飞书应用身份（与生态一致）：
    FEISHU_APP_ID + FEISHU_APP_SECRET（默认环境变量名）
      → POST /open-apis/auth/v3/tenant_access_token/internal
      → tenant_access_token（有效期约 2h——响应 expire 秒）

语义：
- **获取/缓存/过期前刷新**：缓存命中直接复用；剩余寿命 < `refresh_margin_s`
  时刷新（默认提前 300s——避免边界抖动）；
- 线程安全（锁内只读写缓存字段；网络请求在锁外——不阻塞并发读）；
- **token/secret 零泄漏**：只以请求体/头参与 HTTP，不进异常消息、不进日志、
  不进返回值（观测只计数）；
- 失败 fail-visible：`FeishuError`（业务码/HTTP 状态——已脱敏）。

供 **feishu_notify 工具包**使用——禁止第二套 token 逻辑。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from feishu_transport import (
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT_S,
    FeishuError,
    check_business,
    post_json,
)

_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
_REFRESH_MARGIN_S = 300.0      # 过期前刷新余量（秒）


@dataclass(frozen=True)
class AppCredentials:
    """飞书应用凭证（app_id 可展示；**app_secret 永不出现在 repr/日志**）。"""

    app_id: str
    app_secret: str

    def __repr__(self) -> str:  # 防泄漏（secret 打码——覆盖默认 dataclass repr）
        return f"AppCredentials(app_id={self.app_id!r}, app_secret='***')"

    __str__ = __repr__


class TokenManager:
    """tenant_access_token 获取/缓存/过期前刷新（线程安全）。

    Args:
        credentials: 应用凭证（app_id/app_secret）
        base_url: 飞书开放平台基址（测试可指向本地 mock）
        timeout_s: 单次请求超时
        refresh_margin_s: 过期前刷新余量（秒）
    """

    def __init__(self, credentials: AppCredentials, *,
                 base_url: str = DEFAULT_BASE_URL,
                 timeout_s: float = DEFAULT_TIMEOUT_S,
                 refresh_margin_s: float = _REFRESH_MARGIN_S) -> None:
        self._creds = credentials
        self._base_url = base_url
        self._timeout = float(timeout_s)
        self._margin = float(refresh_margin_s)
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at = 0.0
        self._fetches = 0

    @property
    def fetches(self) -> int:
        """已发起的 token 请求次数（观测——不含 token 值）。"""
        with self._lock:
            return self._fetches

    def get_token(self) -> str:
        """取有效 token（缓存命中直接返回；否则获取/刷新）。"""
        with self._lock:
            if self._token and time.time() < self._expires_at - self._margin:
                return self._token
        token, expire_s = self._fetch()
        with self._lock:
            self._token = token
            self._expires_at = time.time() + expire_s
            self._fetches += 1
            return self._token

    def invalidate(self) -> None:
        """作废缓存（收到"token 失效"业务码时调用——下一次 get 重新获取）。"""
        with self._lock:
            self._token = ""
            self._expires_at = 0.0

    def _fetch(self) -> tuple[str, float]:
        """请求新 token（网络在锁外——不阻塞并发读）。"""
        status, data = post_json(
            self._base_url, _TOKEN_PATH,
            {"app_id": self._creds.app_id,
             "app_secret": self._creds.app_secret},
            timeout=self._timeout,
            secrets=(self._creds.app_secret,))
        check_business(data, what="tenant_access_token 获取", status=status,
                       secrets=(self._creds.app_secret,))
        token = str(data.get("tenant_access_token") or "")
        if not token:
            raise FeishuError("tenant_access_token 响应缺 token 字段",
                              http_status=status)
        try:
            expire_s = float(data.get("expire") or 0)
        except (TypeError, ValueError):
            expire_s = 0.0
        if expire_s <= 0:
            # 缺 expire → 保守缓存：TTL = max(60, 余量+60)——既避免用过期
            # token 反复失败，又不会因 TTL ≤ 余量导致每次调用都重取
            expire_s = max(60.0, self._margin + 60.0)
        return token, expire_s
