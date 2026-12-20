"""Harness 只读 State Access（R2：read/list/watch）。

本模块是**产品层只读 facade**，读的是工具自持的 `会话 .state/` 落盘状态：

    <sessions_dir>/<session_id>/.state/<namespace>.json

边界（PLAN-000469 / OUT-000787 / OUT-000788）：

- 落点、信封、key 校验复用 `product.tools._state` 单源；本模块不新增
  第二套状态实现，不改 `.state` 文件格式，不迁移旧数据；
- 不解释 todo/goal 等业务字段，不写 event/model 通知，不打开 runtime /
  writer lease；watch 也不自动推送 WebUI（只给只读变更迭代器）；
- 会话只接受 `SessionReadHandle`（首选）或 `SessionRef`，且必须经既有
  session catalog 校验；不信任裸 session_id；live handle 复用
  `HarnessService._resolve_live_read`（closed/伪造/attachment/observer/
  generation 校验），durable handle 复用 `_check_read_only_layer_a`；
  `SessionRef` 带非零 generation 时还须与已知 runtime generation 一致；
- watch 订阅把创建时的 handle/ref 生命周期带入每 tick 校验：live handle
  验证 handle/attachment/observer/generation，durable/SessionRef 验证
  session 仍存在；失效只 fail 该订阅并停止，不自动 rebind 到新路径/新
  generation，兄弟订阅/会话继续；
- 只读：没有通用 write/delete。工具的写语义仍归工具自己；
- list/watch 只给元数据（`data=None`），read 才返回完整 data。

错误码：session 不存在 ⇒ `session_not_found`；state 文件不存在 ⇒
`state_not_found`；文件损坏/非信封 ⇒ `state_corrupt`；参数非法 ⇒
`invalid_argument`。错误消息/`details` 不回传文件系统路径。
"""

from __future__ import annotations

import os
import weakref
from collections.abc import Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

from deeparche.product.api.display import SessionNotOpen, StaleGeneration
from deeparche.product.harness.contracts import (
    HarnessError,
    SessionReadHandle,
    SessionRef,
)
from deeparche.product.harness.state_watch import (
    StateWatch,
    StateWatchHub,
    get_default_state_watch_hub,
)
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.tools._state import (
    StateStoreError,
    ToolStateStore,
    safe_tool_key,
    session_state_dir,
)

if TYPE_CHECKING:
    from deeparche.product.harness.service import HarnessService

__all__ = ["StateAccessService", "StateNamespacePage", "StateRecord"]


@dataclass(frozen=True)
class StateRecord:
    """单个状态命名空间的只读记录（信封 + 文件元数据）。

    `data` 是工具自定义的 JSON 数据；`read` 完整返回，`list` 为
    `data=None`（只给元数据，避免大状态反复整包传输）。
    `revision` 是原始文件字节的 sha256（变更检测/去重坐标）。
    """

    namespace: str
    schema: str = ""
    updated_at: float = 0.0
    data: Any = None
    size_bytes: int = 0
    revision: str = ""


@dataclass(frozen=True)
class StateNamespacePage:
    """会话 `.state/` 顶层可见命名空间页（metadata-only）。

    `namespaces` 按 namespace 升序；只含普通、可见、当前后缀的 JSON，
    不含点开头临时文件、子目录或非法 key。
    """

    session_ref: SessionRef
    namespaces: tuple[StateRecord, ...] = ()


class StateAccessService:
    """只读 State Access facade（由 `HarnessService.state` 持有）。

    与 `service.session.state` 的区别：后者是**会话运行态/索引投影**
    （SessionState），本服务读的是**工具持久化的 `.state/` 数据**。
    """

    def __init__(
        self,
        service: "HarnessService",
        *,
        error_scope: Callable[[], AbstractContextManager] | None = None,
        hub: StateWatchHub | None = None,
    ) -> None:
        self._service = service
        self._error_scope = error_scope
        # None = 进程级默认 Hub（多个 HarnessService 共享同一轮询线程）。
        self._hub = hub

    def _scope(self) -> AbstractContextManager:
        return self._error_scope() if self._error_scope else nullcontext()

    def _watch_hub(self) -> StateWatchHub:
        return self._hub if self._hub is not None else get_default_state_watch_hub()

    # ---- 公共只读面 ----

    def list(
        self, session_ref: SessionReadHandle | SessionRef
    ) -> StateNamespacePage:
        """列会话 `.state/` 顶层可见命名空间（不读 data、不开 runtime）。

        Raises:
            HarnessError: `session_not_found` / `state_corrupt` /
                `invalid_argument`；live handle 失效沿用既有
                `read_only_live_unavailable` / `stale_generation` /
                `attachment_not_found` / `permission_denied`。
        """
        with self._scope():
            ref = self._validated_ref(session_ref, "state.list")
            store = self._store(ref.work_dir, ref.session_id)
            try:
                rows = store.list_records(include_data=False)
            except StateStoreError as exc:
                raise _corrupt(ref.session_id, "") from exc
            return StateNamespacePage(
                session_ref=ref,
                namespaces=tuple(
                    _record_from_row(row, include_data=False)
                    for row in rows),
            )

    def read(
        self, session_ref: SessionReadHandle | SessionRef, namespace: str
    ) -> StateRecord:
        """读单个命名空间的完整记录（含 data）。

        Raises:
            HarnessError: `session_not_found` / `state_not_found` /
                `state_corrupt` / `invalid_argument`；live handle 失效沿用
                既有 `read_only_live_unavailable` / `stale_generation` /
                `attachment_not_found` / `permission_denied`。
        """
        with self._scope():
            ref = self._validated_ref(session_ref, "state.read")
            key = safe_tool_key(namespace)
            store = self._store(ref.work_dir, ref.session_id)
            try:
                row = store.read_record(key)
            except StateStoreError as exc:
                raise _corrupt(ref.session_id, key) from exc
            if row is None:
                raise HarnessError(
                    "state_not_found",
                    f"状态不存在：{key}",
                    details={"session_id": ref.session_id, "namespace": key})
            return _record_from_row(row, include_data=True, namespace=key)

    def watch(
        self,
        session_ref: SessionReadHandle | SessionRef,
        namespaces: Iterable[str] | None = None,
        *,
        include_initial: bool = True,
    ) -> StateWatch:
        """订阅会话 `.state/` 变化（只读、无 runtime/lease、无模型事件）。

        首项为 `snapshot`（`include_initial=True`）；随后是 `updated` /
        `deleted`。事件不含完整 data；客户端按 revision 调 `read`。轮询由
        进程级共享 `StateWatchHub` 执行（一个进程一个轮询线程，每 tick 每个
        会话只 scan 一次）；`close()` 只退订。

        订阅绑定创建时的 `SessionReadHandle`/`SessionRef` 生命周期：live
        handle 的 close/generation/attachment/observer 失效，或会话删除/
        移动，只让该订阅在下一次轮询收到 `HarnessError` 并停止；不自动
        rebind；兄弟订阅/其他会话继续。

        Args:
            session_ref: `SessionReadHandle` 或经 catalog 校验的 `SessionRef`。
            namespaces: `None` = 全部顶层命名空间；否则只订阅给定集合
                （可订阅尚未出现的 namespace，出现时发 `updated`）。
            include_initial: 是否先发一项全量 `snapshot`。

        Raises:
            HarnessError: `session_not_found` / `state_corrupt` /
                `invalid_argument`（与 list/read 同一套校验与错误码）；
                `state_watch_limit`（进程级保护线）。
        """
        with self._scope():
            if not isinstance(include_initial, bool):
                raise HarnessError(
                    "invalid_argument", "include_initial 必须是布尔值",
                    details={"method": "state.watch"})
            keys = self._watch_namespaces(namespaces)
            ref = self._validated_ref(session_ref, "state.watch")
            store = self._store(ref.work_dir, ref.session_id)
            state_dir = session_state_dir(
                sessions_dir(ref.work_dir), ref.session_id)
            session_key = os.path.normcase(
                os.path.abspath(str(state_dir)))

            def scan() -> dict[str, StateRecord]:
                try:
                    rows = store.list_records(include_data=False)
                except StateStoreError as exc:
                    raise _corrupt(ref.session_id, "") from exc
                return {
                    str(row["key"]): _record_from_row(
                        row, include_data=False)
                    for row in rows}

            watch = self._watch_hub().subscribe(
                scan,
                session_key=session_key,
                session_ref=ref,
                namespaces=keys,
                include_initial=include_initial,
                validity_check=_make_watch_validity_check(
                    self, session_ref),
            )
        return watch

    # ---- 内部 ----

    @staticmethod
    def _watch_namespaces(
        namespaces: Iterable[str] | None,
    ) -> tuple[str, ...] | None:
        """校验/规范化 watch 的 namespace 集合（None = 全部）。"""
        if namespaces is None:
            return None
        if isinstance(namespaces, (str, bytes)) or not isinstance(
                namespaces, Iterable):
            raise HarnessError(
                "invalid_argument",
                "namespaces 必须是状态命名空间的可迭代集合（None 表示全部）",
                details={"method": "state.watch"})
        keys: set[str] = set()
        for name in namespaces:
            try:
                keys.add(safe_tool_key(name))
            except (TypeError, ValueError) as exc:
                raise HarnessError(
                    "invalid_argument", str(exc),
                    details={"method": "state.watch"}) from exc
        return tuple(sorted(keys))

    def _store(self, root: str, sid: str) -> ToolStateStore:
        """会话 state 只读视图（mkdir=False：读路径不创建目录）。"""
        return ToolStateStore(
            session_state_dir(sessions_dir(root), sid),
            tool="state", mkdir=False)

    def _validated_ref(
        self, session_ref: SessionReadHandle | SessionRef, method: str
    ) -> SessionRef:
        """list/read/watch 统一只读引用验证（不打开 runtime/lease）。

        - live `SessionReadHandle` -> `HarnessService._resolve_live_read`
          （注册表/attachment 存在、observer 角色、runtime generation）；
        - durable `SessionReadHandle` -> `_check_read_only_layer_a` + catalog；
        - `SessionRef` -> catalog；携带非零 generation 且与已知 runtime
          generation 不一致 -> `stale_generation`；
        - 错误 details 统一带 `method`（沿用既有错误码，不新造兼容层）。
        """
        try:
            if (isinstance(session_ref, SessionReadHandle)
                    and self._service._read_handle_claims_live(session_ref)):
                runtime, _attachment = self._service._resolve_live_read(
                    session_ref, method)
                runtime_ref = getattr(runtime, "session_ref", None)
                if not isinstance(runtime_ref, SessionRef):
                    raise HarnessError(
                        "internal_error", "runtime 缺少 session_ref")
                root = self._service._canonical_work_dir(
                    runtime_ref.work_dir, required=True)
                return SessionRef(
                    root, self._sid(runtime_ref.session_id),
                    int(runtime_ref.generation or 0))
            if isinstance(session_ref, SessionReadHandle):
                self._service._check_read_only_layer_a(session_ref, method)
            root, sid, generation = self._ref_parts(session_ref)
            if generation and not isinstance(session_ref, SessionReadHandle):
                self._check_known_generation(root, sid, generation)
            detail = self._service.session.get(
                SessionRef(root, sid, generation))
            return SessionRef(
                str(detail.session_ref.work_dir),
                str(detail.session_ref.session_id),
                int(detail.session_ref.generation or 0))
        except HarnessError as exc:
            if exc.details.get("method") == method:
                raise
            details = dict(exc.details)
            details["method"] = method
            raise HarnessError(exc.code, exc.message, details=details) from exc

    def _validate_watch_ref(
        self, session_ref: SessionReadHandle | SessionRef, method: str
    ) -> SessionRef:
        """watch 生命周期校验：复用 `_validated_ref`，并保证会话仍存在。

        live 分支的 `_validated_ref` 只验证 runtime/handle/attachment/
        observer/generation；这里额外验证 catalog 会话仍存在，使 session
        删除/移动 fail-visible（不静默空扫）。durable handle 与 SessionRef
        已由 `_validated_ref` 完成 mode/live + catalog 校验。
        """
        ref = self._validated_ref(session_ref, method)
        if (isinstance(session_ref, SessionReadHandle)
                and self._service._read_handle_claims_live(session_ref)):
            self._require_session_exists(ref, method)
        return ref

    def _require_session_exists(self, ref: SessionRef, method: str) -> None:
        """catalog 会话存在性校验（错误 details 带 method）。"""
        try:
            self._service.session.get(ref)
        except HarnessError as exc:
            if exc.details.get("method") == method:
                raise
            details = dict(exc.details)
            details["method"] = method
            raise HarnessError(exc.code, exc.message, details=details) from exc

    def _check_known_generation(
            self, root: str, sid: str, generation: int) -> None:
        """`SessionRef` 非零 generation 与已打开 runtime 的当前代校验。"""
        try:
            self._service._host.get(SessionRef(root, sid, generation))
        except SessionNotOpen:
            return
        except StaleGeneration as exc:
            raise HarnessError(
                "stale_generation",
                f"会话 generation 已失效：{sid!r}") from exc

    def _ref_parts(
        self, session_ref: SessionReadHandle | SessionRef
    ) -> tuple[str, str, int]:
        """提取并做**结构/key**校验；会话存在性由既有 catalog 校验。"""
        if isinstance(session_ref, SessionReadHandle):
            ref = session_ref.session_ref
        elif isinstance(session_ref, SessionRef):
            ref = session_ref
        else:
            raise HarnessError(
                "invalid_argument",
                "需要 SessionReadHandle 或 SessionRef，"
                f"收到 {type(session_ref).__name__}")
        if not isinstance(ref, SessionRef):
            raise HarnessError(
                "invalid_argument",
                "SessionReadHandle.session_ref 必须是 SessionRef")
        root = self._service._canonical_work_dir(ref.work_dir, required=True)
        return root, self._sid(ref.session_id), int(ref.generation or 0)

    @staticmethod
    def _sid(value: Any) -> str:
        """session_id 结构/key 校验（不信任裸 id）。"""
        sid = str(value or "").strip()
        if not sid:
            raise HarnessError("invalid_argument", "session_id 不能为空")
        try:
            safe_tool_key(sid)
        except ValueError as exc:
            raise HarnessError("invalid_argument", str(exc)) from exc
        return sid


def _make_watch_validity_check(
    access: StateAccessService,
    session_ref: SessionReadHandle | SessionRef,
) -> Callable[[], None]:
    """构造 per-subscription watch 生命周期校验回调（弱引用 service）。

    Hub/订阅不得强引用 `StateAccessService`（否则 HarnessService 无法被
    回收）；回调每次 tick 经弱引用取回 access 并复用同一验证逻辑。
    """
    access_ref = weakref.ref(access)
    method = "state.watch"

    def validate() -> None:
        current = access_ref()
        if current is None:
            raise HarnessError(
                "read_only_live_unavailable",
                "State Access 服务已不可用",
                details={"method": method})
        with current._scope():
            current._validate_watch_ref(session_ref, method)

    return validate


def _corrupt(sid: str, namespace: str) -> HarnessError:
    """损坏错误（**不携带文件系统路径**——底层异常只作 cause）。"""
    details = {"session_id": sid}
    if namespace:
        details["namespace"] = namespace
        message = f"状态文件损坏：{namespace}"
    else:
        message = "状态目录包含损坏文件"
    return HarnessError(
        "state_corrupt", message, details=details)


def _record_from_row(
    row: dict[str, Any], *,
    include_data: bool,
    namespace: str | None = None,
) -> StateRecord:
    """`ToolStateStore` 记录行 → 稳定 DTO（不暴露落盘路径）。"""
    name = str(row.get("key", "") if namespace is None else namespace)
    return StateRecord(
        namespace=name,
        schema=str(row.get("schema", "") or ""),
        updated_at=float(row.get("updated_at", 0.0) or 0.0),
        data=row.get("data") if include_data else None,
        size_bytes=int(row.get("size_bytes", 0) or 0),
        revision=str(row.get("revision", "") or ""),
    )
