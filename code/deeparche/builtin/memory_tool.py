"""memory 工具——三 scope 结构化记忆（session/project/global）。

设计（2026-12-30 PLAN-000526 / OUT-000891）
-----------------------------------------
- **scope 固定三值**：session / project / global（search 缺省 all）；read/
  save/forget 必须显式单一 scope，不跨 scope 回退；
- **backend 注入**：builtin 不认识产品路径，record backend 由装配方注入
  （产品层：session 现有 `.state/memory.json` getter；project/global
  `ToolStateStore(root, tool="memory")` + FileLock + 进程内锁 + 原子 RMW）；
  平台默认仅会话进程内内存（`InMemoryStateStore`，不落盘）；
- **动作**：search（共享 `_memory_search` BM25；单字 CJK 走子串 fallback）/
  list（显式浏览：scope/type/limit/offset 分页 + 元数据 + 有界预览）/ read /
  save / forget；
- **id**：无 id ⇒ `uuid4().hex`；有 id ⇒ 必须已存在（新条目省略 id）；
- **type**：小写自由字符串，缺省 `fact`；revision 每次 save +1；
- **forget**：硬删除；
- **不自动注入**：不写上下文、不改 system/tools schema——模型主动调用。

职责：builtin 薄封装（schema + scope 语义 + 状态校验 + 调用共享检索底座）；
不 import product 层、不拼产品路径。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any, Callable

from deeparche.builtin._memory_search import (
    ResultEntry,
    make_snippet,
    render_list_results,
    render_results,
    require_query,
    search_texts,
    snippet_truncated,
    truncation_hint,
)
from deeparche.builtin.limits import ToolLimits, resolve_limit
from deeparche.core.state import InMemoryStateStore, StateStore
from deeparche.core.tools import ToolRegistry

#: 状态 key（ToolStateStore(tool="memory") 缺省文件名 `memory.json`）
MEMORY_STATE_KEY = "memory"

#: 条目默认类型（自由字符串，不做封闭枚举）
DEFAULT_MEMORY_TYPE = "fact"

#: 合法 scope（search 额外允许缺省 all）
SCOPES = ("session", "project", "global")


class _MemoryStateError(Exception):
    """记忆状态不可读/格式非法/backend 缺失/锁失败（可见失败）。"""


class StateStoreRecordBackend:
    """把 `() -> StateStore | None` 适配为 record backend（core-only）。

    供平台默认会话内存与直接调用方/测试使用；getter 为 None / 抛异常 /
    返回 None ⇒ 进程内内存（既有默认，不阻断工具可用）。产品层
    project/global 文件后端自行实现 FileLock + 进程内锁 + ToolStateStore。
    """

    def __init__(self, state_getter: Callable[[], StateStore | None] | None = None):
        self._getter = state_getter
        self._memory = InMemoryStateStore()
        self._lock = threading.Lock()

    def _store(self) -> StateStore:
        if self._getter is not None:
            try:
                got = self._getter()
            except Exception:                                    # noqa: BLE001
                got = None
            if got is not None:
                return got
        return self._memory

    def read(self) -> Any | None:
        return self._store().read(MEMORY_STATE_KEY)

    def write(self, data: dict) -> None:
        self._store().write(MEMORY_STATE_KEY, data)

    def locked(self):
        return self._lock


def _fmt_ts(value: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))
    except (TypeError, ValueError, OSError, OverflowError):
        return str(value)


def register_memory_tool(
    registry: ToolRegistry,
    *,
    record_backends: Mapping[str, Any] | None = None,
    limits: ToolLimits | None = None,
) -> None:
    """注册 memory 工具（模型可见——三 scope 结构化记忆）。

    Args:
        registry: 目标工具注册表
        record_backends: scope → record backend 映射（backend 提供
            `read()/write(data)/locked()`）；缺 session 时使用进程内内存；
            project/global 缺失时对应 scope 操作可见报错（无回退）。
        limits: ToolLimits（None = 出厂默认；`memory_search_limit` /
            `memory_snippet_chars` / `result_budget` / `memory_footer_reserve`）
    """
    lim = limits or ToolLimits()
    backends: dict[str, Any] = dict(record_backends or {})
    if "session" not in backends:
        backends["session"] = StateStoreRecordBackend(None)

    def _require_backend(scope: str) -> Any:
        backend = backends.get(scope)
        if backend is None:
            raise _MemoryStateError(f"未配置 scope={scope} 的记忆后端")
        return backend

    def _load(scope: str) -> dict:
        """读整份 scope 状态（缺 ⇒ 空；非法 ⇒ `_MemoryStateError` 可见失败）。"""
        backend = _require_backend(scope)
        try:
            data = backend.read()
        except _MemoryStateError:
            raise
        except Exception as exc:                                 # noqa: BLE001
            raise _MemoryStateError(
                f"记忆状态读取失败（scope={scope}，{exc}）") from exc
        if data is None:
            return {"seq": 0, "entries": {}}
        if not isinstance(data, dict):
            raise _MemoryStateError(
                f"记忆状态格式非法（scope={scope}，顶层应为对象）")
        entries = data.get("entries")
        if entries is None:
            entries = {}
        if not isinstance(entries, dict):
            raise _MemoryStateError(
                f"记忆状态格式非法（scope={scope}，entries 应为对象）")
        seq = data.get("seq") or 0
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise _MemoryStateError(
                f"记忆状态格式非法（scope={scope}，seq 应为整数）")
        for key, entry in entries.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise _MemoryStateError(
                    f"记忆状态格式非法（scope={scope}，条目应为对象）")
            if str(entry.get("id") or "") != key:
                raise _MemoryStateError(
                    f"记忆状态格式非法（scope={scope}，条目 id 不一致: {key}）")
            rev = entry.get("revision")
            if isinstance(rev, bool) or not isinstance(rev, int) or rev < 1:
                raise _MemoryStateError(
                    f"记忆状态格式非法（scope={scope}，revision: {key}）")
        return copy.deepcopy({"seq": int(seq), "entries": entries})

    def _write(scope: str, backend: Any, data: dict) -> None:
        try:
            backend.write(data)
        except _MemoryStateError:
            raise
        except Exception as exc:                                 # noqa: BLE001
            raise _MemoryStateError(
                f"记忆状态写入失败（scope={scope}，{exc}）") from exc

    @contextmanager
    def _locked(scope: str, backend: Any):
        try:
            with backend.locked():
                yield
        except _MemoryStateError:
            raise
        except Exception as exc:                                 # noqa: BLE001
            raise _MemoryStateError(
                f"记忆状态写入失败（scope={scope}，{exc}）") from exc

    def _normalize_type(raw: str) -> str:
        return str(raw or "").strip().lower() or DEFAULT_MEMORY_TYPE

    def _search(targets: list[str], query: str, entry_type: str,
                limit: int | None) -> str:
        try:
            q = require_query(query)
        except ValueError as exc:
            return f"错误: {exc}（查看全部请用 action=\"list\"）"
        wanted = (_normalize_type(entry_type)
                  if str(entry_type or "").strip() else "")
        docs: dict[str, str] = {}
        meta: dict[str, tuple[str, dict]] = {}
        total_entries = 0
        for scope in targets:
            data = _load(scope)
            entries = data["entries"]
            total_entries += len(entries)
            for mid, entry in entries.items():
                if wanted and entry.get("type") != wanted:
                    continue
                key = f"{scope}:{mid}"
                docs[key] = "\n".join(str(entry.get(name) or "")
                                      for name in ("title", "description", "body"))
                meta[key] = (scope, entry)
        if total_entries == 0:
            return "（记忆为空——可用 save 添加）"
        if not docs:
            return f"（无 type={wanted} 的记忆）"
        outcome = search_texts(
            docs, q, limit=limit, default_limit=lim.memory_search_limit,
            snippet_chars=lim.memory_snippet_chars)
        if outcome.total == 0:
            return f"无匹配记忆: {q}"
        results: list[ResultEntry] = []
        for cand in outcome.candidates:
            scope, entry = meta[cand.key]
            info = (f"type={entry.get('type') or DEFAULT_MEMORY_TYPE}"
                    f" revision={entry.get('revision')}")
            title = str(entry.get("title") or "").strip()
            if title:
                info += f" title={title}"
            results.append(ResultEntry(
                scope=scope,
                locator=str(entry.get("id") or cand.key),
                score=cand.score,
                snippet=cand.snippet,
                meta=info,
                truncated=cand.truncated,
            ))
        return render_results(
            results, total=outcome.total, label="相关记忆",
            budget=lim.result_budget,
            footer_reserve=lim.memory_footer_reserve)

    def _list(targets: list[str], entry_type: str, limit: int | None,
              offset: Any) -> str:
        if (isinstance(offset, bool) or not isinstance(offset, int)
                or offset < 0):
            return f"错误: list 需要非负整数 offset（收到 {offset!r}）"
        wanted = (_normalize_type(entry_type)
                  if str(entry_type or "").strip() else "")
        items: list[tuple[str, dict]] = []
        total_entries = 0
        for scope in targets:
            data = _load(scope)
            entries = data["entries"]
            total_entries += len(entries)
            for entry in entries.values():
                if wanted and entry.get("type") != wanted:
                    continue
                items.append((scope, entry))
        if total_entries == 0:
            return "（记忆为空——可用 save 添加）"
        if not items:
            return f"（无 type={wanted} 的记忆）"

        def _updated(entry: dict) -> float:
            try:
                return float(entry.get("updated_at"))
            except (TypeError, ValueError):
                return 0.0

        items.sort(key=lambda item: (-_updated(item[1]),
                                     str(item[1].get("id") or "")))
        total = len(items)
        cap = int(resolve_limit(limit, lim.memory_search_limit))
        page = items[offset:offset + cap] if cap else items[offset:]
        if not page:
            return (f"（offset={offset} 超出记忆总数 {total} 条；当前页无条目；"
                    f"共 {total} 条记忆——已显示 0 条；has_more=false；"
                    f"next_offset=无）")
        max_chars = int(lim.memory_snippet_chars)
        blocks: list[str] = []
        for scope, entry in page:
            mid = str(entry.get("id") or "")
            body = str(entry.get("body") or "")
            preview = make_snippet(body, (), max_chars)
            truncated = snippet_truncated(body, max_chars)
            typ = entry.get("type") or DEFAULT_MEMORY_TYPE
            lines = [
                f"[scope={scope}] {mid} type={typ} "
                f"revision={entry.get('revision')}",
                f"  title: {entry.get('title') or ''}".rstrip(),
                f"  description: {entry.get('description') or ''}".rstrip(),
                f"  source: {entry.get('source') or ''}".rstrip(),
                f"  created_at: {_fmt_ts(entry.get('created_at'))} "
                f"updated_at: {_fmt_ts(entry.get('updated_at'))}",
                f"  body_preview: {preview if preview else '（空）'}",
            ]
            if truncated:
                lines.append("  " + truncation_hint(mid))
            blocks.append("\n".join(lines))
        return render_list_results(
            blocks, total=total, offset=offset, label="记忆",
            budget=lim.result_budget,
            footer_reserve=lim.memory_footer_reserve)

    def _read(scope: str, data: dict, mid: str) -> str:
        key = str(mid or "").strip()
        if not key:
            return "错误: read 需要 id 参数"
        entry = data["entries"].get(key)
        if entry is None:
            return f"错误: 记忆不存在: {key}"
        lines = [
            f"id: {key}",
            f"scope: {scope}",
            f"type: {entry.get('type') or DEFAULT_MEMORY_TYPE}",
            f"revision: {entry.get('revision')}",
            f"created_at: {_fmt_ts(entry.get('created_at'))}",
            f"updated_at: {_fmt_ts(entry.get('updated_at'))}",
            f"source: {entry.get('source') or ''}",
        ]
        title = str(entry.get("title") or "")
        description = str(entry.get("description") or "")
        if title:
            lines.append(f"title: {title}")
        if description:
            lines.append(f"description: {description}")
        lines.append("body:")
        lines.append(str(entry.get("body") or "（空）"))
        return "\n".join(lines)

    def _save_entry(scope: str, backend: Any, data: dict, mid: str,
                    entry_type: str, title: str, description: str,
                    body: str) -> str:
        key = str(mid or "").strip()
        title = str(title or "").strip()
        description = str(description or "").strip()
        body = str(body or "").strip()
        type_given = bool(str(entry_type or "").strip())
        if not key and not (title or description or body):
            return "错误: save 需要 title/description/body 至少一项"
        now = time.time()
        if not key:
            key = uuid.uuid4().hex
            data["entries"][key] = {
                "id": key,
                "revision": 1,
                "type": _normalize_type(entry_type),
                "title": title,
                "description": description,
                "body": body,
                "created_at": now,
                "updated_at": now,
                "source": "model",
            }
            data["seq"] = int(data.get("seq") or 0) + 1
            _write(scope, backend, data)
            return f"已保存记忆: {key} （revision=1）"
        entry = data["entries"].get(key)
        if entry is None:
            return f"错误: 记忆不存在: {key} （新条目请省略 id）"
        if not (title or description or body or type_given):
            return "错误: save 更新需要 type/title/description/body 至少一项"
        if title:
            entry["title"] = title
        if description:
            entry["description"] = description
        if body:
            entry["body"] = body
        if type_given:
            entry["type"] = _normalize_type(entry_type)
        entry["revision"] = int(entry.get("revision") or 0) + 1
        entry["updated_at"] = now
        _write(scope, backend, data)
        return f"已更新记忆: {key} （revision={entry['revision']}）"

    def _forget(scope: str, backend: Any, data: dict, mid: str) -> str:
        key = str(mid or "").strip()
        if not key:
            return "错误: forget 需要 id 参数"
        if key not in data["entries"]:
            return f"错误: 记忆不存在: {key}"
        del data["entries"][key]
        _write(scope, backend, data)
        return f"记忆已删除: {key}"

    def _memory(action: str = "search", scope: str = "", query: str = "",
                type: str = "", limit: int | None = None, id: str = "",
                title: str = "", description: str = "", body: str = "",
                offset: Any = 0) -> str:
        name = str(action or "search").strip().lower()
        scope_raw = str(scope or "").strip().lower()
        try:
            if name not in ("search", "list", "read", "save", "forget"):
                return (f"错误: 非法操作 {name!r}"
                        "（可用: search/list/read/save/forget）")
            if name == "search":
                if scope_raw in ("", "all"):
                    targets = [s for s in SCOPES if s in backends]
                elif scope_raw in SCOPES:
                    _require_backend(scope_raw)
                    targets = [scope_raw]
                else:
                    return (f"错误: 非法 scope {scope_raw!r}"
                            "（可用: session/project/global/all）")
                return _search(targets, query, type, limit)
            if name == "list":
                if scope_raw in ("", "all"):
                    targets = [s for s in SCOPES if s in backends]
                elif scope_raw in SCOPES:
                    _require_backend(scope_raw)
                    targets = [scope_raw]
                else:
                    return (f"错误: 非法 scope {scope_raw!r}"
                            "（可用: session/project/global/all）")
                return _list(targets, type, limit, offset)
            if not scope_raw:
                return (f"错误: {name} 需要 scope 参数"
                        "（session/project/global）")
            if scope_raw == "all":
                return (f"错误: {name} 必须指定单一 scope"
                        "（session/project/global）")
            if scope_raw not in SCOPES:
                return (f"错误: 非法 scope {scope_raw!r}"
                        "（可用: session/project/global）")
            backend = _require_backend(scope_raw)
            if name == "read":
                return _read(scope_raw, _load(scope_raw), id)
            if name == "save":
                with _locked(scope_raw, backend):
                    data = _load(scope_raw)
                    return _save_entry(scope_raw, backend, data, id, type,
                                       title, description, body)
            with _locked(scope_raw, backend):
                data = _load(scope_raw)
                return _forget(scope_raw, backend, data, id)
        except _MemoryStateError as exc:
            return f"错误: {exc}"

    registry.add(
        name="memory",
        description=(
            "结构化记忆（scope=session/project/global）：search 检索 / read 读取 / "
            "save 保存 / forget 删除 / list 列出；条目含 type（小写自由字符串，"
            "缺省 fact）、title、description、body——主动记录/回查事实，不自动注入"
            "上下文；list 默认 all、可按 type 过滤并用 limit/offset 分页（有界预览，"
            "全文用 read）；read/save/forget 必须显式单一 scope，search/list 缺省 all"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "description": "操作: search/list/read/save/forget（缺省 search）"},
                "scope": {"type": "string",
                          "description": "记忆范围: session/project/global（search/list 缺省 all；read/save/forget 必填单一 scope）"},
                "query": {"type": "string",
                          "description": "search 关键词（ASCII 词 + CJK 二元组匹配；单字 CJK 走子串 fallback）"},
                "type": {"type": "string",
                         "description": "条目类型（小写自由字符串；save 缺省 fact；search/list 可选过滤）"},
                "limit": {"type": "integer",
                          "description": "search/list 本页条数（缺省 [tools.memory].search_limit；0=不限）"},
                "offset": {"type": "integer",
                           "description": "list 起始偏移（缺省 0；非负整数；与 limit 配合分页）"},
                "id": {"type": "string",
                       "description": "记忆 id（read/forget 必填；save 省略=新建，填写=必须已存在）"},
                "title": {"type": "string",
                          "description": "标题（save；更新时留空=不修改）"},
                "description": {"type": "string",
                                "description": "摘要（save；更新时留空=不修改）"},
                "body": {"type": "string",
                         "description": "正文（save；更新时留空=不修改）"},
            },
            "required": [],
        },
        fn=_memory,
        read_only=False,
        writes_local=False,
        risk_level="low",
        path_args=(),
    )
