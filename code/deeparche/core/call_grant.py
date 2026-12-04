"""运行期工具调用授权（M1.3a 2026-10-23）。

职责：给**每一次**工具调用一个不可复用、可撤销的运行期 grant。
- 不持久化、不写 events/ledger；重启后所有旧 grant 无效（fail-closed）；
- `generation` 单调递增，revoked generation 永不复用（防 ABA）；
- `args_hash` 绑定本次调用的工具名 + canonical 参数；
- 取消先 `revoke_all`，资源终止仍走既有 `_cancel_active`/Popen 路径。

边界：这是**协作式结果栅栏**，不是硬终止。工具若不检查 `check()` /
`ensure_active()`，取消只能丢弃迟到结果，不能撤销已发生副作用；
硬终止/进程执行介质属 M1.3b/P6。
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, field

ISSUED = "issued"
REVOKED = "revoked"
SETTLED = "settled"


class CallGrantError(RuntimeError):
    """grant 已撤销/已结算/不属于当前 registry。"""


def canonical_args_hash(tool_name: str, arguments: dict | None) -> str:
    payload = json.dumps({"tool": str(tool_name or ""),
                          "args": arguments or {}},
                         sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class CallGrant:
    """一次工具调用的运行期 grant（不可复用、不可持久化）。"""

    call_uid: str
    tool_name: str
    args_hash: str
    generation: int
    registry_id: str
    state: str = ISSUED
    reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock,
                                  repr=False, compare=False)

    @property
    def active(self) -> bool:
        with self._lock:
            return self.state == ISSUED

    def ensure_active(self) -> None:
        with self._lock:
            if self.state == REVOKED:
                raise CallGrantError(
                    f"工具调用已取消（{self.reason or 'revoked'}）："
                    f"{self.tool_name}")
            if self.state != ISSUED:
                raise CallGrantError(
                    f"工具调用已结算，不可复用：{self.tool_name}")

    def check(self) -> bool:
        """协作式检查：active 返回 True；撤销/结算返回 False（不抛）。"""
        with self._lock:
            return self.state == ISSUED

    def revoke(self, reason: str = "cancelled") -> bool:
        """撤销（幂等）；已结算/已撤销不复活。返回是否发生状态迁移。"""
        with self._lock:
            if self.state != ISSUED:
                return False
            self.state = REVOKED
            self.reason = str(reason or "cancelled")
            return True

    def settle(self) -> bool:
        """结果被接受后终态；已撤销不覆盖。"""
        with self._lock:
            if self.state != ISSUED:
                return False
            self.state = SETTLED
            return True


class CallGrantRegistry:
    """scope 拥有的 grant 注册表（线程安全；无全局单例/无持久化）。"""

    def __init__(self, *, registry_id: str | None = None) -> None:
        self.registry_id = registry_id or f"grants-{uuid.uuid4().hex[:12]}"
        self._lock = threading.RLock()
        self._next = 0
        self._grants: dict[str, CallGrant] = {}
        self._accepting = True
        self._closed = False
        self.turn_epoch = 0

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting and not self._closed

    def begin_turn(self) -> int:
        """开始新回合：恢复接受态（已 close 的 registry 永不复活）。"""
        with self._lock:
            if self._closed:
                raise CallGrantError("grant registry 已关闭")
            self._accepting = True
            self.turn_epoch += 1
            return self.turn_epoch

    def issue(self, tool_name: str, arguments: dict | None = None) -> CallGrant:
        with self._lock:
            if self._closed:
                raise CallGrantError("grant registry 已关闭，拒绝签发")
            if not self._accepting:
                raise CallGrantError("本回合已取消，拒绝签发新 grant")
            self._next += 1
            generation = self._next
            uid = f"{self.registry_id}:{generation}"
            grant = CallGrant(
                call_uid=uid, tool_name=str(tool_name or ""),
                args_hash=canonical_args_hash(tool_name, arguments),
                generation=generation, registry_id=self.registry_id)
            self._grants[uid] = grant
            return grant

    def validate(self, grant: CallGrant | None) -> bool:
        """grant 属于本 registry 且仍 active。重启/重建后旧 grant 无效。"""
        if grant is None or grant.registry_id != self.registry_id:
            return False
        with self._lock:
            if self._grants.get(grant.call_uid) is not grant:
                return False
        return grant.active

    def revoke_all(self, reason: str = "cancelled") -> int:
        with self._lock:
            # 取消后本回合不再签发；下一次 begin_turn 才恢复。
            self._accepting = False
            grants = list(self._grants.values())
        return sum(1 for g in grants if g.revoke(reason))

    def close(self) -> None:
        """永久关闭（scope close）：撤销 active；begin_turn/issue 均失败。"""
        with self._lock:
            self._closed = True
            self._accepting = False
            grants = list(self._grants.values())
        for g in grants:
            g.revoke("closed")

    def active(self) -> list[CallGrant]:
        with self._lock:
            grants = list(self._grants.values())
        return [g for g in grants if g.active]

    def settle(self, grant: CallGrant) -> bool:
        if not self.validate(grant):
            return False
        return grant.settle()

    def __len__(self) -> int:
        return len(self._grants)


__all__ = [
    "ISSUED", "REVOKED", "SETTLED", "CallGrant", "CallGrantError",
    "CallGrantRegistry", "canonical_args_hash",
]
