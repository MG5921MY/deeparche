"""process auth 管理面（DEC-000126 D1：bootstrap/config_admin/auth）。

职责：`deeparche config auth` 的**非交互部分**——provider 状态识别、凭证/
TOML 写入事务、失败回滚与审计。CLI（`product.cli.auth`）只负责交互、输入、
提示与确认；本模块不进入 `product.harness`（任何渠道都不得经公共面写凭据）。

全部复用既有单源，不新增配置源：

- `orch.config`：配置层目录/文件名；
- `orch.config_manager`：TOML 读取、备份、行级更新与回读；
- `orch.config_write`：原子写（保留 mode）；
- `orch.env`：`.env` 原子写；
- `orch.approval.log_auth`：auth 审计（与审批审计同一写者）。

安全语义不变：密钥零回显；TOML 只存 `${VAR}` 变量名；预检失败不碰
`.env`/审计；写入失败按快照回滚（失败逐项可见）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from deeparche.product.config_path import user_config_dir
from deeparche.product.orch.config import (
    config_filename,
    local_config_dir_name,
)
from deeparche.product.orch.config_manager import ConfigManager
from deeparche.product.orch.config_write import atomic_write_text

__all__ = [
    "AuthTargetPaths",
    "ProviderStatus",
    "audit_auth",
    "commit_new_provider",
    "commit_reauth",
    "commit_reconfigure",
    "key_env",
    "mask_api_key",
    "provider_status",
    "redact_text",
    "resolve_auth_paths",
    "validate_provider_id",
    "write_env",
    "write_toml",
]

Emit = Callable[[str, str], None]

_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_PROVIDER_STATE_ABSENT = "absent"
_PROVIDER_STATE_UNCONFIGURED = "unconfigured"
_PROVIDER_STATE_CONFIGURED = "configured"
_PROVIDER_STATE_PLAINTEXT = "plaintext"
_PROVIDER_STATE_MISSING_KEY = "missing_key"
_PLAINTEXT_TEXT = "<plaintext:redacted>"
_SECRET_TEXT = _PLAINTEXT_TEXT


def _emit(emit: Emit | None, text: str, level: str = "info") -> None:
    if emit is None:
        print(text)
    else:
        emit(text, level)


def mask_api_key(value: object) -> str:
    """api_key 展示的唯一脱敏器（绝不返回明文 secret）。"""
    text = str(value or "").strip()
    if not text:
        return "<missing>"
    if _ENV_REF_RE.fullmatch(text):
        return text
    return _PLAINTEXT_TEXT


def redact_text(text: object, *secrets: object) -> str:
    """错误/诊断文本脱敏：已知 secret 原值不进入 stdout/audit。"""
    out = str(text)
    for secret in secrets:
        value = str(secret or "")
        if value:
            out = out.replace(value, _SECRET_TEXT)
    return out


@dataclass(frozen=True)
class ProviderStatus:
    provider_id: str
    section: dict
    key_env: str
    state: str
    configured: bool

    @property
    def exists(self) -> bool:
        return self.state != _PROVIDER_STATE_ABSENT

    @property
    def plaintext(self) -> bool:
        """TOML 直接存明文 key（不能经 `.env` 静默替换）。"""
        return self.state == _PROVIDER_STATE_PLAINTEXT

    @property
    def missing_key(self) -> bool:
        """provider 节缺 `api_key`（仅写 `.env` 不足以修复定义）。"""
        return self.state == _PROVIDER_STATE_MISSING_KEY


@dataclass(frozen=True)
class AuthTargetPaths:
    """auth 目标层路径（local/user）；层选择与路径解析单源。"""

    cfg_dir: Path
    env_path: Path
    toml_path: Path
    note: str


def resolve_auth_paths(target: str, *,
                       work_dir: str | Path | None = None
                       ) -> AuthTargetPaths | None:
    """解析 auth 目标层路径；未知 target 返回 None（CLI 可见提示）。"""
    work = Path(work_dir) if work_dir is not None else Path.cwd()
    if target == "user":
        cfg_dir = user_config_dir()
        note = "全局生效（~/.deeparche/——本机所有项目通用）"
    elif target == "local":
        cfg_dir = work / local_config_dir_name()
        note = "本地开发（.deeparche/ 不入库——安全默认）"
    else:
        return None
    return AuthTargetPaths(
        cfg_dir=cfg_dir,
        env_path=cfg_dir / ".env",
        toml_path=cfg_dir / config_filename(),
        note=note,
    )


def key_env(provider_id: str) -> str:
    return f"{provider_id.upper().replace('-', '_').replace('.', '_')}_API_KEY"


def _env_value(env_path: Path, key: str) -> str:
    """读取目标层 .env 的值（不加载/不污染进程环境）；系统 env 兜底。"""
    from deeparche.product.orch.env import read_env_file
    value = read_env_file(env_path).get(key)
    if value is not None:
        return value
    return os.environ.get(key, "")


def _providers_table(data: dict, path: Path) -> dict:
    """`[providers]` 必须是表；非表/非法节形状 fail-visible（M2/B10）。"""
    raw = data.get("providers")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"[providers] 必须是表（[providers.<id>]）: {path}")
    return raw


def provider_status(toml_path: Path, provider_id: str,
                    env_path: Path) -> ProviderStatus:
    """只读识别 provider 定义/凭证状态；非法 TOML 抛 ValueError。"""
    mgr = ConfigManager(toml_path, kind="deeparche", new_mode=0o600)
    try:
        data = mgr.load()
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"目标 TOML 非法，拒绝写入（避免破坏配置）: {toml_path} —— {exc}"
        ) from exc
    providers = _providers_table(data, toml_path)
    section = providers.get(provider_id)
    if section is None:
        return ProviderStatus(provider_id, {}, "", _PROVIDER_STATE_ABSENT,
                              False)
    if not isinstance(section, dict):
        raise ValueError(
            f"[providers.{provider_id}] 必须是配置节（键值对）: {toml_path}")
    api_key = section.get("api_key")
    if api_key is not None and not isinstance(api_key, str):
        raise ValueError(
            f"[providers.{provider_id}].api_key 必须是字符串: {toml_path}")
    env_name = ""
    if isinstance(api_key, str):
        match = _ENV_REF_RE.fullmatch(api_key.strip())
        if match:
            env_name = match.group(1)
    if isinstance(api_key, str) and api_key.strip() and not env_name:
        return ProviderStatus(provider_id, section, "", _PROVIDER_STATE_PLAINTEXT,
                              False)
    key = env_name or key_env(provider_id)
    if not api_key:
        state = _PROVIDER_STATE_MISSING_KEY
        return ProviderStatus(provider_id, section, key, state, False)
    configured = bool(_env_value(env_path, key))
    return ProviderStatus(
        provider_id, section, key,
        _PROVIDER_STATE_CONFIGURED if configured else _PROVIDER_STATE_UNCONFIGURED,
        configured,
    )


def validate_provider_id(provider_id: str) -> bool:
    """供应商 id 校验（2026-08-16 审查修复 BUG-3）。

    toml 节头 `[providers.<id>]` 的 id 若含点号会形成**嵌套表结构**
    （[providers.a.b] = a 的子表 b——静默错误结构）、含引号/方括号会
    破坏节头。限制为 [A-Za-z0-9_-]+（key_env 命名的转义前提）。
    """
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", provider_id))


def _toml_quote(v: str) -> str:
    """TOML 字符串转义（2026-08-15 F3 加固——注入防御）。

    用户输入含引号/反斜杠/换行会破坏 toml 结构甚至注入节——
    转义后写入（TOML 基础字符串转义规则子集）。
    """
    return '"' + (v.replace("\\", "\\\\").replace('"', '\\"')
                   .replace("\n", "\\n").replace("\r", "\\r")) + '"'


def write_env(path: Path, key: str, value: str) -> None:
    """.env 幂等写入（薄包装——唯一实现在 `product.orch.env.write_env_value`）。"""
    from deeparche.product.orch.env import write_env_value
    write_env_value(path, key, value)


def audit_auth(target: str, provider_id: str, key_env_name: str,
               work_dir: Path | None = None, *, mode: str = "new") -> None:
    """auth 写入审计（2026-08-15 F3——设计承诺补齐；不含密钥值）。

    2026-09-10（Phase 1 单源）：落盘委托 orch/approval.log_auth——
    与审批审计共用同一写者（此前本函数自带一套追加实现）。
    2026-11-07 OUT-000144：失败不再静默吞掉；由调用方回滚并可见报错。
    """
    from deeparche.product.orch.approval import log_auth
    log_auth(str(work_dir or Path.cwd()), target, provider_id, key_env_name,
             mode=mode)


def _snapshot(path: Path) -> bytes | None:
    """记录写入前文件内容（不存在 = None）。"""
    return path.read_bytes() if path.is_file() else None


def _restore_snapshot(path: Path, before: bytes | None) -> None:
    """恢复写入前内容；原文件不存在则删除本次新建文件。"""
    if before is None:
        path.unlink(missing_ok=True)
        return
    atomic_write_text(path, before.decode("utf-8"),
                      new_mode=0o600, preserve_mode=True)


def _rollback_auth(env_path: Path, old_env: bytes | None,
                   toml_path: Path, old_toml: bytes | None, *,
                   emit: Emit | None = None) -> None:
    """恢复 .env/TOML；失败逐项可见，不掩盖原始错误。"""
    errors: list[str] = []
    for path, before in ((env_path, old_env), (toml_path, old_toml)):
        try:
            _restore_snapshot(path, before)
        except Exception as exc:  # noqa: BLE001 —— 回滚失败必须可见
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
    if errors:
        _emit(emit, "⚠  auth 回滚未完成（请手工检查）：" + "；".join(errors))


def _provider_block(provider_id: str, name: str, base_url: str,
                    key_env_name: str, models: list[str],
                    default_model: str) -> str:
    """生成 [providers.<id>] toml 节（compatible 协议——最通用）。"""
    lines = [f'[providers.{provider_id}]']
    if name:
        lines.append(f"name = {_toml_quote(name)}")
    if base_url:
        lines.append(f"base_url = {_toml_quote(base_url)}")
    lines.append(f'api_key = "${{{key_env_name}}}"')
    lines.append('protocol = "compatible"')
    if models:
        lines.append(f'models = [{", ".join(_toml_quote(m) for m in models)}]')
    if default_model:
        lines.append(f"default_model = {_toml_quote(default_model)}")
    return "\n".join(lines)


def _preflight_toml(path: Path, provider_id: str) -> None:
    """在触碰 .env/audit 之前校验目标 TOML（CP2/CP3）。"""
    mgr = ConfigManager(path, kind="deeparche", new_mode=0o600)
    try:
        data = mgr.load()
    except Exception as exc:  # noqa: BLE001 —— 非法 TOML 必须可见拒写
        raise ValueError(
            f"目标 TOML 非法，拒绝写入（避免破坏配置）: {path} —— {exc}"
        ) from exc
    providers = _providers_table(data, path)
    if provider_id in providers:
        section = providers.get(provider_id)
        if not isinstance(section, dict):
            raise ValueError(
                f"[providers.{provider_id}] 必须是配置节（键值对）: {path}")
        raise ValueError(
            "已存在同名供应商节——为保护手工配置未改写"
            "（请手工编辑或删除该节后重跑）")


def write_toml(path: Path, provider_id: str, block: str) -> str:
    """toml 幂等写入（**先校验、备份、后写、回读**）。

    - 文件不存在 → 创建（头注释 + 供应商节）
    - 已存在且无同名节 → 文本追加该节
    - 已存在同名节 → 拒绝改写（返回提示——保护手工配置）
    - 已存在非法 TOML → 拒绝写入（不在 parse 失败的文件上追加）
    """
    header = ("# deeparche 配置（auth 向导生成——2026-08-15）\n"
              "# 完整参考：deeparche.example.toml；层级语义：.tasks/PLAN/"
              "配置扫描层级与auth快速配置-设计方案-20260815.md\n")
    import tomllib

    mgr = ConfigManager(path, kind="deeparche", new_mode=0o600)
    if path.exists():
        try:
            data = mgr.load()
        except Exception as exc:  # noqa: BLE001 —— 非法 TOML 必须可见拒写
            raise ValueError(
                f"目标 TOML 非法，拒绝写入（避免破坏配置）: {path} —— {exc}"
            ) from exc
        providers = _providers_table(data, path)
        if provider_id in providers:
            section = providers.get(provider_id)
            if not isinstance(section, dict):
                raise ValueError(
                    f"[providers.{provider_id}] 必须是配置节（键值对）: {path}")
            return "已存在同名供应商节——为保护手工配置未改写（请手工编辑或删除该节后重跑）"
        existing = path.read_text(encoding="utf-8")
        mgr.backup()
    else:
        existing = None

    expected = tomllib.loads(block).get("providers", {}).get(provider_id)
    if expected is None:
        raise ValueError(f"供应商节生成失败（缺少 [providers.{provider_id}]）")
    if existing is None:
        atomic_write_text(path, header + "\n" + block + "\n",
                          new_mode=0o600)
        result = "已创建"
    else:
        atomic_write_text(path, existing + "\n" + block + "\n",
                          new_mode=0o600)
        result = "已追加供应商节"

    # 写后回读（与 ConfigManager 的 set 同一纪律；不允许只 backup 不 readback）
    data = mgr.load()
    actual = _providers_table(data, path).get(provider_id)
    if actual != expected:
        raise ValueError(
            f"auth TOML 回读不一致：{path}（期望 {expected!r}，实际 {actual!r}）")
    return result


def _update_toml(path: Path, provider_id: str, fields: dict) -> dict:
    """更新既有 provider 节（复用 ConfigManager：备份+行级+回读）。"""
    mgr = ConfigManager(path, kind="deeparche", new_mode=0o600)
    result = mgr.write_sections({f"providers.{provider_id}": fields},
                                readback=True)
    if not result.get("verified"):
        raise ValueError(
            f"auth TOML 回读不一致：{path}（provider={provider_id}）")
    return result


def _write_env_ref(toml_path: Path, provider_id: str, key_name: str,
                   key: str, env_path: Path) -> None:
    """auth 统一 env-ref 写入（复用 ConfigManager.set_env_ref 事务）。"""
    mgr = ConfigManager(toml_path, kind="deeparche", new_mode=0o600)
    res = mgr.set_env_ref(
        f"providers.{provider_id}.api_key", key_name, key,
        env_path=env_path, overwrite=True)
    if not res.ok:
        detail = res.conflict.message if res.conflict else "未知错误"
        raise ValueError(f"auth .env 写入失败：{detail}")


def commit_new_provider(provider_id: str, fields: dict, *, target: str,
                        env_path: Path, toml_path: Path, cfg_dir: Path,
                        note: str, emit: Emit | None = None) -> int:
    """新 provider 事务：TOML 节 + `.env`（set_env_ref）+ 审计（失败回滚）。"""
    key_name = fields["api_key"][2:-1]
    block = _provider_block(provider_id, fields["name"], fields["base_url"],
                            key_name, fields["models"], fields["default_model"])
    old_env = _snapshot(env_path)
    old_toml = _snapshot(toml_path)
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        # 预检必须在任何写入之前：非法 providers 形状/同名节不得留下孤儿 key。
        _preflight_toml(toml_path, provider_id)
        toml_result = write_toml(toml_path, provider_id, block)
        if toml_result not in ("已创建", "已追加供应商节"):
            raise ValueError(f"auth TOML 未写入：{toml_result}")
        _write_env_ref(toml_path, provider_id, key_name, fields["_key"],
                       env_path)
        audit_auth(target, provider_id, key_name, cfg_dir.parent, mode="new")
    except KeyboardInterrupt:
        _rollback_auth(env_path, old_env, toml_path, old_toml, emit=emit)
        _emit(emit, "\n已取消（Ctrl+C）——本次配置写入已回滚")
        return 130
    except Exception as exc:  # noqa: BLE001
        _rollback_auth(env_path, old_env, toml_path, old_toml, emit=emit)
        _emit(emit, "Error: auth 写入失败，已回滚："
                    f"{type(exc).__name__}: "
                    f"{redact_text(exc, fields.get('_key'))}")
        return 1
    _emit(emit, "\n" + "─" * 50)
    _emit(emit, f"✅ 密钥已写入: {env_path}")
    _emit(emit, f"✅ 配置{toml_result}: {toml_path}")
    _emit(emit, f"   环境变量名: {key_name}（toml 只存变量名——密钥与配置分离）")
    _emit(emit, f"   生效范围: {note}")
    _emit(emit, "   重启 CLI 即生效；/config 查看当前供应商与模型。")
    return 0


def commit_reauth(provider_id: str, status: ProviderStatus, key: str, *,
                  target: str, env_path: Path, toml_path: Path,
                  cfg_dir: Path, note: str,
                  emit: Emit | None = None) -> int:
    """既有 provider reauth 事务：只写 `.env`（TOML 逐字不变）。"""
    old_env = _snapshot(env_path)
    old_toml = _snapshot(toml_path)
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        if status.missing_key or status.plaintext:
            raise ValueError(
                "reauth 仅适用于已声明 ${VAR} 的 provider（请用 reconfigure）")
        _write_env_ref(toml_path, provider_id, status.key_env, key, env_path)
        audit_auth(target, provider_id, status.key_env, cfg_dir.parent,
                   mode="reauth")
    except KeyboardInterrupt:
        _rollback_auth(env_path, old_env, toml_path, old_toml, emit=emit)
        _emit(emit, "\n已取消（Ctrl+C）——本次配置写入已回滚")
        return 130
    except Exception as exc:  # noqa: BLE001
        _rollback_auth(env_path, old_env, toml_path, old_toml, emit=emit)
        _emit(emit, "Error: auth 写入失败，已回滚："
                    f"{type(exc).__name__}: {redact_text(exc, key)}")
        return 1
    _emit(emit, "\n" + "─" * 50)
    _emit(emit, f"✅ 密钥已写入: {env_path}")
    _emit(emit, f"✅ provider 定义未改: {toml_path}")
    _emit(emit, f"   环境变量名: {status.key_env}（reauth 只更新 .env）")
    _emit(emit, f"   生效范围: {note}")
    return 0


def commit_reconfigure(provider_id: str, status: ProviderStatus,
                       fields: dict, *, target: str, env_path: Path,
                       toml_path: Path, cfg_dir: Path, note: str,
                       emit: Emit | None = None) -> int:
    """既有 provider reconfigure 事务：`.env`（set_env_ref）+ TOML 更新 + 审计。"""
    old_env = _snapshot(env_path)
    old_toml = _snapshot(toml_path)
    key_name = fields["api_key"][2:-1]
    tfields = {k: v for k, v in fields.items() if not k.startswith("_")}
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        _write_env_ref(toml_path, provider_id, key_name, fields["_key"],
                       env_path)
        result = _update_toml(toml_path, provider_id, tfields)
        audit_auth(target, provider_id, key_name, cfg_dir.parent,
                   mode="reconfigure")
    except KeyboardInterrupt:
        _rollback_auth(env_path, old_env, toml_path, old_toml, emit=emit)
        _emit(emit, "\n已取消（Ctrl+C）——本次配置写入已回滚")
        return 130
    except Exception as exc:  # noqa: BLE001
        _rollback_auth(env_path, old_env, toml_path, old_toml, emit=emit)
        _emit(emit, "Error: auth 写入失败，已回滚："
                    f"{type(exc).__name__}: "
                    f"{redact_text(exc, fields.get('_key'), status.section.get('api_key'))}")
        return 1
    _emit(emit, "\n" + "─" * 50)
    _emit(emit, f"✅ 密钥已写入: {env_path}")
    _emit(emit, f"✅ 配置已更新: {toml_path}")
    _emit(emit, f"   环境变量名: {key_name}；backup={result.get('backup')}")
    _emit(emit, f"   生效范围: {note}")
    return 0
