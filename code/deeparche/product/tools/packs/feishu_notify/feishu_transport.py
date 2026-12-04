"""
飞书 HTTP 传输层（单源——token/send/未来 channel 共用；批 D2′ 2026-09-22）。

职责：**唯一的 HTTP 与错误归一化入口**（零新依赖——stdlib urllib）：
- `post_json` / `get_json`：JSON 请求 + 状态码/正文回传；
- `FeishuError`：飞书调用失败（业务码/HTTP 状态——**fail-visible**）；
- `scrub_secrets`：兜底脱敏（token/secret 值从任意文本隐去——零泄漏保险）。

零泄漏纪律（本批硬约束）：
- `App Secret` / `tenant_access_token` / webhook **原文**不进日志、不进返回值、
  不进异常消息（`FeishuError` 只带业务码/HTTP 状态/响应片段——片段统一过
  `scrub_secrets`）；
- 请求头里的 Authorization 只在内存中构造，绝不回显。

边界：本模块**不含**任何 token 生命周期（见 `token.py`）与业务语义（见
`feishu_send.py`/`feishu_client.py`）；也不含入站。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://open.feishu.cn"
DEFAULT_TIMEOUT_S = 10.0


class FeishuError(Exception):
    """飞书调用失败（fail-visible——含业务码/HTTP 状态；**不含密钥/token**）。

    Attributes:
        code: 飞书业务码（响应 JSON 的 code；None = 未取到）
        http_status: HTTP 状态码（None = 未发出/网络层失败）
        detail: 细节（响应片段/原因——已脱敏）
    """

    def __init__(self, message: str, *, code: int | None = None,
                 http_status: int | None = None, detail: str = "") -> None:
        self.code = code
        self.http_status = http_status
        self.detail = detail
        text = message if not detail else f"{message}（{detail}）"
        super().__init__(text)


def scrub_secrets(text: str, *secrets: str) -> str:
    """兜底脱敏：把 token/secret 值从任意文本中隐去（异常/响应片段保险）。"""
    out = text or ""
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[已隐去]")
    return out


def _request(method: str, url: str, *, body: bytes | None,
             headers: dict, timeout: float,
             secrets: tuple[str, ...]) -> tuple[int, str]:
    """发一次请求（网络层异常 → FeishuError；正文原样回传）。"""
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        biz_code: int | None = None
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            # HTTP 错误体通常也带业务码（真实端点验收发现：如 230013
            # "Bot has NO availability to this user"）——提取以便诊断
            import json as _json
            parsed = _json.loads(detail)
            if isinstance(parsed, dict) and isinstance(parsed.get("code"), int):
                biz_code = int(parsed["code"])
        except Exception:
            detail = detail or ""
        raise FeishuError(
            f"HTTP {exc.code}", code=biz_code, http_status=int(exc.code),
            detail=scrub_secrets(detail, *secrets)) from exc
    except urllib.error.URLError as exc:
        raise FeishuError(
            "网络失败", detail=scrub_secrets(str(exc.reason), *secrets)) from exc
    except TimeoutError as exc:
        raise FeishuError(f"请求超时（{timeout:g}s）") from exc
    except OSError as exc:
        raise FeishuError(
            "网络错误", detail=scrub_secrets(str(exc), *secrets)) from exc


def _json_request(method: str, base_url: str, path: str, payload: dict, *,
                  query: dict | None = None,
                  timeout: float = DEFAULT_TIMEOUT_S,
                  headers: dict | None = None,
                  secrets: tuple[str, ...] = ()) -> tuple[int, dict]:
    """JSON 请求骨架（POST/PATCH 共用——单一实现）。"""
    from urllib.parse import urlencode
    url = base_url.rstrip("/") + path
    if query:
        url = f"{url}?{urlencode(query)}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    hdrs.update(headers or {})
    status, text = _request(method, url, body=body, headers=hdrs,
                            timeout=timeout, secrets=secrets)
    try:
        data = json.loads(text or "{}")
    except Exception as exc:
        raise FeishuError(
            "响应非 JSON", http_status=status,
            detail=scrub_secrets(text[:300], *secrets)) from exc
    if not isinstance(data, dict):
        raise FeishuError("响应结构异常", http_status=status,
                          detail=scrub_secrets(text[:300], *secrets))
    return status, data


def post_json(base_url: str, path: str, payload: dict, *,
              query: dict | None = None,
              timeout: float = DEFAULT_TIMEOUT_S,
              headers: dict | None = None,
              secrets: tuple[str, ...] = ()) -> tuple[int, dict]:
    """POST JSON → (状态码, 响应 dict)（query 拼接——如 receive_id_type）。

    Raises:
        FeishuError: 网络层失败 / 响应非 JSON
    """
    return _json_request("POST", base_url, path, payload, query=query,
                         timeout=timeout, headers=headers, secrets=secrets)


def post_multipart(base_url: str, path: str, *,
                   fields: dict[str, str],
                   files: list[tuple[str, str, bytes, str]],
                   timeout: float = DEFAULT_TIMEOUT_S,
                   headers: dict | None = None,
                   secrets: tuple[str, ...] = ()) -> tuple[int, dict]:
    """POST multipart/form-data（图片/文件上传——单一实现）。

    Args:
        fields: 普通表单字段
        files: [(field_name, filename, bytes, content_type), ...]
    """
    import uuid

    boundary = f"----DeepArcheFeishu{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            (f"--{boundary}\r\n"
             f"Content-Disposition: form-data; name=\"{key}\"\r\n\r\n"
             f"{value}\r\n").encode("utf-8"))
    for field, filename, data, content_type in files:
        safe_name = str(filename or "upload.bin").replace('"', "_")
        chunks.append(
            (f"--{boundary}\r\n"
             f"Content-Disposition: form-data; name=\"{field}\"; "
             f"filename=\"{safe_name}\"\r\n"
             f"Content-Type: {content_type or 'application/octet-stream'}\r\n"
             f"\r\n").encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    req_headers = dict(headers or {})
    req_headers["Content-Type"] = (
        f"multipart/form-data; boundary={boundary}")
    url = base_url.rstrip("/") + path
    status, text = _request("POST", url, body=body, headers=req_headers,
                            timeout=timeout, secrets=secrets)
    try:
        data = json.loads(text or "{}")
    except Exception as exc:
        raise FeishuError(
            "上传响应非 JSON", http_status=status,
            detail=scrub_secrets(text[:300], *secrets)) from exc
    if not isinstance(data, dict):
        raise FeishuError("上传响应结构异常", http_status=status,
                          detail=scrub_secrets(text[:300], *secrets))
    return status, data


def patch_json(base_url: str, path: str, payload: dict, *,
               timeout: float = DEFAULT_TIMEOUT_S,
               headers: dict | None = None,
               secrets: tuple[str, ...] = ()) -> tuple[int, dict]:
    """PATCH JSON → (状态码, 响应 dict)（S6d——卡片改态用；与 POST 同形）。

    Raises:
        FeishuError: 网络层失败 / 响应非 JSON
    """
    return _json_request("PATCH", base_url, path, payload,
                         timeout=timeout, headers=headers, secrets=secrets)


def delete_json(base_url: str, path: str, payload: dict, *,
               timeout: float = DEFAULT_TIMEOUT_S,
               headers: dict | None = None,
               secrets: tuple[str, ...] = ()) -> tuple[int, dict]:
    """DELETE JSON → (状态码, 响应 dict)（S6d——卡片改态用；与 POST 同形）。

    Raises:
        FeishuError: 网络层失败 / 响应非 JSON
    """
    return _json_request("DELETE", base_url, path, payload,
                         timeout=timeout, headers=headers, secrets=secrets)


def get_json(base_url: str, path: str, *, query: dict | None = None,
             timeout: float = DEFAULT_TIMEOUT_S,
             headers: dict | None = None,
             secrets: tuple[str, ...] = ()) -> tuple[int, dict]:
    """GET JSON → (状态码, 响应 dict)（query 拼接——值做 URL 编码）。"""
    from urllib.parse import urlencode
    url = base_url.rstrip("/") + path
    if query:
        url = f"{url}?{urlencode(query)}"
    status, text = _request("GET", url, body=None, headers=dict(headers or {}),
                            timeout=timeout, secrets=secrets)
    try:
        data = json.loads(text or "{}")
    except Exception as exc:
        raise FeishuError(
            "响应非 JSON", http_status=status,
            detail=scrub_secrets(text[:300], *secrets)) from exc
    if not isinstance(data, dict):
        raise FeishuError("响应结构异常", http_status=status,
                          detail=scrub_secrets(text[:300], *secrets))
    return status, data


def check_business(data: dict, *, what: str, status: int | None = None,
                   secrets: tuple[str, ...] = ()) -> dict:
    """业务码判定：code==0 → data；否则 FeishuError（含 code/msg——已脱敏）。

    飞书 API 约定：`{"code": 0, "msg": "success", "data": {...}}`。
    """
    code = data.get("code")
    if code == 0:
        return data
    msg = str(data.get("msg") or data.get("message") or "")
    raise FeishuError(
        f"{what}失败 code={code}", code=(code if isinstance(code, int) else None),
        http_status=status, detail=scrub_secrets(msg[:300], *secrets))
