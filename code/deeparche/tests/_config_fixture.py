"""测试配置落点单源（2026-10-03——配置来源统一前置）。

工作区内的配置（`deeparche.toml` / `permissions.toml` / `.env`）只有**一个生效落点**：
`<work>/.deeparche/`。此前测试里两种写法并存（`<work>/` 与 `<work>/.deeparche/`）——
配置来源模型收敛为"两级 + 本地级优先"后，`<work>/` 不再被读，fixture 必须落到本地级。
把落点收敛到本模块：来源模型再演进时只改这里（不再横扫 30 个测试文件）。

为什么不并入 `_test_bootstrap.py`：那个模块 **import 即产生副作用**
（`isolate_user_config()` 改写 HOME/USERPROFILE/APPDATA）——本模块保持零副作用。
"""

from __future__ import annotations

import os
from pathlib import Path


def write_config(work: str | os.PathLike[str], name: str, text: str, *,
                 encoding: str = "utf-8") -> str:
    """把配置写到工作区**本地级**（`<work>/.deeparche/<name>`）——返回写入路径。

    签名兼容 `Path.write_text(text, encoding=…)` 的调用点（前缀替换即可迁移）。
    """
    path = Path(work) / ".deeparche" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding)
    return str(path)
