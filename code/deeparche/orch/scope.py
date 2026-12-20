"""会话级所有权边界（M1.1 2026-10-23）。

`SessionScope` **不是第四内核原语**：它只回答“哪个会话拥有哪个可变运行时
对象”，把 `model_calls`、成本/亲和、子代理 manager、后台任务从装配单例/类级
状态收进显式 owner。核心仍是 Context / Loop / Tools。

父子语义：
- 一个会话一个 scope；子 scope 显式 `parent=`；
- `close()` 只关闭自己拥有的资源并级联子 scope，不关闭父/兄弟；
- 关闭后 `own/get/child` fail-fast（禁止孤儿可变状态）。
"""

from __future__ import annotations

import threading
import uuid
import warnings
from typing import Any, Callable


class ScopeClosedError(RuntimeError):
    """scope 已关闭后继续使用。"""


class SessionScope:
    """一个会话的可变状态所有权容器。"""

    def __init__(self, *, session_id: str = "", parent: "SessionScope | None" = None,
                 scope_id: str | None = None) -> None:
        self.scope_id = scope_id or f"scope-{uuid.uuid4().hex[:12]}"
        self.session_id = str(session_id or "")
        self.parent = parent
        self._resources: dict[str, Any] = {}
        self._closers: dict[str, Callable[[Any], None]] = {}
        self._children: list["SessionScope"] = []
        self._closed = False
        self._lock = threading.RLock()
        if parent is not None:
            parent._register_child(self)

    # ---- 所有权 -------------------------------------------------------
    def own(self, name: str, value: Any,
            closer: Callable[[Any], None] | None = None) -> Any:
        with self._lock:
            if self._closed:
                raise ScopeClosedError(f"scope 已关闭，不能再登记 {name!r}")
            self._resources[name] = value
            if closer is not None:
                self._closers[name] = closer
            return value

    def get(self, name: str, default: Any = None) -> Any:
        with self._lock:
            return self._resources.get(name, default)

    @property
    def call_grants(self) -> Any:
        """本 scope 的 CallGrantRegistry（M1.3a；未登记 = None）。"""
        return self.get("call_grants")

    def require(self, name: str) -> Any:
        value = self.get(name)
        if value is None:
            raise KeyError(f"scope 未拥有资源 {name!r}（scope={self.scope_id}）")
        return value

    def child(self, *, session_id: str = "",
              scope_id: str | None = None) -> "SessionScope":
        with self._lock:
            if self._closed:
                raise ScopeClosedError("父 scope 已关闭，不能再创建子 scope")
        return SessionScope(session_id=session_id, parent=self, scope_id=scope_id)

    def _register_child(self, child: "SessionScope") -> None:
        with self._lock:
            if self._closed:
                raise ScopeClosedError("父 scope 已关闭，不能挂接子 scope")
            self._children.append(child)

    # ---- 生命周期 -----------------------------------------------------
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            children = list(self._children)
            self._children.clear()
            resources = list(self._resources.items())
            closers = dict(self._closers)
            self._resources.clear()
            self._closers.clear()
        # M1.3a：关闭 scope 先撤销本 scope 的 active grants（子 scope 各自
        # 级联；不跨 scope 误撤销）。
        for _name, value in resources:
            if hasattr(value, "revoke_all"):
                try:
                    value.revoke_all("scope_closed")
                except Exception:
                    pass
            # M1.3b：lease registry 等 owner 容器也必须 close（此前只在
            # revoke_all 分支内 close，导致 CallLease 资源未收口）。
            # 显式 closer 才是该资源的关闭契约（避免对 close(subagent_id)
            # 之类的带参方法做无参试探）；无 closer 时才按通用 close()。
            if _name in closers:
                continue
            if hasattr(value, "close"):
                try:
                    value.close()
                except Exception as exc:            # noqa: BLE001
                    # 关闭失败必须可见：不得用静默 pass 掩盖连接/线程泄漏。
                    warnings.warn(
                        f"[scope] 关闭资源 {_name!r} 失败: {exc}",
                        RuntimeWarning, stacklevel=2)
        for child in children:
            try:
                child.close()
            except Exception as exc:                # noqa: BLE001
                warnings.warn(
                    f"[scope] 关闭子 scope 失败: {exc}",
                    RuntimeWarning, stacklevel=2)
        for name, value in reversed(resources):
            closer = closers.get(name)
            if closer is None:
                continue
            try:
                closer(value)
            except Exception as exc:                # noqa: BLE001
                warnings.warn(
                    f"[scope] 关闭 {name!r} 的 closer 失败: {exc}",
                    RuntimeWarning, stacklevel=2)

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> "SessionScope":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


__all__ = ["SessionScope", "ScopeClosedError"]
