"""
产品环境变量加载（A′5 2026-09-12——自 cli/main.py 抽出，CLI 与 Agent 门面共用）。

**只读来源层的那一个 `.env`**（2026-10-03 配置来源统一——T8）：
- 来源层由 `resolve_config_source` 决定（项目本地级 `./.deeparche/` →
  用户全局级 `~/.deeparche/`，首个"有配置"的层）；
- **精确 > 模糊**（用户 2026-10-03 裁决）：来源层 `.env` 里已配置的键
  **优先于**系统环境变量——`.env` 是**精确指定**，系统环境是宽泛兜底；
- `.env` 未覆盖的键才回落读系统环境变量（即保持原样，不做任何改写）。

历史（已否决的两套语义，避免重蹈）：
- v2/v3 三层叠加（用户级 → 仓库级 → 本地级，后层覆盖前层）——与"来源唯一"
  冲突，且"仓库级 `./.env`"已随仓库级一并移除；
- "系统环境变量永远最高（不可被 .env 覆盖）"——与用户裁决方向相反。

v2 显式原则不变：**无向上扫描**（父目录意外加载密钥不安全——v1 方案被否决）。

分层：产品层（约定读取——平台零约定： orch/llm/core 不读 .env）。
"""

from __future__ import annotations

import os
from pathlib import Path


def write_env_text(path, text: str, *, newline: str | None = None) -> None:
    """统一 `.env` 原子写：新建 0600；已有文件保留原 mode。

    不把 `.env` 塞进 `ConfigManager`（TOML 管理器）；底层仍是
    `config_write.atomic_write_text` 单一口。
    """
    from deeparche.product.orch.config_write import atomic_write_text
    atomic_write_text(path, text, newline=newline,
                      new_mode=0o600, preserve_mode=True)


def parse_env_entries(text: str) -> list[tuple[str, str]]:
    """`.env` 文本 → 有序 `(key, value)` 列表（**唯一解析器**）。

    规则：逐行 strip；跳过空行/注释/无 `=` 行；`key=value` 按首个 `=` 切分；
    key/value 均 strip；空 key 跳过。重复 key 保留全部条目（由调用方决定
    覆盖或冲突——`read_env_file` 后行覆盖前行，写事务拒绝重复）。
    """
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        entries.append((key, value.strip()))
    return entries


def read_env_file(path) -> dict[str, str]:
    """纯读取单个 `.env` 文件（不写 os.environ；缺失/不可读 → {}）。"""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    values: dict[str, str] = {}
    for key, value in parse_env_entries(text):
        values[key] = value
    return values


def read_env_values(work_dir: str = ".", *,
                    include_user: bool = True) -> dict[str, str]:
    """纯读取**当前来源层**的 `.env`（不写 os.environ、不跨层合并/不向上扫描）。"""
    from deeparche.product.orch.config import env_write_target
    return read_env_file(Path(env_write_target(work_dir, include_user=include_user)))


def effective_env(work_dir: str = ".", *,
                  include_user: bool = True) -> dict[str, str]:
    """有效 env = 来源层 `.env` 覆盖 `os.environ`（不修改 os.environ）。"""
    env = dict(os.environ)
    env.update(read_env_values(work_dir, include_user=include_user))
    return env


def effective_env_for_source_dir(directory) -> dict[str, str]:
    """指定配置目录的 `.env` 覆盖 `os.environ`（user-only 配置面用）。"""
    from deeparche.product.orch.config import ENV_FILENAME
    env = dict(os.environ)
    env.update(read_env_file(Path(directory) / ENV_FILENAME))
    return env


def load_env(work_dir: str = ".", *, include_user: bool = True) -> None:
    """加载**来源层**的 `.env` 到进程环境（精确 > 模糊）。

    与 `read_env_values` 复用同一解析器；只写 os.environ，不跨层合并。
    """
    for key, value in read_env_values(
            work_dir, include_user=include_user).items():
        # **覆盖**（精确 > 模糊）——不是"仅当系统环境没有该键时"
        os.environ[key] = value


def write_env_value(path, key: str, value: str) -> None:
    """`.env` 幂等写入：同名变量替换为单行；不存在则追加（唯一写实现）。"""
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    prefix = key + "="
    out: list[str] = []
    replaced = False
    for line in lines:
        if line.strip().startswith(prefix):
            if not replaced:
                out.append(f"{prefix}{value}")
                replaced = True
            continue
        out.append(line)
    if not replaced:
        out.append(f"{prefix}{value}")
    write_env_text(p, "\n".join(out) + "\n")


def remove_env_value(path, key: str) -> bool:
    """删除 `.env` 中同名变量行（返回是否删除；原子写保留 mode）。"""
    p = Path(path)
    if not p.is_file():
        return False
    lines = p.read_text(encoding="utf-8").splitlines()
    prefix = key + "="
    kept = [line for line in lines if not line.strip().startswith(prefix)]
    removed = len(kept) != len(lines)
    if removed:
        write_env_text(p, "\n".join(kept) + ("\n" if kept else ""))
    return removed
