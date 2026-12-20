"""auth 快速配置向导（2026-08-15 配置层级 v2——R11-b）。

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

职责边界（DEC-000126 D1）：provider 状态识别、凭证/TOML 写入事务、回滚与
审计在 `product.process.auth`；本模块只负责交互、输入、提示与确认，不进入
`product.harness`。
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

from deeparche.product.process import auth as auth_api
from deeparche.product.process import config_env


def _emit_line(text: str, level: str = "info") -> None:
    """向导输出 sink（process auth 事务只返回文本，不直接 print）。"""
    print(text)


def _display_provider(provider_id: str, status: auth_api.ProviderStatus) -> None:
    section = status.section
    print(f'Provider "{provider_id}" already exists')
    print(f"  name: {section.get('name') or provider_id}")
    print(f"  base_url: {section.get('base_url') or '(未设置)'}")
    if status.plaintext:
        print(f"  api_key: {auth_api.mask_api_key(section.get('api_key'))}")
    elif status.missing_key:
        print(f"  api_key: <missing>（建议使用 {status.key_env}）")
    else:
        print(f"  api_key: ${{{status.key_env}}}"
              + ("（已配置）" if status.configured else "（未配置）"))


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
        "api_key": "${" + (key_env or auth_api.key_env(provider_id)) + "}",
        "models": models,
        "default_model": default_model,
        "_key": key,
    }


def _print_reconfigure_diff(status: auth_api.ProviderStatus, fields: dict) -> None:
    print("字段差异：")
    for key in ("name", "base_url", "api_key", "models", "default_model"):
        old = status.section.get(key)
        new = fields.get(key)
        if old == new:
            continue
        if key == "api_key":
            old = auth_api.mask_api_key(old)
            new = auth_api.mask_api_key(new)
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
    paths = auth_api.resolve_auth_paths(target, work_dir=work_dir)
    if paths is None:
        print(f"未知目标 {target!r}——可选：local（项目本地级·默认）｜"
              f"user（用户全局级）。")
        return 1
    if mode not in (None, "reauth", "reconfigure"):
        print(f"Error: 未知 auth mode {mode!r}（可选 reauth|reconfigure）")
        return 1
    cfg_dir = paths.cfg_dir
    env_path = paths.env_path
    toml_path = paths.toml_path
    note = paths.note

    print(f"DeepArche auth（目标：{target}——{note}）\n")
    selected = str(provider_id).strip() if provider_id is not None else None
    if selected is not None and not auth_api.validate_provider_id(selected):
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
                if not auth_api.validate_provider_id(selected):
                    print("已取消（id 非法——只允许字母/数字/下划线/连字符；"
                          "点号会形成 toml 嵌套结构）")
                    return 1
            try:
                status = auth_api.provider_status(toml_path, selected, env_path)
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
                return auth_api.commit_new_provider(
                    selected, fields, target=target, env_path=env_path,
                    toml_path=toml_path, cfg_dir=cfg_dir, note=note,
                    emit=_emit_line)

            _display_provider(selected, status)
            if status.plaintext:
                print("  ⚠ api_key 为明文：reauth 不会改写 TOML；"
                      "请选择 reconfigure 或直接编辑 TOML。")
            elif status.missing_key:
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
                if status.plaintext:
                    print("Error: api_key 为明文，不能通过 .env 静默替换；"
                          "请使用 reconfigure 或直接编辑 TOML。")
                    return 1
                if status.missing_key:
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
                return auth_api.commit_reauth(
                    selected, status, key, target=target, env_path=env_path,
                    toml_path=toml_path, cfg_dir=cfg_dir, note=note,
                    emit=_emit_line)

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
                return auth_api.commit_reconfigure(
                    selected, status, fields, target=target,
                    env_path=env_path, toml_path=toml_path,
                    cfg_dir=cfg_dir, note=note, emit=_emit_line)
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
    work = Path(work_dir) if work_dir is not None else Path.cwd()
    print(f"未找到可用密钥（缺少环境变量 {key_env}）。"
          if key_env else "未配置任何供应商。")
    try:
        target = config_env.resolve_bootstrap_target(
            str(work), interactive=sys.stdin.isatty(), intent="init")
    except config_env.BootstrapTargetError as exc:
        print(f"Error: {exc}")
        return 1
    for line in config_env.describe_bootstrap_target(target):
        print(line)
    if target.notice:
        print(target.notice)
    if config_env.resolve_config_dir(str(work)).directory is None:
        config_env.init_config(target)
    rc = run_auth_wizard(target.layer, work_dir=work)
    if rc == 0:
        print_bootstrap_tip()
    return rc


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "local"
    sys.exit(run_auth_wizard(target))
