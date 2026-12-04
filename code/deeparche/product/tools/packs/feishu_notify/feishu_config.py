"""feishu_notify pack 配置解析（唯一配置源：`[tools.feishu_notify]`）。

纪律：
- 只读 `tools_config["feishu_notify"]`（scoped 视图）；
- 不读顶层 `[feishu]` / `[feishu_notify]`；
- secret 只保存在 cfg dict，不写日志/异常/返回；
- 类型错误 fail-visible；
- 默认值单源 `defaults.toml`。
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from feishu_transport import FeishuError

MODES = ("app", "webhook", "auto")


def load_defaults(pack_dir: Path) -> dict[str, Any]:
    with open(pack_dir / "defaults.toml", "rb") as f:
        data = tomllib.load(f)
    if not isinstance(data, dict):
        raise FeishuError("feishu_notify: defaults.toml 解析异常")
    return data


def _as_pos_number(value: Any, key: str, *, integer: bool = False
                   ) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FeishuError(f"[tools.feishu_notify].{key} 必须是正数")
    if integer and not isinstance(value, int):
        raise FeishuError(f"[tools.feishu_notify].{key} 必须是正整数")
    if value <= 0:
        raise FeishuError(f"[tools.feishu_notify].{key} 必须 > 0")
    return int(value) if integer else float(value)


def load_pack_config(tools_config: dict | None, pack_dir: Path) -> dict[str, Any]:
    """默认值 + `[tools.feishu_notify]` 覆盖；返回可直接使用的 cfg。"""
    cfg = dict(load_defaults(pack_dir))
    raw_root = tools_config if isinstance(tools_config, dict) else {}
    user = raw_root.get("feishu_notify")
    if user is None:
        user = {}
    if not isinstance(user, dict):
        raise FeishuError("[tools.feishu_notify] 必须是配置节")
    cfg.update({k: v for k, v in user.items() if v is not None})

    mode = str(cfg.get("mode") or "app").strip().lower()
    if mode not in MODES:
        raise FeishuError(
            f"[tools.feishu_notify].mode 非法——可用 {'/'.join(MODES)}；"
            f"实际 {mode!r}")
    cfg["mode"] = mode
    cfg["timeout_s"] = _as_pos_number(cfg.get("timeout_s"), "timeout_s")
    cfg["max_chars"] = _as_pos_number(
        cfg.get("max_chars"), "max_chars", integer=True)
    # 平台上限：files ≤30MB；images ≤10MB；opus/video 走 files 接口 ≤30MB。
    # 配置只能更严格，超平台上限直接报错，不 clamp。
    _media_caps = (
        ("max_file_bytes", 30 * 1024 * 1024),
        ("max_image_bytes", 10 * 1024 * 1024),
        ("max_opus_bytes", 30 * 1024 * 1024),
        ("max_video_bytes", 30 * 1024 * 1024),
    )
    for key, cap in _media_caps:
        value = _as_pos_number(cfg.get(key), key, integer=True)
        if value > cap:
            raise FeishuError(
                f"[tools.feishu_notify].{key} 超过平台上限 {cap} bytes"
                f"（实际 {value}）；配置只能更严格")
        cfg[key] = value
    cfg.pop("max_media_bytes", None)    # 旧键不再解析/保留
    for key in ("app_id", "app_secret", "base_url", "default_target",
                "default_title", "card_template", "webhook",
                "webhook_secret"):
        value = cfg.get(key)
        if value is None:
            cfg[key] = ""
        elif not isinstance(value, str):
            raise FeishuError(
                f"[tools.feishu_notify].{key} 必须是字符串")
        else:
            cfg[key] = value
    if not isinstance(cfg.get("base_url"), str) or not cfg["base_url"].strip():
        cfg["base_url"] = "https://open.feishu.cn"
    if not isinstance(cfg.get("default_title"), str):
        cfg["default_title"] = "DeepArche 通知"
    if not isinstance(cfg.get("card_template"), str) or not cfg["card_template"]:
        cfg["card_template"] = "blue"
    targets = cfg.get("targets")
    if targets is not None and not isinstance(targets, dict):
        raise FeishuError("[tools.feishu_notify.targets] 必须是配置表")
    cfg["targets"] = dict(targets or {})
    return cfg
