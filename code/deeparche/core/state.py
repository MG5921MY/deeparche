"""状态存储**协议**（内核——纯抽象：零约定、零 I/O）。

定位（为什么内核只给这一层）
----------------------------
`ROADMAP.md:71`：内核 = "内核六件事 + 权限/媒体等**契约**；沙箱为执行后端" ⇒ 内核给
**契约**是既定职责。本模块提供的正是**接口**：把某个 key 的状态 读/写/删/列举；
**怎么存**（内存 / 文件 / 远端）由实现方决定。

为什么**不**在这里实现落盘（边界）
---------------------------------
- `ROADMAP.md:97`「不做项」明列"**向量搜索进内核（属工具）**"⇒ **属工具的能力不进内核**；
  落盘、信封、key 语义属**工具自持**的存储策略（实现见 `product/tools/_state.py`）；
- `ROADMAP.md:23`：底座**零约定**（不出现产品目录 / 产品配置 / 产品流程）⇒ 内核不得
  携带目录布局、文件格式、key 规则。

默认实现
--------
`InMemoryStateStore`（进程内 dict，**零 I/O**）——承载"**默认不落盘**"的底座语义：
需要持久化的产品在装配期**注入**落盘实现（依赖倒置）；`builtin` 工具因此既能依赖本协议，
又不必依赖产品层的实现。

分层：`core`（仅标准库）。
"""

from __future__ import annotations

import threading
from typing import Any, Protocol, runtime_checkable

__all__ = ["StateStore", "InMemoryStateStore"]


@runtime_checkable
class StateStore(Protocol):
    """状态存储**契约**（4 个操作）。

    实现方自己决定"存哪、怎么存、key 什么语义、要不要信封"——本协议**不做任何约定**。

    - `read(key)`：不存在 ⇒ `None`（**正常路径**，不是错误——默认不落盘时首读必然为空）
    - `write(key, data)`：覆盖写
    - `delete(key)`：删；不存在 ⇒ `False`
    - `keys()`：已有的 key（顺序由实现方定）
    """

    def read(self, key: str) -> Any | None:
        """读 `key` 的状态；不存在 ⇒ `None`。"""
        ...

    def write(self, key: str, data: Any) -> None:
        """写 `key` 的状态（覆盖）。"""
        ...

    def delete(self, key: str) -> bool:
        """删 `key`；原本不存在 ⇒ `False`。"""
        ...

    def keys(self) -> list[str]:
        """已有的 key 列表。"""
        ...


class InMemoryStateStore:
    """内存实现（**默认**——零 I/O、零约定）。

    进程内有效：进程退出即失（这正是"默认不落盘"的语义）。需要跨会话/跨进程存活时，
    由装配方注入落盘实现（如 `product/tools/_state.py` 的策略）。

    线程安全：内部加锁（工具可能在 `execute_parallel` 的线程池里被调用）。
    """

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._lock = threading.Lock()

    def read(self, key: str) -> Any | None:
        with self._lock:
            return self._data.get(str(key))

    def write(self, key: str, data: Any) -> None:
        with self._lock:
            self._data[str(key)] = data

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._data.pop(str(key), None) is not None

    def keys(self) -> list[str]:
        with self._lock:
            return sorted(self._data)
