"""安装期/产品公共配置目录契约（复用 orch.config 单源，不进入 harness）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "ConfigDirInfo",
    "channel_config_dir",
    "resolve_config_dir",
    "user_config_dir",
]


@dataclass(frozen=True)
class ConfigDirInfo:
    """配置目录/来源的公共只读投影（无 secret、无内部 ConfigSource 对象）。"""

    layer: str
    directory: str | None = None
    label: str = ""


def user_config_dir() -> Path:
    """用户级配置目录单源透传（返回 Path；不读盘）。"""
    from deeparche.product.orch.config import user_config_dir as _impl

    return _impl()


def channel_config_dir(channel_name: str, *, work_dir: str = ".",
                       include_user: bool = True,
                       create: bool = False) -> Path:
    """渠道私有配置目录单源透传（与 `orch.config.channel_config_dir` 同源）。"""
    from deeparche.product.orch.config import (
        channel_config_dir as _impl,
    )

    return _impl(channel_name, work_dir=work_dir,
                 include_user=include_user, create=create)


def resolve_config_dir(
    work_dir: str | os.PathLike[str] = ".",
    *,
    config_dir: str | os.PathLike[str] | None = None,
    include_user: bool = True,
) -> ConfigDirInfo:
    """解析产品/安装期配置目录与来源。

    - `config_dir is None`：复用 `resolve_config_source` 单源，返回
      `local` / `user` / `none` 三态（`directory=None` 表示当前无配置来源；
      不猜默认创建点、不写盘、不改变 ConfigSource 优先级）。
    - 显式 `config_dir`：只接受非空路径（相对路径基于 `work_dir` 解析，
      `~` 展开）；目录必须存在且为目录，缺失/非法（空串、NUL、文件等）
      fail-visible（`ValueError`）。显式目录不参与也不改变运行时
      `ConfigSource` 解析优先级，仅作为安装期/产品入口的显式路径投影。
    """
    if config_dir is not None:
        if isinstance(config_dir, bool) or not isinstance(
                config_dir, (str, os.PathLike)):
            raise ValueError(
                "config_dir 必须是路径字符串，"
                f"实际 {type(config_dir).__name__}")
        raw = os.fspath(config_dir)
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise ValueError("config_dir 不能为空或含 NUL")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path(work_dir).expanduser() / path
        path = path.absolute()
        if not path.exists():
            raise ValueError(f"config_dir 不存在: {path}")
        if not path.is_dir():
            raise ValueError(f"config_dir 不是目录: {path}")
        return ConfigDirInfo("explicit", str(path), "显式目录")

    from deeparche.product.orch.config import resolve_config_source

    src = resolve_config_source(str(work_dir), include_user=include_user)
    return ConfigDirInfo(
        src.layer,
        str(src.dir) if src.dir is not None else None,
        src.label,
    )
