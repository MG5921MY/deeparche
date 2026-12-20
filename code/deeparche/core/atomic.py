"""原子替换的**有界重试**（Windows 瞬时占用——**单源**）。

## 为什么需要

`[事实]` Windows 上 `os.replace`（`MoveFileEx` + `REPLACE_EXISTING`）在目标被
另一进程**短暂持有**时抛 `PermissionError [WinError 5]` 或 `OSError [WinError 32]`
——典型来源：杀软实时扫描、索引器、并发写者。**瞬时且非确定性**：
"`write_text` 后立刻 `os.replace`" 正是最容易撞上的形态。

`[事实]` 本仓实测（多次全量闸门，2026-10-09 / 2026-10-19）：

| 套件 | 失败点 | 单跑 |
|---|---|---|
| `test_config_write` | `config_write.atomic_write_text` | 3/3 过 |
| `test_approval_relay` / `test_approval_command_confirm` / `test_approval_cli_bus` | `approval_api._atomic_write`（审批请求发布） | 全过 |

⇒ 属"环境瞬时占用"，**不是**被测逻辑的缺陷。

## 为什么在 core

`[事实]` 原子替换的调用点横跨四层：`orch/session.py`（会话 manifest / 段）、
`builtin/file_io.py`（文件工具落盘）、`builtin/output_store.py`、
`product/orch/approval_api.py`、`product/orch/config_write.py`、`product/orch/capabilities.py`（能力快照——work_dir 级共享状态，唯一 tmp + fsync + 有界替换）、`product/tools/_state.py`。
`[事实]` `check_dependencies.py` 的层规则：`orch` 只能依赖 `core`+`llm`、
`builtin` 只能依赖 `core` ⇒ **单源只能落 core**（此前只有 `config_write`
一处有重试，其余 6 处裸调 ⇒ 违反路径单一，且每一处都可能复现同一 flake）。

## 语义

- 只在**占用类**错误上重试（`PermissionError` 或 `winerror in (5, 32)`）；
- **非占用类错误立即抛**（磁盘满 / 路径不存在…——不重试、不掩盖）；
- 重试有界（默认 5 次、0.05s 起线性退避 ≈ 0.75s 总量级）；耗尽后**原样抛**
  （绝不吞错——铁律"不静默降级"）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

#: 重试次数 / 首次退避（秒）——退避为 `delay * (i + 1)` 线性。
REPLACE_ATTEMPTS = 5
REPLACE_DELAY = 0.05

#: 视为"瞬时占用"的 Windows 错误码（`PermissionError` 亦一律视为占用类）。
_TRANSIENT_WINERRORS = (5, 32)


def replace_with_retry(tmp: str | os.PathLike[str],
                       path: str | os.PathLike[str], *,
                       attempts: int = REPLACE_ATTEMPTS,
                       delay: float = REPLACE_DELAY) -> None:
    """`os.replace(tmp, path)` 的**有界重试**（占用类错误才重试）。

    Args:
        tmp: 源（同目录临时文件——必须与目标同文件系统）
        path: 目标
        attempts: 最多尝试次数
        delay: 首次退避秒数（第 i 次退避 `delay * (i + 1)`）

    Raises:
        OSError: 非占用类错误**立即抛**；占用类错误重试耗尽后**原样抛**
    """
    last: OSError | None = None
    for i in range(max(1, int(attempts))):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            if not isinstance(exc, PermissionError) and \
                    getattr(exc, "winerror", None) not in _TRANSIENT_WINERRORS:
                raise
            last = exc
            time.sleep(delay * (i + 1))
    if last is not None:
        raise last


__all__ = ["REPLACE_ATTEMPTS", "REPLACE_DELAY", "replace_with_retry"]
