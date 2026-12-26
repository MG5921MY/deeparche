"""工具状态存储策略（**工具自持** —— 完整落盘策略，供同层工具共享）。

路线依据（为什么在这里而不是内核）
----------------------------------
- `ROADMAP.md:97`「不做项」明列"向量搜索进内核（**属工具**）" ⇒ **属工具的能力不进内核**：
  **落盘 / 信封 / key 语义**全部在本文件实现；内核只给协议（`core/state.py::StateStore`）。
- 本文件是"**工具自持的存储策略**"；`product/tools/` 下的工具（含外部开发者写的工具）
  **同层共享**它 —— 这是**同层复用**。
- `ROADMAP.md:23`：底座零约定。**底层 API**（`ToolStateStore` /
  `session_state_dir`）的目录由调用方显式传入，本层不发现路径；**产品便利入口**
  `session_state_of(work_dir, ...)` 面向产品命令面/续跑面，按 `work_dir` 经
  `product.orch.paths.sessions_dir`（单源）解析产品 sessions 落点。不能把底层
  "显式目录"扩展成"产品工具层永不接触路径"。

相对内核协议的**全部增量**
--------------------------
1. **落盘**：目录由调用方传入；**文件名 / 序列化 / 编码 / 原子性 / 后缀全部可定制**
2. **统一信封** `{schema, updated_at, data}`：框架写外层，`data` 由工具自定义
3. **key = 工具名**：`safe_tool_key` 校验（小写 `[a-z0-9_-]`、1–64、拒路径穿越与系统保留名）
4. **会话绑定**：`<sessions_dir>/<session_id>/.state/<tool>.json`
5. **生命周期**（2026-10-13 收口）：fork **复制**（原会话保留）· 跨工作区复制随会话
   一起走 · 删除会话 ⇒ 删该目录。**实现不在本文件**——统一由
   `product/orch/session_store.py` 的**旁路产物名册**按目录整体搬运
   （`register_sidecar` 登记一次；`/sessions fork`、`/sessions copy`、删除三处零改动）。
   本文件因此只保留"**落点**"（`session_state_dir`）与"**怎么存**"。

不做（用户裁定）：**不设文件大小上限**（避免未经调研的限制导致功能异常）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable

from deeparche.core.atomic import (REPLACE_ATTEMPTS, REPLACE_DELAY,
                                   replace_with_retry)
from deeparche.core.state import StateStore  # noqa: F401  （实现内核协议）

__all__ = [
    "STATE_DIR_NAME", "KEY_MAX_LEN", "StateStoreError", "safe_tool_key",
    "ToolStateStore", "session_state_dir", "session_tool_state",
    "session_state_getter", "session_state_of", "register_tool_state",
    "get_tool_state",
]

#: 会话内状态目录名（`<sessions_dir>/<sid>/.state/`）
STATE_DIR_NAME = ".state"
KEY_MAX_LEN = 64

_KEY_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_RESERVED = frozenset(
    ["con", "prn", "aux", "nul"]
    + [f"com{i}" for i in range(1, 10)]
    + [f"lpt{i}" for i in range(1, 10)]
)


class StateStoreError(Exception):
    """状态存储错误（**可见**——调用方自行决定展示或降级）。"""


def safe_tool_key(name: str) -> str:
    """校验并规范化 key（**唯一校验处**：工具名 / 子键 → 文件名）。

    规则：转小写；**允许 `.` 分段**（子键形态 `<key>.<sub>`），**每一段**必须匹配
    `[a-z0-9_-]{1,64}`；不得是 Windows 保留名；总长 ≤ 200。

    **分段校验天然拒绝路径穿越**：`..` 会切出空段、段内含 `/` 或 `\\` 即不匹配
    ⇒ 无需额外的穿越特判。

    Raises:
        ValueError: 非法（**可见拒绝**，不静默改写——静默改写会让两个 key 撞同一文件）。
    """
    raw = str(name or "")
    key = raw.strip().lower()
    if not key:
        raise ValueError("状态 key 不能为空")
    for part in key.split("."):
        if not _KEY_RE.match(part):
            raise ValueError(
                f"非法状态 key {raw!r}：每段只允许小写字母/数字/下划线/连字符"
                f"（长度 1–{KEY_MAX_LEN}；可用 `.` 分隔子键）——不得含路径分隔符或空段")
        if part in _RESERVED:
            raise ValueError(f"非法状态 key {raw!r}：与系统保留名冲突（{part.upper()}）")
    if len(key) > 200:
        raise ValueError(f"非法状态 key {raw!r}：过长（> 200）")
    return key


def _json_encode(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")


def _json_decode(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"))


#: 视为"瞬时占用"的 Windows 错误码（与写侧 `core.atomic` 同源判定）。
_TRANSIENT_READ_WINERRORS = (5, 32)


def _is_transient_read_error(exc: OSError) -> bool:
    """占用类错误判定（`PermissionError` 或 winerror 5/32）。"""
    return (isinstance(exc, PermissionError)
            or getattr(exc, "winerror", None) in _TRANSIENT_READ_WINERRORS)


def _read_bytes_with_retry(path: Path) -> bytes:
    """只读 `path.read_bytes()`：占用类错误有界重试（与写侧 replace 同源）。

    Windows 原子替换并发下，读取可能瞬时撞上 `PermissionError`
    （`[WinError 5]`/`[WinError 32]`）：只对占用类错误按
    `REPLACE_ATTEMPTS`/`REPLACE_DELAY` 线性退避重试；非占用类错误立即抛；
    耗尽后**原样抛**（不吞错、不把错误当缺失）。
    """
    last: OSError | None = None
    for i in range(max(1, int(REPLACE_ATTEMPTS))):
        try:
            return path.read_bytes()
        except OSError as exc:
            if not _is_transient_read_error(exc):
                raise
            last = exc
            time.sleep(REPLACE_DELAY * (i + 1))
    if last is None:                                            # pragma: no cover
        raise RuntimeError("读取重试未执行（REPLACE_ATTEMPTS 非法）")
    raise last


class ToolStateStore:
    """工具状态存储（落盘 + 信封 + key 校验）——实现 `core.state.StateStore`。

    **一切"怎么落"都由构造参数决定**；本类不解释 key 的业务语义（key 由调用方给）。

    用法::

        store = ToolStateStore(some_dir, tool="todo")
        store.write("todo", {"tasks": {...}})     # 自动加信封
        store.read("todo")                        # ⇒ {"tasks": {...}}（只给 data）
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        tool: str,
        filename_of: Callable[[str], str] | None = None,
        encode: Callable[[Any], bytes] | None = None,
        decode: Callable[[bytes], Any] | None = None,
        normalize_key: Callable[[str], str] | None = None,
        atomic: bool = True,
        suffix: str = ".json",
        mkdir: bool = True,
    ) -> None:
        """
        Args:
            root: 状态目录（**调用方传入**——本层不发现任何路径）
            tool: 工具名（信封 `schema` = `<tool>/v1`；也是 key 的推荐值）
            filename_of: 文件名策略（缺省 `<key><suffix>`）——可自定义（hash 分片/分层）
            encode / decode: 序列化（缺省 JSON/UTF-8）——可换格式
            normalize_key: key 规则（缺省 `safe_tool_key`）——只保留"安全底线"在框架侧
            atomic: 原子写（缺省开；日志式追加场景可关）
            suffix: 文件后缀（缺省 `.json`）
            mkdir: 目录不存在时自建
        """
        self.root = Path(root)
        self.tool = str(tool or "").strip().lower()
        if not self.tool:
            raise ValueError("ToolStateStore 需要 tool（工具名）")
        self._filename_of = filename_of or (lambda key: f"{key}{suffix}")
        self._encode = encode or _json_encode
        self._decode = decode or _json_decode
        self._normalize = normalize_key or safe_tool_key
        self._atomic = bool(atomic)
        self._mkdir = bool(mkdir)
        self._suffix = str(suffix)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ---- 路径 ----

    def path_for(self, key: str) -> Path:
        """`key` 对应文件路径（**经 key 规则校验**；支持 `<key>.<sub>` 子键）。"""
        return self.root / self._filename_of(self._normalize(key))

    # ---- 协议实现（core.state.StateStore）----

    def read(self, key: str) -> Any | None:
        """读 `key` 的 **data**（不含信封）；文件不存在 ⇒ `None`（正常路径）。

        Raises:
            StateStoreError: 文件存在但无法解析/缺信封（**可见失败**，不装作没数据）。
        """
        path = self.path_for(key)
        if not path.is_file():
            return None
        try:
            body = _read_bytes_with_retry(path)
        except FileNotFoundError:
            return None
        try:
            raw = self._decode(body)
        except Exception as exc:                                    # noqa: BLE001
            raise StateStoreError(f"状态文件无法解析：{path}（{exc}）") from exc
        if not isinstance(raw, dict) or "data" not in raw:
            raise StateStoreError(f"状态文件缺信封（应含 `data`）：{path}")
        return raw.get("data")

    def read_record(self, key: str) -> dict[str, Any] | None:
        """读 `key` 的**只读记录**（信封 + 文件元数据）；不存在 ⇒ `None`。

        与 `read` 共享同一落点/key 规则；额外返回 `size_bytes` 与
        `revision`（原始文件字节 sha256），供只读展示/变更检测使用。
        不改变 `read` 的既有语义。

        符号链接**不跟随**（视同不存在）：只读记录面不接受经链接指向
        `.state/` 之外的文件；`list_records` 同样跳过符号链接。

        Raises:
            StateStoreError: 文件存在但无法解析/缺信封（**可见失败**）。
        """
        path = self.path_for(key)
        if path.is_symlink() or not path.is_file():
            return None
        try:
            return self._read_record_file(path)
        except FileNotFoundError:
            return None

    def list_records(self, *, include_data: bool = True) -> list[dict[str, Any]]:
        """列顶层可见状态文件（排序；每项含 `key` + 只读记录字段）。

        只取 `root` 顶层的普通文件：跳过点开头临时文件/隐藏文件、当前
        后缀之外的文件与符号链接；文件名 stem 必须经 key 规则原样通过
        （无法安全反解的名字不列举）。损坏文件 ⇒ `StateStoreError`
        （可见失败，不静默跳过）。

        Args:
            include_data: `False` ⇒ metadata-only（不返回 `data` 字段，也不
                在结果中保留其引用）；只读展示/变更检测无需整包数据。

        Returns:
            每项 `{key, schema, updated_at, size_bytes, revision}`，默认
            `include_data=True` 时另含 `data`；默认文件名形态下 `key` 即
            状态命名空间。
        """
        if not self.root.is_dir():
            return []
        records: list[dict[str, Any]] = []
        for path in self.root.iterdir():
            if (path.name.startswith(".") or path.is_symlink()
                    or not path.is_file()):
                continue
            if self._suffix and not path.name.endswith(self._suffix):
                continue
            key = path.stem
            try:
                if self._normalize(key) != key:
                    continue
            except Exception:                                    # noqa: BLE001
                continue
            try:
                record = self._read_record_file(
                    path, include_data=include_data)
            except FileNotFoundError:
                continue
            record["key"] = key
            records.append(record)
        records.sort(key=lambda row: str(row["key"]))
        return records

    def write(self, key: str, data: Any) -> Path:
        """写 `key`（原子写 + 自动打信封 `schema` / `updated_at`）。"""
        path = self.path_for(key)
        envelope = {"schema": f"{self.tool}/v1", "updated_at": time.time(), "data": data}
        body = self._encode(envelope)
        with self._lock_for(path.name):
            if self._mkdir:
                self.root.mkdir(parents=True, exist_ok=True)
            if not self._atomic:
                path.write_bytes(body)
                return path
            # 原子写：同目录临时文件 + replace（临时文件**显式 dir=**——落点不靠 gettempdir）
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                       dir=str(self.root))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(body)
                replace_with_retry(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return path

    def delete(self, key: str) -> bool:
        """删 `key`（不存在 ⇒ False）。"""
        try:
            self.path_for(key).unlink()
            return True
        except FileNotFoundError:
            return False

    def keys(self) -> list[str]:
        """该目录已有的 key（排序）。

        取值 = 文件名的 **stem**（去掉最后一级后缀）⇒ 默认文件名形态下即 key 本身
        （含子键 `a.b`）；若自定义了 `filename_of`（如加前缀），此处返回的是文件名
        形态而非原 key（**约定**：`keys()` 用于列举/清理，不做反解）。
        """
        if not self.root.is_dir():
            return []
        return sorted(path.stem for path in self.root.glob("*")
                      if path.is_file() and not path.name.startswith("."))

    # ---- 内部 ----

    def _read_record_file(
        self, path: Path, *, include_data: bool = True
    ) -> dict[str, Any]:
        raw = _read_bytes_with_retry(path)
        try:
            envelope = self._decode(raw)
        except Exception as exc:                                    # noqa: BLE001
            raise StateStoreError(f"状态文件无法解析：{path}（{exc}）") from exc
        if not isinstance(envelope, dict) or "data" not in envelope:
            raise StateStoreError(f"状态文件缺信封（应含 `data`）：{path}")
        schema = envelope.get("schema")
        updated_at = envelope.get("updated_at")
        if not isinstance(schema, str) or not schema:
            raise StateStoreError(f"状态文件缺信封 schema：{path}")
        if isinstance(updated_at, bool) or not isinstance(
                updated_at, (int, float)):
            raise StateStoreError(f"状态文件信封 updated_at 非法：{path}")
        record: dict[str, Any] = {
            "schema": schema,
            "updated_at": float(updated_at),
            "size_bytes": len(raw),
            "revision": hashlib.sha256(raw).hexdigest(),
        }
        if include_data:
            record["data"] = envelope.get("data")
        return record

    def _lock_for(self, name: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._locks[name] = lock
            return lock


# ---- 会话绑定（`<sessions_dir>/<sid>/.state/`）----
#
# 生命周期（fork 复制 / 跨工作区复制 / 删除清理）**不在这里**——由
# `product/orch/session_store.py` 的旁路产物名册按**目录**整体搬运：
# 本文件负责"落点单源"（`session_state_dir`），名册负责"何时搬、搬到哪"。
# 此前这里有过 `fork_session_state` / `drop_session_state`（单一家族硬编码），
# 已删除——同一能力只允许一条实现路径（单源原则闸门）。

def session_state_dir(sessions_dir: str | os.PathLike[str], session_id: str) -> Path:
    """会话内状态目录 `<sessions_dir>/<session_id>/.state`（**落点单源**）。

    `session_id` 经 `safe_tool_key` 校验（会话 id 来自外部输入 ⇒ 防路径穿越）；
    保留校验后的原始大小写，确保与 `<sessions_dir>/<sid>` 目录同名。
    """
    raw = str(session_id or "").strip()
    safe_tool_key(raw)
    return Path(sessions_dir) / raw / STATE_DIR_NAME


def session_tool_state(sessions_dir: str | os.PathLike[str], session_id: str, *,
                       tool: str, **kwargs: Any) -> ToolStateStore:
    """某会话下某工具的状态存储（`ToolStateStore` 的会话绑定配置）。"""
    return ToolStateStore(session_state_dir(sessions_dir, session_id), tool=tool, **kwargs)


def session_state_getter(sessions_dir: str | os.PathLike[str],
                         session_id_getter: Any, *, tool: str,
                         **kwargs: Any) -> Callable[[], ToolStateStore | None]:
    """**延迟绑定**取值器：`() -> ToolStateStore | None`（供装配期注入工具面）。

    为什么延迟绑定：工具在**装配期**注册，而"当前会话 id"要到**运行期**才有，
    且会中途变化（`/new`、`/sessions fork`）⇒ 每次调用重新取。

    会话 id 未就绪（`None`/空）或取值异常 ⇒ 返回 `None` ⇒ 工具侧退回内存
    （**默认不落盘**，不阻断工具可用）。
    """
    def _get() -> ToolStateStore | None:
        try:
            sid = session_id_getter() if callable(session_id_getter) else session_id_getter
        except Exception:                                        # noqa: BLE001
            return None
        if not sid:
            return None
        return session_tool_state(sessions_dir, str(sid), tool=tool, **kwargs)

    return _get


# ---- 工具状态取值器（装配期登记、运行期取——供**不便传参**的工具面复用）----
#
# 为什么需要：`builtin` 工具可经注册函数参数注入（如 todo 的 `state_getter`）；
# 但 **packs 的命令/工具由 pack 自己的 `register(registry, *, work_dir)` 注册**，
# 其契约里没有注入位 ⇒ 只能"装配方登记、pack 侧取"。
#
# **按注册表实例绑定**（2026-10-13 修 F4——此前是**进程级** `_GETTERS`，键只有工具名）：
# 进程级 ⇒ 同进程内第二个 runtime/工作区注册后**覆盖**第一个 ⇒ goal 状态串台
# （与 `product/api/runtime.py` 自述"同一进程可有多个 runtime ⇒ 不能用进程级全局"
# 自相矛盾；实测探针：注册 B 后 A 的 goal 读写落到 B 的会话目录）。
# 现挂在**该注册表对象**上（`WeakKeyDictionary`——注册表被回收即随之消失，零泄漏）：
# 每个注册表 = 每个 agent 实例的工具面 ⇒ 各自持有自己的取值器（子代理实例经
# `SubAgentDeps.child_tools_assembler` 装配自己的注册表时登记自己的取值器）。

_GETTERS: "weakref.WeakKeyDictionary[Any, dict[str, Callable[[], ToolStateStore | None]]]" = (
    weakref.WeakKeyDictionary())


def register_tool_state(registry: Any, tool: str,
                        getter: Callable[[], "ToolStateStore | None"]) -> None:
    """把 `tool` 的状态取值器登记到**该注册表**（装配期调用；同名覆盖）。"""
    key = str(tool or "").strip().lower()
    if registry is None or not key:
        return
    target = getattr(registry, "_registry", registry)
    _GETTERS.setdefault(target, {})[key] = getter


def get_tool_state(registry: Any, tool: str) -> "ToolStateStore | None":
    """从**该注册表**取 `tool` 的状态存储（运行期调用）。

    未登记 / 未就绪 / 取值异常 ⇒ `None`（工具侧退回内存＝默认不落盘）。
    """
    if registry is None:
        return None
    target = getattr(registry, "_registry", registry)
    getter = (_GETTERS.get(target) or {}).get(str(tool or "").strip().lower())
    if getter is None:
        return None
    try:
        return getter()
    except Exception:                                            # noqa: BLE001
        return None


def session_state_of(work_dir: str | os.PathLike[str], session_id: str, *,
                     tool: str, **kwargs: Any) -> "ToolStateStore | None":
    """按**显式会话 id** 取状态存储（命令面 / 续跑面用）。

    为什么这两面不走注册表取值器：它们**本来就知道"当前会话是谁"**
    （命令面 `ctx.current_session_id`、续跑面由调用方传入）⇒ 直接给 id 更简单，
    且落点仍与工具面**同一单源**（`session_tool_state` → `session_state_dir`）。
    会话 id 为空 ⇒ `None`（调用方退回内存＝默认不落盘）。
    """
    from deeparche.product.orch import paths

    sid = str(session_id or "").strip()
    if not sid:
        return None
    return session_tool_state(paths.sessions_dir(work_dir), sid, tool=tool, **kwargs)
