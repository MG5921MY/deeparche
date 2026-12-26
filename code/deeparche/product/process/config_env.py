"""process config/env 管理面（DEC-000126 D1：bootstrap/config_admin/auth）。

职责：CLI 启动与 `config init|auth` 所需的**配置读取/来源/写入目标**入口。
全部复用既有单源，不新增配置源、不复制解析或写入实现：

- `product.config_path`：安装期/产品公共配置目录投影（`resolve_config_dir`
  → 公开 `ConfigDirInfo`；内部复用 orch.config 单源）；
- `orch.config`：work_dir 归一、来源判定（本地级 > 用户级，首个有配置者）、
  会话配置解析、bootstrap 目标解析/展示、类型错误；
- `orch.env`：来源层 `.env` 加载（精确 > 模糊）；
- `orch.actions.config.init_config`：缺失配置模板生成（不覆盖、不写 `.env`）。

auth 的凭证/TOML 写入事务在 `process.auth`；CLI 只负责交互、输入、提示、
确认（`product.cli.auth`）。本模块不进入 `product.harness`。

    from deeparche.product.process import config_env
    work_dir = config_env.resolve_work_dir(".")
    config_env.load_env(work_dir)
"""

from __future__ import annotations

from deeparche.product.config_path import (
    ConfigDirInfo,
    resolve_config_dir,
)
from deeparche.product.orch.config import (
    BootstrapTargetError,
    ResolvedConfig,
    SessionConfig,
    StartupWorkDir,
    StartupWorkDirError,
    describe_bootstrap_target,
    load_config,
    resolve_bootstrap_target,
    resolve_session_config,
    resolve_startup_work_dir,
    resolve_work_dir,
)
from deeparche.product.orch.env import (
    effective_env,
    load_env,
    read_env_values,
)

__all__ = [
    "BootstrapTargetError",
    "ConfigDirInfo",
    "ResolvedConfig",
    "SessionConfig",
    "StartupWorkDir",
    "StartupWorkDirError",
    "describe_bootstrap_target",
    "effective_env",
    "init_config",
    "load_config",
    "load_env",
    "read_env_values",
    "resolve_bootstrap_target",
    "resolve_config_dir",
    "resolve_session_config",
    "resolve_startup_work_dir",
    "resolve_work_dir",
]


def init_config(target, *, emit=None, examples: tuple[str, ...] = ()):
    """从包内示例资产生成缺失配置（不覆盖；复用 `actions.config` 单源）。"""
    from deeparche.product.orch.actions.config import init_config as _impl

    return _impl(target, emit=emit, examples=examples)
