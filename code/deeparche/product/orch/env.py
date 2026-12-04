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


def load_env(work_dir: str = ".", *, include_user: bool = True) -> None:
    """加载**来源层**的 `.env` 到进程环境（精确 > 模糊）。

    Args:
        work_dir: 工作目录（来源判定的锚定目录；Agent 门面传其 work_dir
            ——服务场景配置随项目走）
        include_user: 是否允许来源落在用户全局级（False = 测试/沙箱隔离）
    """
    from deeparche.product.orch.config import env_write_target
    path = Path(env_write_target(work_dir, include_user=include_user))
    if not path.is_file():
        return

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return  # 有意静默：无法读取 ⇒ 与"没有该文件"同效（系统环境不受影响）
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        # **覆盖**（精确 > 模糊）——不是"仅当系统环境没有该键时"
        os.environ[key] = value.strip()
