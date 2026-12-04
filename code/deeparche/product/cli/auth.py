"""
auth 快速配置向导（2026-08-15 配置层级 v2——R11-b）。

定位：1 分钟配置颗粒度——零文件知识即可跑通（教学定位配套）。
    deeparche config auth [--target local|user]
    deeparche config auth --provider <id> --reauth
    deeparche config auth --provider <id> --reconfigure

两级目标（默认 local——安全默认）：
- local    → ./.deeparche/deeparche.toml + ./.deeparche/.env（不入库）
- user     → {user_config_dir()}/deeparche.toml + .env（全局兜底）
项目仓库级（./deeparche.toml + ./.env）已于 2026-10-03 移除。

安全：
- 密钥零回显（getpass）；密钥只写目标 .env（toml 只存 api_key 变量名）
- 已有 provider：默认 reauth 只轮换 .env；显式 reconfigure 才改定义
- 新 provider：保留快速创建；TOML 始终是完整配置中心

"""

from __future__ import annotations

import getpass
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from deeparche.product.orch.config import (
    config_filename,
    local_config_dir_name,
    user_config_dir,
)
from deeparche.product.orch.config_manager import ConfigManager
from deeparche.product.orch.config_write import atomic_write_text

_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_PROVIDER_STATE_ABSENT = "absent"
_PROVIDER_STATE_UNCONFIGURED = "unconfigured"
_PROVIDER_STATE_CONFIGURED = "configured"
_PROVIDER_STATE_PLAINTEXT = "plaintext"
_PROVIDER_STATE_MISSING_KEY = "missing_key"
_PLAINTEXT_TEXT = "<plaintext:redacted>"
_SECRET_TEXT = _PLAINTEXT_TEXT


def _mask_api_key(value: object) -> str:
    """api_key 展示的唯一脱敏器（绝不返回明文 secret）。"""
    text = str(value or "").strip()
    if not text:
        return "<missing>"
    if _ENV_REF_RE.fullmatch(text):
        return text
    return _PLAINTEXT_TEXT


def _redact_text(text: object, *secrets: object) -> str:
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


def _key_env(provider_id: str) -> str:
    return f"{provider_id.upper().replace('-', '_').replace('.', '_')}_API_KEY"


def _env_value(env_path: Path, key: str) -> str:
    """读取目标层 .env 的值（不加载/不污染进程环境）；系统 env 兜底。"""
    value = os.environ.get(key, "")
    if env_path.is_file():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                text = line.strip()
                if not text or text.startswith("#") or "=" not in text:
                    continue
                name, raw = text.split("=", 1)
                if name.strip() == key:
                    return raw.strip()
        except OSError:
            return value
    return value


def _providers_table(data: dict, path: Path) -> dict:
    """`[providers]` 必须是表；非表/非法节形状 fail-visible（M2/B10）。"""
    raw = data.get("providers")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"[providers] 必须是表（[providers.<id>]）: {path}")
    return raw


def _provider_status(toml_path: Path, provider_id: str,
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
    key_env = env_name or _key_env(provider_id)
    if not api_key:
        state = _PROVIDER_STATE_MISSING_KEY
        return ProviderStatus(provider_id, section, key_env, state, False)
    configured = bool(_env_value(env_path, key_env))
    return ProviderStatus(
        provider_id, section, key_env,
        _PROVIDER_STATE_CONFIGURED if configured else _PROVIDER_STATE_UNCONFIGURED,
        configured,
    )


def _display_provider(provider_id: str, status: ProviderStatus) -> None:
    section = status.section
    print(f'Provider "{provider_id}" already exists')
    print(f"  name: {section.get('name') or provider_id}")
    print(f"  base_url: {section.get('base_url') or '(未设置)'}")
    if status.state == _PROVIDER_STATE_PLAINTEXT:
        print(f"  api_key: {_PLAINTEXT_TEXT}")
    elif status.state == _PROVIDER_STATE_MISSING_KEY:
        print(f"  api_key: <missing>（建议使用 {status.key_env}）")
    else:
        print(f"  api_key: ${{{status.key_env}}}"
              + ("（已配置）" if status.configured else "（未配置）"))


def _validate_provider_id(provider_id: str) -> bool:
    """供应商 id 校验（2026-08-16 审查修复 BUG-3）。

    toml 节头 `[providers.<id>]` 的 id 若含点号会形成**嵌套表结构**
    （[providers.a.b] = a 的子表 b——静默错误结构）、含引号/方括号会
    破坏节头。限制为 [A-Za-z0-9_-]+（key_env 命名的转义前提）。
    """
    import re
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", provider_id))


def _toml_quote(v: str) -> str:
    """TOML 字符串转义（2026-08-15 F3 加固——注入防御）。

    用户输入含引号/反斜杠/换行会破坏 toml 结构甚至注入节——
    转义后写入（TOML 基础字符串转义规则子集）。
    """
    return '"' + (v.replace("\\", "\\\\").replace('"', '\\"')
                   .replace("\n", "\\n").replace("\r", "\\r")) + '"'


def _write_env(path: Path, key: str, value: str) -> None:
    """.env 幂等写入：同名变量替换该行；不存在则追加。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    prefix = key + "="
    replaced = False
    out: list[str] = []
    for line in lines:
        if line.strip().startswith(prefix):
            out.append(f"{prefix}{value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{prefix}{value}")
    from deeparche.product.orch.env import write_env_text
    write_env_text(path, "\n".join(out) + "\n")


def _audit_auth(target: str, provider_id: str, key_env: str,
                work_dir: Path | None = None, *, mode: str = "new") -> None:
    """auth 写入审计（2026-08-15 F3——设计承诺补齐；不含密钥值）。

    2026-09-10（Phase 1 单源）：落盘委托 orch/approval.log_auth——
    与审批审计共用同一写者（此前本函数自带一套追加实现）。
    2026-11-07 OUT-000144：失败不再静默吞掉；由调用方回滚并可见报错。
    """
    from deeparche.product.orch.approval import log_auth
    log_auth(str(work_dir or Path.cwd()), target, provider_id, key_env,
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
                   toml_path: Path, old_toml: bytes | None) -> None:
    """恢复 .env/TOML；失败逐项可见，不掩盖原始错误。"""
    errors: list[str] = []
    for path, before in ((env_path, old_env), (toml_path, old_toml)):
        try:
            _restore_snapshot(path, before)
        except Exception as exc:  # noqa: BLE001 —— 回滚失败必须可见
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
    if errors:
        print("⚠  auth 回滚未完成（请手工检查）：" + "；".join(errors))


def _provider_block(provider_id: str, name: str, base_url: str,
                    key_env: str, models: list[str],
                    default_model: str) -> str:
    """生成 [providers.<id>] toml 节（compatible 协议——最通用）。"""
    lines = [f'[providers.{provider_id}]']
    if name:
        lines.append(f"name = {_toml_quote(name)}")
    if base_url:
        lines.append(f"base_url = {_toml_quote(base_url)}")
    lines.append(f'api_key = "${{{key_env}}}"')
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


def _write_toml(path: Path, provider_id: str, block: str) -> str:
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


def _prompt_text(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    return input(f"{label}{suffix}: ").strip() or default


def _prompt_secret() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("API Key（输入不回显）: ").strip()
    return input("API Key（非 tty——输入会回显）: ").strip()


def _confirm(label: str, *, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    raw = input(f"{label} {hint}: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "是")


def _prompt_new_fields(provider_id: str, *,
                       current: dict | None = None,
                       key_env: str = "") -> dict:
    cur = current or {}
    name = _prompt_text("供应商显示名（回车 = 与 id 相同）",
                        str(cur.get("name") or provider_id))
    base_url = _prompt_text("base_url（回车跳过——稍后可手工填写）",
                            str(cur.get("base_url") or ""))
    key = _prompt_secret()
    if not key:
        raise ValueError("key 为空")
    models_default = ",".join(str(m) for m in (cur.get("models") or []))
    models_raw = _prompt_text("模型列表（逗号分隔，回车跳过）", models_default)
    models = [m.strip() for m in models_raw.split(",") if m.strip()]
    default_model = _prompt_text(
        "默认模型名（回车跳过）", str(cur.get("default_model") or ""))
    return {
        "name": name,
        "base_url": base_url,
        "api_key": "${" + (key_env or _key_env(provider_id)) + "}",
        "models": models,
        "default_model": default_model,
        "_key": key,
    }


def _commit_new(provider_id: str, fields: dict, *, target: str, env_path: Path,
                toml_path: Path, cfg_dir: Path, note: str) -> int:
    key_env = fields["api_key"][2:-1]
    block = _provider_block(provider_id, fields["name"], fields["base_url"],
                            key_env, fields["models"], fields["default_model"])
    old_env = _snapshot(env_path)
    old_toml = _snapshot(toml_path)
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        # 预检必须在 .env 之前：非法 providers 形状/同名节不得留下孤儿 key。
        _preflight_toml(toml_path, provider_id)
        _write_env(env_path, key_env, fields["_key"])
        toml_result = _write_toml(toml_path, provider_id, block)
        if toml_result not in ("已创建", "已追加供应商节"):
            raise ValueError(f"auth TOML 未写入：{toml_result}")
        _audit_auth(target, provider_id, key_env, cfg_dir.parent, mode="new")
    except KeyboardInterrupt:
        _rollback_auth(env_path, old_env, toml_path, old_toml)
        print("\n已取消（Ctrl+C）——本次配置写入已回滚")
        return 130
    except Exception as exc:  # noqa: BLE001
        _rollback_auth(env_path, old_env, toml_path, old_toml)
        print("Error: auth 写入失败，已回滚："
              f"{type(exc).__name__}: "
              f"{_redact_text(exc, fields.get('_key'))}")
        return 1
    print("\n" + "─" * 50)
    print(f"✅ 密钥已写入: {env_path}")
    print(f"✅ 配置{toml_result}: {toml_path}")
    print(f"   环境变量名: {key_env}（toml 只存变量名——密钥与配置分离）")
    print(f"   生效范围: {note}")
    print("   重启 CLI 即生效；/config 查看当前供应商与模型。")
    return 0


def _commit_reauth(provider_id: str, status: ProviderStatus, key: str, *,
                   target: str, env_path: Path, toml_path: Path,
                   cfg_dir: Path, note: str) -> int:
    old_env = _snapshot(env_path)
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        _write_env(env_path, status.key_env, key)
        _audit_auth(target, provider_id, status.key_env, cfg_dir.parent,
                    mode="reauth")
    except KeyboardInterrupt:
        _rollback_auth(env_path, old_env, toml_path, _snapshot(toml_path))
        print("\n已取消（Ctrl+C）——本次配置写入已回滚")
        return 130
    except Exception as exc:  # noqa: BLE001
        _rollback_auth(env_path, old_env, toml_path, _snapshot(toml_path))
        print("Error: auth 写入失败，已回滚："
              f"{type(exc).__name__}: {_redact_text(exc, key)}")
        return 1
    print("\n" + "─" * 50)
    print(f"✅ 密钥已写入: {env_path}")
    print(f"✅ provider 定义未改: {toml_path}")
    print(f"   环境变量名: {status.key_env}（reauth 只更新 .env）")
    print(f"   生效范围: {note}")
    return 0


def _commit_reconfigure(provider_id: str, status: ProviderStatus,
                        fields: dict, *, target: str, env_path: Path,
                        toml_path: Path, cfg_dir: Path, note: str) -> int:
    old_env = _snapshot(env_path)
    old_toml = _snapshot(toml_path)
    key_env = fields["api_key"][2:-1]
    tfields = {k: v for k, v in fields.items() if not k.startswith("_")}
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        _write_env(env_path, key_env, fields["_key"])
        result = _update_toml(toml_path, provider_id, tfields)
        _audit_auth(target, provider_id, key_env, cfg_dir.parent,
                    mode="reconfigure")
    except KeyboardInterrupt:
        _rollback_auth(env_path, old_env, toml_path, old_toml)
        print("\n已取消（Ctrl+C）——本次配置写入已回滚")
        return 130
    except Exception as exc:  # noqa: BLE001
        _rollback_auth(env_path, old_env, toml_path, old_toml)
        print("Error: auth 写入失败，已回滚："
              f"{type(exc).__name__}: "
              f"{_redact_text(exc, fields.get('_key'), status.section.get('api_key'))}")
        return 1
    print("\n" + "─" * 50)
    print(f"✅ 密钥已写入: {env_path}")
    print(f"✅ 配置已更新: {toml_path}")
    print(f"   环境变量名: {key_env}；backup={result.get('backup')}")
    print(f"   生效范围: {note}")
    return 0


def _print_reconfigure_diff(status: ProviderStatus, fields: dict) -> None:
    print("字段差异：")
    for key in ("name", "base_url", "api_key", "models", "default_model"):
        old = status.section.get(key)
        new = fields.get(key)
        if old == new:
            continue
        if key == "api_key":
            old = _mask_api_key(old)
            new = _mask_api_key(new)
        print(f"  {key}: {old!r} -> {new!r}")


def run_auth_wizard(target: str = "local", *,
                    work_dir: str | Path | None = None,
                    provider_id: str | None = None,
                    mode: str | None = None) -> int:
    """auth 交互向导（new / reauth / reconfigure；Ctrl+C = 130）。

    * 已有 provider：默认 reauth（只写目标 .env，TOML 逐字不变）；
    * reconfigure：显式修改 provider 定义，备份 + 行级更新 + 回读；
    * 新 id：保持原快速创建；
    * 非 TTY 且状态不明确：可见错误，不静默选择。
    """
    work = Path(work_dir) if work_dir is not None else Path.cwd()
    if target == "user":
        cfg_dir = user_config_dir()
        note = "全局生效（~/.deeparche/——本机所有项目通用）"
    elif target == "local":
        cfg_dir = work / local_config_dir_name()
        note = "本地开发（.deeparche/ 不入库——安全默认）"
    else:
        print(f"未知目标 {target!r}——可选：local（项目本地级·默认）｜"
              f"user（用户全局级）。")
        return 1
    if mode not in (None, "reauth", "reconfigure"):
        print(f"Error: 未知 auth mode {mode!r}（可选 reauth|reconfigure）")
        return 1
    env_path = cfg_dir / ".env"
    toml_path = cfg_dir / config_filename()

    print(f"DeepArche auth（目标：{target}——{note}）\n")
    selected = str(provider_id).strip() if provider_id is not None else None
    if selected is not None and not _validate_provider_id(selected):
        print("已取消（id 非法——只允许字母/数字/下划线/连字符；"
              "点号会形成 toml 嵌套结构）")
        return 1

    while True:
        try:
            if selected is None:
                selected = input(
                    "供应商 id（如 myvendor——toml [providers.<id>] 节名）: "
                ).strip()
                if not selected:
                    print("已取消（id 为空）")
                    return 1
                if not _validate_provider_id(selected):
                    print("已取消（id 非法——只允许字母/数字/下划线/连字符；"
                          "点号会形成 toml 嵌套结构）")
                    return 1
            try:
                status = _provider_status(toml_path, selected, env_path)
            except ValueError as exc:
                print(f"Error: auth 配置预检失败：{exc}")
                return 1

            if not status.exists:
                if mode in ("reauth", "reconfigure"):
                    print(f"Error: provider {selected!r} 不存在，不能 {mode}。")
                    return 1
                try:
                    fields = _prompt_new_fields(selected)
                except (KeyboardInterrupt, EOFError):
                    print("\n已取消（Ctrl+C/EOF）")
                    return 130
                except ValueError as exc:
                    print(f"已取消（{exc}）")
                    return 1
                return _commit_new(
                    selected, fields, target=target, env_path=env_path,
                    toml_path=toml_path, cfg_dir=cfg_dir, note=note)

            _display_provider(selected, status)
            if status.state == _PROVIDER_STATE_PLAINTEXT:
                print("  ⚠ api_key 为明文：reauth 不会改写 TOML；"
                      "请选择 reconfigure 或直接编辑 TOML。")
            elif status.state == _PROVIDER_STATE_MISSING_KEY:
                print(f"  ⚠ api_key 缺失：需要 reconfigure 写入 "
                      f"${{{status.key_env}}}（或直接编辑 TOML）。")

            action = mode
            if action is None:
                if not sys.stdin.isatty():
                    print("Error: 已有 provider，但当前非 TTY；"
                          "请显式使用 --reauth 或 --reconfigure，"
                          "不静默选择。")
                    return 1
                print("\n[1] Re-authenticate（默认，只更新 credential）")
                print("[2] Reconfigure provider（显式修改定义）")
                print("[3] Use another id")
                print("[4] Cancel")
                choice = input("选择 [1-4]（默认 1）: ").strip() or "1"
                if choice == "3":
                    selected = None
                    mode = None
                    continue
                if choice == "4":
                    print("已取消")
                    return 1
                if choice == "1":
                    action = "reauth"
                elif choice == "2":
                    action = "reconfigure"
                else:
                    print("Error: 无效选择")
                    return 1

            if action == "reauth":
                if status.state == _PROVIDER_STATE_PLAINTEXT:
                    print("Error: api_key 为明文，不能通过 .env 静默替换；"
                          "请使用 reconfigure 或直接编辑 TOML。")
                    return 1
                if status.state == _PROVIDER_STATE_MISSING_KEY:
                    print("Error: api_key 缺失，仅写 .env 不足以修复定义；"
                          "请使用 reconfigure 或直接编辑 TOML。")
                    return 1
                if status.configured and not _confirm(
                        "该 provider 已有可用凭证，仍重新认证？", default=False):
                    print("已取消")
                    return 1
                try:
                    key = _prompt_secret()
                except (KeyboardInterrupt, EOFError):
                    print("\n已取消（Ctrl+C/EOF）")
                    return 130
                if not key:
                    print("已取消（key 为空）")
                    return 1
                return _commit_reauth(
                    selected, status, key, target=target, env_path=env_path,
                    toml_path=toml_path, cfg_dir=cfg_dir, note=note)

            if action == "reconfigure":
                try:
                    fields = _prompt_new_fields(
                        selected, current=status.section,
                        key_env=status.key_env)
                except (KeyboardInterrupt, EOFError):
                    print("\n已取消（Ctrl+C/EOF）")
                    return 130
                except ValueError as exc:
                    print(f"已取消（{exc}）")
                    return 1
                _print_reconfigure_diff(status, fields)
                if not _confirm("应用这些修改并继续？", default=False):
                    print("已取消")
                    return 1
                return _commit_reconfigure(
                    selected, status, fields, target=target,
                    env_path=env_path, toml_path=toml_path,
                    cfg_dir=cfg_dir, note=note)
        except (KeyboardInterrupt, EOFError):
            print("\n已取消（Ctrl+C/EOF）")
            return 130


def print_bootstrap_tip() -> None:
    """首次配置成功后的 CLI 提示（**只走 stdout**，不进 system/context/EventLog）。"""
    print("配置完成。")
    print("- 配置写法：问模型，或使用 config_info")
    print("- 当前配置：/config show|list")
    print("- 新建 Agent 工作区：让模型调用 workspace_scaffold")


def run_first_run_guide(key_env: str | None = None, *,
                        work_dir: str | Path | None = None) -> int:
    """首次使用引导（2026-08-15 F1；2026-11-04 OUT-000115 改写）。

    语义：先解析目标层（与 `config init|auth` 共用 resolver），目标为空配置
    时先 init；随后 auth。非交互且无现有来源时**可见报错**（不静默选层）。

    key_env=None（无供应商触发）时文案自适应——不引用具体变量名。
    提示只在 CLI 输出，不写 system prompt / 每轮 context / EventLog。
    """
    from deeparche.product.orch.config import (
        BootstrapTargetError,
        describe_bootstrap_target,
        resolve_bootstrap_target,
        resolve_config_source,
    )
    work = Path(work_dir) if work_dir is not None else Path.cwd()
    print(f"未找到可用密钥（缺少环境变量 {key_env}）。"
          if key_env else "未配置任何供应商。")
    try:
        target = resolve_bootstrap_target(
            str(work), interactive=sys.stdin.isatty(), intent="init")
    except BootstrapTargetError as exc:
        print(f"Error: {exc}")
        return 1
    for line in describe_bootstrap_target(target):
        print(line)
    if target.notice:
        print(target.notice)
    if resolve_config_source(str(work)).dir is None:
        from deeparche.product.orch.actions.config import init_config
        init_config(target)
    rc = run_auth_wizard(target.layer, work_dir=work)
    if rc == 0:
        print_bootstrap_tip()
    return rc


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "local"
    sys.exit(run_auth_wizard(target))
