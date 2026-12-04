"""飞书通知工具自持配对（PLAN-000084 Task 3）。

边界：
- 只做 target 获取：短 WS 收 `im.message.receive_v1` → 校验 `pair <code>`；
- 不写输入队列、不建会话/运行时、不注册渠道、不常驻；
- 成功后写**同一配置来源层**的 `.env` + `deeparche.toml`；
- 不创建 tool-private target overlay / 第二配置源；
- 配对码只在本地显示，不写日志/异常/飞书消息；
- env ID / App Secret 不写日志/异常/返回正文。
"""

from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from feishu_client import resolve_app_credentials
from feishu_pairing_ws import (
    Frame,
    MiniWS,
    ack_frame,
    decode_frame,
    fetch_ws_endpoint,
    ping_frame,
    service_id_of,
)
from feishu_targets import Target, parse_targets
from feishu_transport import FeishuError, scrub_secrets

PAIR_EVENT_TYPE = "im.message.receive_v1"
PAIR_TTL_S = 300.0
PAIR_MAX_ATTEMPTS = 5
_RESERVED = {"status", "cancel", "help", "list", "discover", "test"}
_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
_MENTION_RE = re.compile(r"<at[^>]*>.*?</at>", re.IGNORECASE)
PAIR_LOCK_CORRUPT_GRACE_S = 60.0


def _process_alive(pid: int) -> bool:
    """跨平台 PID 存活探测（Windows：ctypes 进程句柄；POSIX：kill 0）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if handle:
            kernel32.CloseHandle(handle)
            return True
        # 5 = ERROR_ACCESS_DENIED：进程存在但权限不足（保守视为存活）
        return ctypes.get_last_error() == 5
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class PairingError(Exception):
    """配对失败/配置错误（可展示；不含 secret/配对码）。"""


class PairingNeedsConfirm(PairingError):
    """目标已存在——调用方必须显式确认后 replace=True 重新开始。"""

    def __init__(self, target: Target) -> None:
        self.target = target
        super().__init__(
            f"target {target.name!r} 已存在（kind={target.kind}, "
            f"label={target.label}, id={target.masked_id()}）")


@dataclass(frozen=True)
class PairingEvent:
    event_type: str
    open_id: str
    chat_id: str
    text: str
    sender_type: str
    message_id: str = ""


def validate_name(name: str) -> str:
    """target 名：小写 ASCII 字母/数字/连字符，1–32，不能首尾连字符。"""
    text = str(name or "").strip()
    if not text or len(text) > 32 or not _NAME_RE.match(text):
        raise PairingError(
            "target 名必须是小写 ASCII 字母/数字/连字符，1–32 字符，"
            "且不能以连字符开头/结尾")
    if text in _RESERVED:
        raise PairingError(f"target 名 {text!r} 是保留字")
    return text


def env_key(name: str, kind: str) -> str:
    """`FEISHU_<NAME_UPPER>_<KIND_UPPER>_ID`（连字符 → 下划线）。"""
    return f"FEISHU_{name.upper().replace('-', '_')}_{kind.upper()}_ID"


def parse_pairing_payload(payload: bytes | str | dict | None) -> PairingEvent | None:
    """解析配对事件（只收 `im.message.receive_v1` text 且非机器人）。"""
    if isinstance(payload, (bytes, bytearray)):
        try:
            data = json.loads(bytes(payload).decode("utf-8"))
        except Exception:
            return None
    elif isinstance(payload, str):
        try:
            data = json.loads(payload)
        except Exception:
            return None
    else:
        data = payload
    if not isinstance(data, dict):
        return None
    header = data.get("header") or {}
    event = data.get("event") or {}
    if not isinstance(header, dict) or not isinstance(event, dict):
        return None
    event_type = str(header.get("event_type") or "")
    if event_type != PAIR_EVENT_TYPE:
        return None
    sender = event.get("sender") or {}
    sender_type = str((sender if isinstance(sender, dict) else {}).get(
        "sender_type") or "")
    if sender_type.lower() in ("app", "bot"):
        return None                     # 自环防护
    message = event.get("message") or {}
    if not isinstance(message, dict):
        return None
    if str(message.get("message_type") or "").lower() != "text":
        return None
    content_raw = message.get("content") or "{}"
    try:
        content = json.loads(content_raw) if isinstance(content_raw, str) \
            else (content_raw if isinstance(content_raw, dict) else {})
    except Exception:
        content = {}
    text = _MENTION_RE.sub("", str((content or {}).get("text") or ""))
    mentions = message.get("mentions") or []
    if isinstance(mentions, list):
        for item in mentions:
            key = str((item if isinstance(item, dict) else {}).get(
                "key") or "").strip()
            if key:
                text = text.replace(key, "")
    text = text.strip()
    sender_id = (sender if isinstance(sender, dict) else {}).get("sender_id") or {}
    return PairingEvent(
        event_type=event_type,
        open_id=str((sender_id if isinstance(sender_id, dict) else {}).get(
            "open_id") or "").strip(),
        chat_id=str(message.get("chat_id") or "").strip(),
        text=text,
        sender_type=sender_type,
        message_id=str(message.get("message_id") or "").strip(),
    )


def _atomic_env_set(path: Path, key: str, value: str) -> None:
    from deeparche.product.orch.env import write_env_text
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
    replaced = False
    for i, line in enumerate(lines):
        if pat.match(line):
            lines[i] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{key}={value}")
    write_env_text(path, "\n".join(lines) + "\n", newline=nl)


def _atomic_env_remove(path: Path, key: str) -> None:
    from deeparche.product.orch.env import write_env_text
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = [line for line in text.replace("\r\n", "\n").split("\n")
             if not re.match(rf"^\s*{re.escape(key)}\s*=", line)]
    if lines and lines[-1] == "":
        lines.pop()
    write_env_text(path, "\n".join(lines) + ("\n" if lines else ""),
                   newline=nl)


class FeishuPairingManager:
    """单实例配对状态机（短 WS；start_ws=False 供测试/维护）。"""

    def __init__(self, pack_cfg: dict, work_dir: str | Path, *,
                 on_written: Callable[..., None] | None = None,
                 ttl_s: float = PAIR_TTL_S,
                 max_attempts: int = PAIR_MAX_ATTEMPTS,
                 start_ws: bool = True) -> None:
        self._cfg = pack_cfg
        self._work_dir = Path(work_dir)
        self._on_written = on_written
        self._ttl_s = max(1.0, float(ttl_s))
        self._max_attempts = max(1, int(max_attempts))
        self._start_ws = start_ws
        self._lock = threading.RLock()
        self._state: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._ws: MiniWS | None = None
        from deeparche.product.orch.config import config_write_target
        self._lock_path = (
            Path(config_write_target(str(self._work_dir))).parent
            / ".feishu_pairing.lock")
        self._lock_owned = False
        self._atexit_registered = False

    # -- 目标查询 --------------------------------------------------
    def existing_target(self, name: str) -> Target | None:
        return parse_targets(self._cfg).get(str(name or "").strip())

    # -- 锁 --------------------------------------------------------
    def _lock_is_stale(self) -> bool:
        """锁存在但属 stale（死 pid / started 过期 / 损坏且 mtime 超 grace）。"""
        try:
            st = self._lock_path.stat()
        except FileNotFoundError:
            return False
        except OSError:
            return False
        try:
            data = json.loads(self._lock_path.read_text(encoding="utf-8"))
        except Exception:
            return time.time() - st.st_mtime > PAIR_LOCK_CORRUPT_GRACE_S
        if not isinstance(data, dict):
            return time.time() - st.st_mtime > PAIR_LOCK_CORRUPT_GRACE_S
        try:
            started = float(data.get("started") or 0)
        except (TypeError, ValueError):
            started = 0.0
        pid = data.get("pid")
        if started and time.time() - started > PAIR_TTL_S + 60.0:
            return True
        if isinstance(pid, int) and pid > 0:
            if not _process_alive(pid):
                return True
        elif not started:
            return time.time() - st.st_mtime > PAIR_LOCK_CORRUPT_GRACE_S
        return False

    def _acquire_lock(self) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in (1, 2):
            try:
                fd = os.open(str(self._lock_path),
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError as exc:
                if self._lock_is_stale():
                    try:
                        self._lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                raise PairingError(
                    f"已有配对或常驻监听持有单实例锁：{self._lock_path}"
                    "（可 /feishu pair cancel 清理 stale lock）") from exc
            try:
                os.write(fd, json.dumps({
                    "app_id": str(self._cfg.get("app_id") or ""),
                    "pid": os.getpid(),
                    "started": time.time(),
                }, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            self._lock_owned = True
            return
        raise PairingError(f"无法获取配对锁：{self._lock_path}")

    def _release_lock(self) -> None:
        if not self._lock_owned:
            return
        try:
            self._lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._lock_owned = False

    # -- 状态 ------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._state is None:
                return {"status": "idle"}
            if (self._state.get("status") == "pending"
                    and time.time() >= float(self._state["expires_at"])):
                self._finish_locked("timeout", "配对超时（5 分钟）")
            out = {k: v for k, v in self._state.items()
                   if k not in ("code", "old_key", "old_kind")}
            if out.get("status") == "pending":
                out["remaining_s"] = max(
                    0, int(float(self._state["expires_at"]) - time.time()))
            return out

    # -- 启动 / 取消 ----------------------------------------------
    def start(self, name: str, kind: str, label: str = "", *,
              replace: bool = False, auto_default: bool = True) -> dict[str, Any]:
        clean = validate_name(name)
        kind = str(kind or "").strip().lower()
        if kind not in ("chat", "user"):
            raise PairingError("kind 必须是 chat 或 user")
        existing = self.existing_target(clean)
        if existing is not None and not replace:
            raise PairingNeedsConfirm(existing)
        with self._lock:
            if self._state and self._state.get("status") == "pending":
                raise PairingError("已有 pending 配对——先 /feishu pair status/cancel")
            self._acquire_lock()
            if not self._atexit_registered:
                atexit.register(self.close)
                self._atexit_registered = True
        old_kind = existing.kind if existing is not None else ""
        label_final = str(label or "").strip() or (
            existing.label if existing is not None else clean)
        code = f"{secrets.randbelow(1_000_000):06d}"
        env_key_name = env_key(clean, kind)
        state = {
            "status": "pending",
            "name": clean,
            "kind": kind,
            "label": label_final,
            "code": code,
            "expires_at": time.time() + self._ttl_s,
            "attempts": 0,
            "max_attempts": self._max_attempts,
            "old_kind": old_kind,
            "old_key": env_key(clean, old_kind) if old_kind else "",
            "env_key": env_key_name,
            "auto_default": bool(auto_default),
            "started_at": time.time(),
            "reason": "",
        }
        with self._lock:
            self._state = state
            self._stop.clear()
        if self._start_ws:
            threading.Thread(target=self._run_ws, daemon=True,
                             name="feishu-pairing-ws").start()
        return dict(state)

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._state and self._state.get("status") == "pending":
                self._finish_locked("cancelled", "用户取消")
                return self.status()
            if self._lock_path.exists():
                if self._lock_is_stale():
                    try:
                        self._lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return {"status": "idle", "reason": "已清理 stale lock"}
                raise PairingError(
                    f"配对锁被活跃进程持有：{self._lock_path}")
            return {"status": "idle"}

    def close(self) -> None:
        """进程退出收尾（幂等）：pending 取消并释放锁。"""
        with self._lock:
            if self._state and self._state.get("status") == "pending":
                self._finish_locked("cancelled", "进程退出")
            else:
                self._release_lock()

    # -- 事件处理 --------------------------------------------------
    def handle_event(self, event: PairingEvent | None) -> None:
        if event is None:
            return
        with self._lock:
            if not self._state or self._state.get("status") != "pending":
                return
            if time.time() >= float(self._state["expires_at"]):
                self._finish_locked("timeout", "配对超时（5 分钟）")
                return
            expected = f"pair {self._state['code']}"
            text = str(event.text or "").strip()
            if text != expected:
                if text.startswith("pair "):
                    self._state["attempts"] = int(
                        self._state.get("attempts") or 0) + 1
                    if self._state["attempts"] >= self._max_attempts:
                        self._finish_locked("timeout", "配对码错误次数用尽")
                return
            target_id = (event.chat_id if self._state["kind"] == "chat"
                         else event.open_id)
            if not target_id:
                self._finish_locked("cancelled", "配对事件缺少目标 ID")
                return
            try:
                self._persist_target(str(target_id))
            except (PairingError, FeishuError, OSError, ValueError) as exc:
                self._finish_locked("cancelled", f"写入 target 失败: {exc}")
                return
            self._finish_locked("success", "")

    # -- 写入 ------------------------------------------------------
    def _persist_target(self, target_id: str) -> None:
        from deeparche.product.orch.config import (
            config_write_target,
            env_write_target,
        )
        from deeparche.product.orch.config_manager import ConfigManager
        from deeparche.product.orch.env import write_env_text
        name = str(self._state["name"])
        kind = str(self._state["kind"])
        label = str(self._state["label"])
        new_key = str(self._state["env_key"])
        old_key = str(self._state.get("old_key") or "")
        env_path = Path(env_write_target(str(self._work_dir)))
        toml_path = Path(config_write_target(str(self._work_dir)))
        old_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else None
        old_env_value = os.environ.get(new_key)
        existing = parse_targets(self._cfg)
        set_default = (
            bool(self._state.get("auto_default", True))
            and len(existing) == 0
            and not str(self._cfg.get("default_target") or "").strip()
        )
        sections = {
            f"tools.feishu_notify.targets.{name}": {
                "kind": kind,
                "id": "${" + new_key + "}",
                "label": label,
                "enabled": True,
            },
        }
        if set_default:
            sections["tools.feishu_notify"] = {"default_target": name}
        try:
            _atomic_env_set(env_path, new_key, target_id)
            os.environ[new_key] = target_id
            result = ConfigManager(
                toml_path, kind="deeparche",
                new_mode=0o600).write_sections(sections)
            if not result.get("verified", False):
                raise PairingError(
                    "TOML 回读校验失败（target/default 未全部落盘）")
        except Exception as exc:
            try:
                if old_text is None:
                    env_path.unlink(missing_ok=True)
                else:
                    write_env_text(env_path, old_text)
            except OSError:
                pass
            if old_env_value is None:
                os.environ.pop(new_key, None)
            else:
                os.environ[new_key] = old_env_value
            raise PairingError(f"写入 target 失败（已回滚 env）: {exc}") from exc
        if set_default:
            self._cfg["default_target"] = name
        if old_key and old_key != new_key:
            try:
                _atomic_env_remove(env_path, old_key)
                os.environ.pop(old_key, None)
            except OSError:
                pass
        if self._on_written is not None:
            self._on_written(name, kind, new_key, label, target_id,
                             str(env_path), str(toml_path))
        with self._lock:
            if self._state is not None:
                written = {
                    "env": str(env_path),
                    "toml": str(toml_path),
                    "id_masked": (target_id[:3] + "…" + target_id[-3:]
                                  if len(target_id) > 6 else target_id),
                }
                if set_default:
                    written["default_target"] = name
                self._state["written"] = written

    # -- WS --------------------------------------------------------
    def _run_ws(self) -> None:
        creds = None
        try:
            creds = resolve_app_credentials(self._cfg)
        except Exception as exc:  # noqa: BLE001
            self._finish("cancelled", f"读取 app 凭证失败: {exc}")
            return
        if creds is None:
            self._finish("cancelled", "缺少 app_id/app_secret（${ENV} 未解析）")
            return
        ws: MiniWS | None = None
        try:
            base_url = str(self._cfg.get("base_url") or "")
            timeout_s = float(self._cfg.get("timeout_s") or 10.0)
            url = fetch_ws_endpoint(creds.app_id, creds.app_secret,
                                    base_url or "https://open.feishu.cn",
                                    timeout_s=timeout_s)
            ws = MiniWS(url, timeout_s=timeout_s)
            ws.connect()
            with self._lock:
                self._ws = ws
            service = service_id_of(url)
            last_ping = time.time()
            while not self._stop.is_set():
                with self._lock:
                    if not self._state or self._state.get("status") != "pending":
                        return
                    if time.time() >= float(self._state["expires_at"]):
                        self._finish_locked("timeout", "配对超时（5 分钟）")
                        return
                now = time.time()
                if now - last_ping >= 60.0:
                    ws.send_binary(ping_frame(service))
                    last_ping = now
                try:
                    raw = ws.recv_binary(timeout_s=1.0)
                except (socket.timeout, TimeoutError):
                    continue
                frame: Frame = decode_frame(raw)
                if frame.is_data:
                    ws.send_binary(ack_frame(frame))
                    event = parse_pairing_payload(frame.json_payload())
                    if event is not None:
                        self.handle_event(event)
        except Exception as exc:  # noqa: BLE001
            secret = creds.app_secret if creds else ""
            self._finish("cancelled",
                         scrub_secrets(f"配对 WS 失败: {exc}", secret))
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            with self._lock:
                if self._state and self._state.get("status") == "pending":
                    self._finish_locked("cancelled", "配对连接已关闭")

    # -- 收尾 ------------------------------------------------------
    def _finish(self, status: str, reason: str = "") -> None:
        with self._lock:
            self._finish_locked(status, reason)

    def _finish_locked(self, status: str, reason: str = "") -> None:
        if not self._state:
            return
        if self._state.get("status") != "pending":
            return
        self._state["status"] = status
        self._state["reason"] = reason
        self._state["finished_at"] = time.time()
        self._stop.set()
        self._release_lock()
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
