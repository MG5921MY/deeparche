"""memory 工具——会话级结构化记忆（主动检索/保存/删除）。

设计（2026-12-23 PLAN-000483 / OUT-000821——会话记忆 A）
--------------------------------------------------------
- **scope 固定 session**：只读写装配方注入的会话状态（`StateStore`），
  builtin 不拼 `.state` 路径、不访问项目记忆目录；
- **默认内存**（`InMemoryStateStore`，不落盘）——落盘由产品经
  `state_getter` 注入（`ToolStateStore(tool="memory")` key=`memory` ⇒
  `<sessions>/<sid>/.state/memory.json`）；
- **动作**：search（BM25）/ read / save / forget；
- **id**：无 id ⇒ `uuid4().hex`；有 id ⇒ 必须已存在（新条目省略 id）；
- **type**：小写自由字符串，缺省 `fact`；
- **revision**：每次 save +1；v1 不做 expected_revision；
- **forget**：硬删除；
- **并发**：工具层 `threading.Lock` 包住 read-modify-write（防丢更新）；
- **不自动注入**：不写上下文、不改 system/tools schema——模型主动调用。

职责：builtin 薄封装（schema + 状态读写 + 本地 BM25 检索）；不 import
product 层。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from typing import Any, Callable

from deeparche.builtin._bm25 import BM25Index, tokenize
from deeparche.builtin.limits import ToolLimits, resolve_limit
from deeparche.core.state import InMemoryStateStore, StateStore
from deeparche.core.tools import ToolRegistry

#: 会话状态 key（产品层 `ToolStateStore(tool="memory")` 的文件名由此决定）
MEMORY_STATE_KEY = "memory"

#: 条目默认类型（自由字符串，不做封闭枚举）
DEFAULT_MEMORY_TYPE = "fact"


class _MemoryStateError(Exception):
    """记忆状态不可读/格式非法（**可见失败**——不静默覆盖丢失条目）。"""


def _fmt_ts(value: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(value)))
    except (TypeError, ValueError, OSError, OverflowError):
        return str(value)


def _snippet(entry: dict, terms: list[str], max_chars: int) -> str:
    """从 body/description/title 中取命中窗口（字符上限；带省略标记）。"""
    if max_chars <= 0:
        return ""
    candidates = [entry.get("body"), entry.get("description"),
                  entry.get("title")]
    chosen = ""
    idx = -1
    for raw in candidates:
        text = str(raw or "")
        if not text:
            continue
        if not chosen:
            chosen = text
        low = text.lower()
        found = [low.find(term) for term in terms if term]
        found = [pos for pos in found if pos != -1]
        if found:
            chosen = text
            idx = min(found)
            break
    if not chosen:
        return ""
    if len(chosen) <= max_chars:
        return chosen
    if idx < 0:
        idx = 0
    half = max_chars // 2
    start = max(0, idx - half)
    end = min(len(chosen), start + max_chars)
    start = max(0, end - max_chars)
    text = chosen[start:end]
    if start > 0:
        text = "…" + text
    if end < len(chosen):
        text += "…"
    return text


def register_memory_tool(
    registry: ToolRegistry,
    *,
    state_getter: Callable[[], StateStore | None] | None = None,
    limits: ToolLimits | None = None,
) -> None:
    """注册 memory 工具（模型可见——会话记忆）。

    Args:
        registry: 目标工具注册表
        state_getter: **会话状态取值器**（`() -> StateStore | None`）——延迟绑定：
            装配期注入、运行期取（`/new` `/sessions fork` 换会话不串数据）。
            `None` 或返回 `None` ⇒ 进程内内存（**默认不落盘**）。
        limits: ToolLimits（None = 出厂默认；`memory_search_limit` /
            `memory_snippet_chars`）
    """
    lim = limits or ToolLimits()
    _mem = InMemoryStateStore()
    _lock = threading.Lock()

    def _store() -> StateStore:
        if state_getter is not None:
            try:
                got = state_getter()
            except Exception:                                    # noqa: BLE001
                got = None
            if got is not None:
                return got
        return _mem

    def _load() -> dict:
        """读整份状态（缺 ⇒ 空；非法 ⇒ `_MemoryStateError` 可见失败）。"""
        try:
            data = _store().read(MEMORY_STATE_KEY)
        except _MemoryStateError:
            raise
        except Exception as exc:                                 # noqa: BLE001
            raise _MemoryStateError(f"记忆状态读取失败（{exc}）") from exc
        if data is None:
            return {"seq": 0, "entries": {}}
        if not isinstance(data, dict):
            raise _MemoryStateError("记忆状态格式非法（顶层应为对象）")
        entries = data.get("entries")
        if entries is None:
            entries = {}
        if not isinstance(entries, dict):
            raise _MemoryStateError("记忆状态格式非法（entries 应为对象）")
        seq = data.get("seq") or 0
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise _MemoryStateError("记忆状态格式非法（seq 应为整数）")
        for key, entry in entries.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise _MemoryStateError("记忆状态格式非法（条目应为对象）")
            if str(entry.get("id") or "") != key:
                raise _MemoryStateError(f"记忆状态格式非法（条目 id 不一致: {key}）")
            rev = entry.get("revision")
            if isinstance(rev, bool) or not isinstance(rev, int) or rev < 1:
                raise _MemoryStateError(f"记忆状态格式非法（revision: {key}）")
        return copy.deepcopy({"seq": int(seq), "entries": entries})

    def _save(data: dict) -> None:
        _store().write(MEMORY_STATE_KEY, data)

    def _normalize_type(raw: str) -> str:
        return str(raw or "").strip().lower() or DEFAULT_MEMORY_TYPE

    def _search(data: dict, query: str, entry_type: str,
                limit: int | None) -> str:
        q = str(query or "").strip()
        if not q:
            return "错误: search 需要 query 参数"
        entries = data["entries"]
        if not entries:
            return "（记忆为空——可用 save 添加）"
        wanted = _normalize_type(entry_type) if str(entry_type or "").strip() else ""
        subset = {mid: entry for mid, entry in entries.items()
                  if not wanted or entry.get("type") == wanted}
        if not subset:
            return f"（无 type={wanted} 的记忆）"
        docs = {
            mid: "\n".join(str(entry.get(name) or "")
                           for name in ("title", "description", "body"))
            for mid, entry in subset.items()
        }
        index = BM25Index(docs)
        hits = index.search(q)
        if not hits:
            return f"无匹配记忆: {q}"
        cap = int(resolve_limit(limit, lim.memory_search_limit))
        page = hits[:cap] if cap else hits
        terms = tokenize(q)
        blocks = [_render_hit(subset[hit.key], hit.score, terms)
                  for hit in page]
        text = "\n\n".join(blocks)
        if len(hits) > len(page):
            text += (f"\n\n[共 {len(hits)} 条相关记忆——已显示 "
                     f"{len(page)} 条；limit=0 显示全部]")
        return text

    def _render_hit(entry: dict, score: float, terms: list[str]) -> str:
        head = (f"[{entry.get('id')}] type={entry.get('type') or DEFAULT_MEMORY_TYPE}"
                f" revision={entry.get('revision')} score={score:.3f}")
        title = str(entry.get("title") or "").strip()
        if title:
            head += f" title={title}"
        snippet = _snippet(entry, terms, int(lim.memory_snippet_chars))
        if snippet:
            head += "\n  " + snippet.replace("\n", "\n  ")
        return head

    def _read(data: dict, mid: str) -> str:
        key = str(mid or "").strip()
        if not key:
            return "错误: read 需要 id 参数"
        entry = data["entries"].get(key)
        if entry is None:
            return f"错误: 记忆不存在: {key}"
        lines = [
            f"id: {key}",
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

    def _save_entry(data: dict, mid: str, entry_type: str, title: str,
                    description: str, body: str) -> str:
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
            _save(data)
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
        _save(data)
        return f"已更新记忆: {key} （revision={entry['revision']}）"

    def _forget(data: dict, mid: str) -> str:
        key = str(mid or "").strip()
        if not key:
            return "错误: forget 需要 id 参数"
        if key not in data["entries"]:
            return f"错误: 记忆不存在: {key}"
        del data["entries"][key]
        _save(data)
        return f"记忆已删除: {key}"

    def _memory(action: str = "search", query: str = "", type: str = "",
                limit: int | None = None, id: str = "",
                title: str = "", description: str = "", body: str = "") -> str:
        name = str(action or "search").strip().lower()
        try:
            with _lock:
                data = _load()
                if name == "search":
                    return _search(data, query, type, limit)
                if name == "read":
                    return _read(data, id)
                if name == "save":
                    try:
                        return _save_entry(data, id, type, title,
                                           description, body)
                    except _MemoryStateError:
                        raise
                    except Exception as exc:                     # noqa: BLE001
                        return f"错误: 记忆状态写入失败（{exc}）"
                if name == "forget":
                    try:
                        return _forget(data, id)
                    except _MemoryStateError:
                        raise
                    except Exception as exc:                     # noqa: BLE001
                        return f"错误: 记忆状态写入失败（{exc}）"
        except _MemoryStateError as exc:
            return f"错误: {exc}"
        return f"错误: 非法操作 {name!r}（可用: search/read/save/forget）"

    registry.add(
        name="memory",
        description=(
            "会话记忆（scope=session）：search 检索 / read 读取 / save 保存 / "
            "forget 删除；条目含 type（小写自由字符串，缺省 fact）、title、"
            "description、body——用于主动记录/回查本会话事实，不自动注入上下文"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "description": "操作: search/read/save/forget（缺省 search）"},
                "query": {"type": "string",
                          "description": "search 关键词（ASCII 词 + CJK 二元组匹配）"},
                "type": {"type": "string",
                         "description": "条目类型（小写自由字符串；save 缺省 fact；search 可选过滤）"},
                "limit": {"type": "integer",
                          "description": "search 本页条数（缺省 [tools.memory].search_limit；0=不限）"},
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
