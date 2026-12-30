"""subagent_sessions —— subagent.py 拆分（批 A，纯搬运）。

由 subagent.py 提取的 SubAgentSessionService（Phase 5 组合化）：方法与实现零改动；
SubAgentManager 通过多继承组合本 mixin（对外符号与行为不变）。

默认条数（2026-10-16 A2④ 复核）：`session_info` / `list_subagents` 的 `limit`
有**两层**语义，必须分清：

- **配置面（唯一）**：`[tools.subagent] session_limit` / `list_limit`
  ——声明点在 `builtin/limits.py` 的 `ToolLimits`，由 `builtin/subagent_tool.py`
  **显式注入**（产品路径恒走这条 ⇒ 配置真实生效）。
- **本层兜底**：直接调 orch（不经 subagent 工具）时生效的**有界**默认
  （`_SESSION_LIMIT_FALLBACK` / `_LIST_LIMIT_FALLBACK`）。

为何本层不改成 `None`（=不限）：orch **不得**依赖 builtin
（`scripts/check_dependencies.py` 的 LAYER_RULES：orch 仅 {core, llm}），
拿不到 ToolLimits；而"省略 ⇒ 不限"会让长子代理会话把**全部**消息灌进父
上下文 —— 那是**静默的行为变化 + 上下文暴涨**，不是"收口"。
⇒ 保留有界兜底，并把这一**跨层缺口**显式文档化（本注释即单源说明）。

pytest/回归锚点：tests/test_subagent.py、test_subagent_persistence.py。
"""

from __future__ import annotations

import copy
import time
from typing import Any

from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
from deeparche.core.state import InMemoryStateStore
from deeparche.core.subagent_result import validate_stored_subagent_label

#: 子代理持久化展示尾页的读取哨兵（只用于 page_before 比较，不写盘）。
_MAX_SEQ = 2 ** 62

#: 本层兜底条数（见模块 docstring——**不是配置面**：配置面是 `[tools]`
#: 两个同名键，经 ToolLimits 由 builtin 显式注入生效值）。
#: 2026-10-19（用户裁定）：与 ToolLimits 同步放宽（50→200 / 30→100）。
_SESSION_LIMIT_FALLBACK = 200
_LIST_LIMIT_FALLBACK = 100

#: 名单状态存储单源（StateStore key；产品 ToolStateStore(tool="subagent") → subagent.json）
ROSTER_STATE_KEY = "subagent"
ROSTER_VERSION = 1
ROSTER_STATUSES = (
    "running", "background", "completed", "error", "denied",
    "cancelled", "timeout", "adopted",
)
ROSTER_DISPLAY_STATUSES = ROSTER_STATUSES + ("interrupted", "unknown")
ROSTER_TERMINAL_STATUSES = ("completed", "error", "denied", "cancelled", "timeout")
#: schema v1 全字段始终存在（缺键 fail-visible；nullable 字段可为 null 但键必须存在）
ROSTER_ENTRY_FIELDS = (
    "subagent_id", "type", "label", "depth", "mode", "status", "task_id",
    "created_at", "started_at", "updated_at", "ended_at", "max_turns",
    "progress", "usage", "cost", "result_summary", "error", "steer_pending",
    "cancel_residual", "persistent", "created_by",
)
ROSTER_PROGRESS_FIELDS = (
    "progress_available", "turns_used", "max_turns", "current_action",
    "tool_calls_count", "tokens", "cost", "elapsed_ms", "last_error",
)
ROSTER_TOKEN_FIELDS = ("input", "output", "cache_read")


from deeparche.core.loop import AgentLoop
from deeparche.orch.subagent_config import (
    _session_name,
    normalize_subagent_label,
)


class SubAgentSessionService:
    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def set_active_spec(self, spec: Any) -> None:
        """父会话**供应商 spec 跟随**（2026-10-20 装配链审计 B）。

        `/provider` `/model` `/agent` `/sessions resume` 切换后，子代理侧的供应商基准
        （白黑名单判定、单段模型列表校验、继承父模型时的定价）仍读
        `deps.active_spec`；不跟随即按**旧供应商**计算。写入点单源 =
        `product/orch/model_state.write_command_state`。
        """
        from dataclasses import replace
        self._deps = replace(self._deps, active_spec=spec)

    def set_parent_registry(self, registry: Any) -> None:
        """父定义池跟随（0.50.0 Phase 3——scoped registry 切换后子代理基准）。"""
        from dataclasses import replace
        self._deps = replace(self._deps, parent_registry=registry)

    def _load_child_record(self, subagent_id: str):
        """子代理会话记录（P4：唯一真源 events.jsonl；Phase A 窗口/UNBOUNDED）。"""
        loader = getattr(self._deps.session_mgr, "load_window", None)
        if not callable(loader):
            raise TypeError(
                "SessionStore 必须实现 load_window(session_id)；"
                "旧存储不支持 load 回退")
        return loader(subagent_id)

    def _load_resumable_state(self, subagent_id, do_persist, fresh_id):
        """续接装载段：历史消息载入（无父/root/lineage 授权校验）。

        Phase C：只经 `load_window`（窗口/尾页/显式 UNBOUNDED）；缺接口在
        `_load_child_record` fail-visible——不存在 `messages_log` 全量回退。
        """
        loaded = None
        messages_log: list[dict] = []
        if subagent_id and do_persist and not fresh_id:
            loaded = self._load_child_record(subagent_id)
            if not loaded:
                self._raise_deny(
                    "error",
                    f"子会话不存在: {subagent_id}（软失败——"
                    f"可换新子代理或检查 id）")
            from deeparche.orch.transcript import turn_dicts
            messages_log = turn_dicts(loaded.get("transcript") or [])
        return loaded, messages_log

    def _persist_tail(self, sub_loop, result) -> tuple[list[dict], int, int | None]:
        """当前子会话**展示尾页**（journal 分页；不是第二 loader）。

        - 有事件日志：`page_before` 取末页 + `project_page`（跨页基线只做
          元数据流式扩展），不把完整 journal/`loaded["events"]` 交给
          `DisplayProjector.project`；
        - 无事件日志（第三方 store）：只能取本次写入流的末页 messages
          （有界；不新增读路径）。
        """
        context = getattr(sub_loop, "context", None)
        journal = getattr(context, "event_journal", None)
        if journal is not None:
            from deeparche.orch.transcript import (
                DisplayPageBase, DisplayProjector, conversation_count,
                turn_dicts)

            def _resolve_seq(event_id: str) -> int | None:
                try:
                    rec = journal.get_event(event_id)
                except Exception:        # noqa: BLE001 —— 目标缺失交给页投影
                    return None
                seq = rec.get("seq") if isinstance(rec, dict) else None
                return int(seq) if isinstance(seq, int) else None

            base = DisplayProjector.extend_page_base(
                DisplayPageBase(), journal.iter_events(),
                resolve_seq=_resolve_seq)
            page = journal.page_before(_MAX_SEQ, DEFAULT_PAGE_LIMIT)
            events = list(page.events)
            if not events:
                return [], 0, None
            records = DisplayProjector.project_page(
                events, base, start_seq=int(events[0]["seq"]))
            return (turn_dicts(records), conversation_count(records),
                    int(events[-1]["seq"]))
        messages = list(getattr(result, "messages_log", None) or [])
        tail = messages[-DEFAULT_PAGE_LIMIT:]
        events = tuple(getattr(context, "events", ()) or ())
        end_seq = int(events[-1].seq) if events else None
        return tail, len(tail), end_seq

    def _persist_child_start(self, loaded, subagent_id, sub_ctx, system,
                             cfg, tracker, *,
                             status: str = "running") -> bool:
        """P1 R2：启动阶段最小 durable meta/index（复用 SessionStore 当前格式）。

        - 时机：reserve_sid/build 成功后、`_drive` 实际运行前；fresh running
          child 即可被 Layer A durable 解析（不另造存储/不改 schema）；
        - 字段：parent/root/lineage/agent_type/agent/status=running 等最小
          可解析字段；保留 resume 既有 checkpoint 键与 cost/spec 单源；
        - 不伪造终态：最终状态仍由 `_persist_child_session` 按真实 result
          写入；异常路径由调用方以 error/cancelled 更新。
        """
        if self._deps.session_mgr is None:
            return False
        _owner = self._parent_session_id()
        _base_cp = ((loaded.get("checkpoint") if loaded else {}) or {})
        cp_data = {
            **dict(_base_cp),
            "usage_ledger": sub_ctx.export_usage(),
            "agent_type": "subagent",
            "agent": cfg.name,
            "parent": _owner,
            "root": self._root_session_id(),
            "lineage": [
                *list(self._deps.lineage or ()),
                *([_owner] if _owner else []),
            ],
            "status": str(status or "running"),
        }
        cp_data.pop("revert_journal", None)
        if getattr(self._deps, "snapshot_begin", None) is None:
            cp_data.pop("turn_snapshot_pending", None)
        _spec = getattr(sub_ctx, "spec", None)
        if _spec is None:
            raise RuntimeError(
                "子会话启动持久化缺少 SystemPromptSpec——子 Context 必须携带 "
                "spec（主/子同一恢复契约）")
        _meta = loaded.get("meta") if loaded else None
        _count = (int(getattr(_meta, "message_count", 0) or 0)
                  if _meta is not None else 0)
        _cost: dict = {}
        if tracker is not None and callable(getattr(tracker, "to_dict", None)):
            try:
                _cost = tracker.to_dict()
            except Exception:                          # noqa: BLE001
                _cost = {}
        self._deps.session_mgr.save_index(
            subagent_id, name="", system_prompt=system,
            system_spec=_spec.to_dict(), cost_data=_cost,
            checkpoint=cp_data, message_count=_count,
            count_is_estimate=True)
        return True

    def _persist_child_session(self, loaded, subagent_id, task, result,
                               sub_loop, system, cfg, do_persist,
                               label: str | None = None) -> None:
        """⑥ 持久化发布：消息组装/checkpoint/save/session 回传（原 985-1035）。

        0.50.0 Phase 4：invocation（only_tools/exclude_tools）不落盘、不跨
        resume；checkpoint 不再有 tools_grant。label → 直接作为会话名
        （跳过 LLM 标题生成）。
        """
        if not do_persist:
            return
        # 存储流 = **活列表**（顺序契约 2026-10-19）：`_drive` 已以它写穿
        # （existing + user + 产生即写的回合消息——与主代理同一契约）
        # ⇒ 此处**不得**再拼装（拼装会让标记位置失去意义）。
        # Phase B/C：落盘/命名只取**当前展示尾页**；完整事件由 events.jsonl
        # 保存（旧页走 history_page），不构造全量消息列表。
        tail_msgs, tail_count, tail_seq = self._persist_tail(sub_loop, result)
        _tr = self._active.get(subagent_id, {}).get("tracker")
        _saved_name = ""
        if not loaded:
            # 会话名（LLM 生成 ≤20 字标题——失败静默；空串保持既有名）
            # label 只属于当前名单显示别名，不读写 session meta.name（解耦）。
            # W0-2（2026-10-06）：`[prompts] title_prompt` 全键智能体级覆盖
            # ——本智能体自己的 title_prompt 优先生效于**它创建的会话命名**
            # （"含其子会话命名"）。
            _title_prompt = (
                (getattr(cfg, "prompts", None) or {}).get("title_prompt")
                or self._policy.global_title_prompt)
            _saved_name = _session_name(sub_loop, tail_msgs, _title_prompt)
        # P3 2B：checkpoint 字段一次定型（2B/2C 共用——禁止二次改版）：
        # system_prompt（persist_turn 参数）/ parent / root / lineage /
        # cost_data（参数）/ usage_ledger / agent_type / agent / status。
        _owner = self._parent_session_id()
        _snap_cp = (self._active.get(subagent_id) or {}).get(
            "snapshot_checkpoint")
        _base_cp = (_snap_cp if isinstance(_snap_cp, dict)
                    else ((loaded.get("checkpoint") if loaded else {}) or {}))
        cp_data = {
            **_base_cp,
            "usage_ledger": sub_loop.context.export_usage(),
            "agent_type": "subagent",
            "agent": cfg.name,
            "parent": _owner,
            "root": self._root_session_id(),
            # 本会话祖先链 = 创建者 deps 的祖先链 + 直接创建者
            "lineage": [
                *list(self._deps.lineage or ()),
                *([_owner] if _owner else []),
            ],
            "status": result.status,
        }
        # PLAN-000500 G2：子会话不是回退事务的继承者——in-flight journal
        # 与“本轮开始快照”暂存字段不得跨会话复制（turn pending 保留到 record）。
        cp_data.pop("revert_journal", None)
        if getattr(self._deps, "snapshot_begin", None) is None:
            cp_data.pop("turn_snapshot_pending", None)
        # P3 2B：事件日志先 flush（关键事件 fsync），再写 UI 索引。
        try:
            sub_loop.context.flush_event_journal()
        except Exception:
            pass
        # 落盘核心：统一经 orch/persist.persist_turn（主/子同一路径）。
        # S1（2026-11-30）：system_spec 是主/子共同契约——装配必须给子
        # Context 提供 spec；缺失即装配缺陷，fail-visible，绝不写 None
        # （None 会让 /sessions resume 把当前会话误判为 0.45.7 旧格式）。
        _spec = getattr(sub_loop.context, "spec", None)
        if _spec is None:
            raise RuntimeError(
                "子会话持久化缺少 SystemPromptSpec——子 Context 必须携带 "
                "spec（主/子同一恢复契约）")
        from deeparche.orch.persist import persist_turn
        _snap_seq = (self._active.get(subagent_id) or {}).get("snapshot_seq")
        persist_turn(
            session_mgr=self._deps.session_mgr,
            session_id=subagent_id,
            messages_log=tail_msgs,
            system_prompt=system,
            system_spec=_spec.to_dict(),
            cost_data=_tr.to_dict() if _tr is not None else {},
            checkpoint=cp_data,
            # 轮次快照（装配层注入回调——平台零产品依赖；S3 2026-09-12）
            snapshot=self._deps.snapshot_recorder,
            name=_saved_name,
            # P3 2B：事件真源——写 <sub_sid>/events.jsonl + session.json 索引
            message_count=tail_count,
            # 子代理落盘只取当前展示尾页；计数不是完整历史，显示 ~N。
            count_is_estimate=True,
            # PLAN-000500：轮次快照坐标 = 本轮任务 user 事件 seq
            # （不是回合末含控制事件的 seq）；缺失回退 tail_seq。
            event_seq=(int(_snap_seq) if _snap_seq is not None
                       else tail_seq),
        )
        # session 属性回传信号（审计修复——类型声明持久化时模型拿得到 id）
        result.session_id = subagent_id

    def subagent_session(self, subagent_id: str, query: str = "",
                         limit: int = _SESSION_LIMIT_FALLBACK,
                         offset: int = 0, before: str | None = None,
                         max_chars: int = 300,
                         include_tool_outputs: bool = False) -> dict:
        """只读会话/历史查询（当前名单 id；无父所有权校验）。

        - 名单成员校验（不在当前名单 → ValueError；fail-visible）
        - 默认返回当前可见尾页（最近 limit 条）；before=cursor 翻更旧页
        - query 只过滤当前返回页；max_chars 默认 300、上限 20000
        - include_tool_outputs=false 时工具输出以占位省略
        - 全程只读（不修改会话/不写盘）
        """
        if not str(subagent_id or "").strip():
            raise ValueError("subagent_id 参数为空")
        entry = self._roster_entry_or_raise(subagent_id)
        if self._deps.session_mgr is None:
            raise ValueError("会话管理器不可用")
        loaded = self._load_child_record(subagent_id)
        if loaded is None:
            raise ValueError(f"会话不存在: {subagent_id}")
        try:
            limit_i = int(limit)
        except (TypeError, ValueError):
            raise ValueError(f"limit 非法: {limit!r}")
        if limit_i <= 0:
            limit_i = 0  # 0 = 不限（平台统一语义）
        try:
            offset_i = max(0, int(offset or 0))
        except (TypeError, ValueError):
            raise ValueError(f"offset 非法: {offset!r}")
        try:
            max_chars_i = int(max_chars)
        except (TypeError, ValueError):
            raise ValueError(f"max_chars 非法: {max_chars!r}")
        if max_chars_i <= 0:
            raise ValueError("max_chars 必须为正整数")
        max_chars_i = min(max_chars_i, 20000)
        before_i: int | None = None
        if before is not None and before != "":
            if isinstance(before, bool):
                raise ValueError(f"非法 cursor: {before!r}")
            try:
                before_i = int(str(before).strip())
            except (TypeError, ValueError):
                raise ValueError(f"非法 cursor: {before!r}")
            if before_i < 0:
                raise ValueError(f"非法 cursor: {before!r}")
        from deeparche.orch.transcript import turn_dicts
        messages = turn_dicts(loaded.get("transcript") or [])
        total = len(messages)
        if before_i is not None:
            if before_i > total:
                raise ValueError(f"非法 cursor（超出消息范围）: {before!r}")
            end = before_i
            start = max(0, end - limit_i) if limit_i else 0
        else:
            end = max(0, total - offset_i)
            start = max(0, end - limit_i) if limit_i else 0
        page = messages[start:end]
        # query 只过滤当前返回页（不跨页检索）
        if query:
            q = str(query).lower()
            page = [m for m in page
                    if q in str(m.get("content") or "").lower()
                    or q in str(m.get("name") or "").lower()]
        rows: list[dict] = []
        for m in page:
            role = str(m.get("role") or "")
            content = str(m.get("content") or "")
            if role == "assistant" and m.get("tool_calls"):
                content = "tool_calls: " + ", ".join(
                    tc.get("function", {}).get("name", "?")
                    for tc in m["tool_calls"])
            if role == "tool" and not include_tool_outputs:
                content = f"[工具输出已省略 {len(content)} 字]"
            elif len(content) > max_chars_i:
                content = content[:max_chars_i] + f"…（截断 {len(content) - max_chars_i} 字）"
            rows.append({"role": role, "content": content})
        meta = loaded.get("meta") or {}
        cost = loaded.get("cost_data") or {}
        _total = cost.get("total") or {}
        _name = getattr(meta, "name", "") or (
            meta.get("name") if isinstance(meta, dict) else "") or ""
        _count = getattr(meta, "message_count", 0) or 0
        _estimate = bool(getattr(meta, "count_is_estimate", False))
        _count_text = (f"~{_count}" if _estimate and _count >= 0
                       else str(_count or total))
        _compaction_index = int(loaded.get("compaction_index") or 0)
        _scope = "tail" if loaded.get("windowed") else "full"
        next_cursor = str(start) if start > 0 else None
        return {
            "subagent_id": subagent_id,
            "entry": entry,
            "meta": {
                "name": _name,
                "count": _count_text,
                "scope": _scope,
                "compaction_index": _compaction_index,
                "usage": dict(_total),
            },
            "messages": rows,
            "total": total,
            "offset": offset_i,
            "start": start,
            "end": end,
            "before": before_i,
            "next_cursor": next_cursor,
            "query": query or "",
            "truncated_limit": max_chars_i,
        }

    def session_info(self, subagent_id: str, query: str = "",
                     limit: int = _SESSION_LIMIT_FALLBACK,
                     offset: int = 0, before: str | None = None,
                     max_chars: int = 300,
                     include_tool_outputs: bool = False) -> str:
        """会话信息可读文本包装（委托 `subagent_session` 单源）。"""
        try:
            data = self.subagent_session(
                subagent_id, query, limit, offset, before=before,
                max_chars=max_chars,
                include_tool_outputs=include_tool_outputs)
        except ValueError as exc:
            return f"错误: {exc}"
        meta = data["meta"]
        cp_type = data["entry"].get("type") or "?"
        scope_text = (
            f"尾页（compaction_index={meta['compaction_index']}；"
            f"旧页用 before/next_cursor）"
            if meta["scope"] == "tail" else "完整（显式 UNBOUNDED）")
        head = (
            f"会话: {subagent_id} | 类型: {cp_type} | "
            f"名称: {meta['name'] or '（未命名）'} | "
            f"消息数: {meta['count']} | 范围: {scope_text} | "
            f"状态: {data['entry'].get('display_status', data['entry'].get('status'))}")
        total = meta.get("usage") or {}
        if total:
            head += (f" | 用量: {total.get('input_tokens', 0):,} in / "
                     f"{total.get('output_tokens', 0):,} out")
        lines = [head]
        if data["query"] and not data["messages"]:
            lines.append("（检索无命中——范围=当前返回页）")
        for m in data["messages"]:
            lines.append(f"[{m['role']}] {m['content']}")
        if data["next_cursor"] is not None:
            lines.append(
                f"…（本页 {len(data['messages'])} 条；更旧消息用 before="
                f"{data['next_cursor']}）")
        return "\n".join(lines)

    def list_subagents(self, status: str | None = None,
                       subagent_type: str = "",
                       limit: int = _LIST_LIMIT_FALLBACK,
                       offset: int = 0) -> str:
        """智能体名单列表（可读文本包装；结构化单源 = `subagent_list`）。"""
        try:
            data = self.subagent_list(status, subagent_type, limit, offset)
        except ValueError as exc:
            return f"错误: {exc}"
        rows = data["entries"]
        lines = [
            f"配额: {data['active']}/{data['max_concurrent'] or '∞'} 并发"
            f"——{data['total_calls']}/{data['max_total'] or '∞'} 总数"
            f" | 名单: {data['total']} 条"
        ]
        if not rows:
            lines.append("（当前名单为空）" if not data["total"]
                         else f"（offset={data['offset']} 超出名单范围）")
            return "\n".join(lines)
        for e in rows:
            label = e.get("label") or "-"
            summary = (e.get("result_summary") or e.get("error") or "").strip()
            lines.append(
                f"[{e.get('display_status')}] {e.get('subagent_id')} | "
                f"标签: {label} | 类型: {e.get('type')} | "
                f"模式: {e.get('mode') or '-'} | "
                f"更新: {e.get('updated_at')} | 摘要: {summary[:80] or '-'}")
        remaining = max(0, data["total"] - data["offset"] - len(rows))
        if remaining or data["offset"]:
            lines.append(f"…（名单共 {data['total']}——本页 {len(rows)} 条"
                         f"（offset={data['offset']}）；剩余 {remaining}；"
                         + (f"继续 offset={data['offset'] + len(rows)}"
                            if remaining else "已到末尾") + "）")
        return "\n".join(lines)


# ============================================================
# 名单状态（StateStore 协议；底座/产品 backend 共用 schema）
# ============================================================

def _now() -> float:
    return time.time()


def _empty_progress(*, available: bool = False, max_turns: int = 0) -> dict:
    return {
        "progress_available": bool(available),
        "turns_used": 0,
        "max_turns": int(max_turns or 0),
        "current_action": "",
        "tool_calls_count": 0,
        "tokens": {"input": 0, "output": 0, "cache_read": 0},
        "cost": None,
        "elapsed_ms": 0,
        "last_error": "",
    }


def _empty_roster() -> dict:
    return {"version": ROSTER_VERSION, "total_calls": 0, "entries": {}}


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_entry(sid: Any, entry: Any) -> None:
    if not isinstance(entry, dict):
        raise ValueError(f"名单条目 {sid!r} 不是对象")
    missing = [k for k in ROSTER_ENTRY_FIELDS if k not in entry]
    if missing:
        raise ValueError(f"名单条目 {sid!r} 缺字段: {missing}")
    if not isinstance(entry.get("subagent_id"), str):
        raise ValueError(f"名单条目 {sid!r} subagent_id 非法")
    if str(entry.get("subagent_id")) != str(sid or ""):
        raise ValueError(f"名单条目 {sid!r} 的 subagent_id 不一致")
    if not isinstance(entry.get("type"), str) or not entry.get("type"):
        raise ValueError(f"名单条目 {sid!r} type 非法")
    if entry.get("status") not in ROSTER_STATUSES:
        raise ValueError(f"名单条目 {sid!r} status 非法: {entry.get('status')!r}")
    if entry.get("mode") not in ("sync", "background", None):
        raise ValueError(f"名单条目 {sid!r} mode 非法: {entry.get('mode')!r}")
    try:
        validate_stored_subagent_label(entry.get("label"))
    except ValueError as exc:
        raise ValueError(f"名单条目 {sid!r} label 非法: {exc}")
    depth = entry.get("depth")
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
        raise ValueError(f"名单条目 {sid!r} depth 非法")
    if entry.get("task_id") is not None and not isinstance(entry.get("task_id"), str):
        raise ValueError(f"名单条目 {sid!r} task_id 非法")
    for key in ("created_at", "started_at", "updated_at", "ended_at"):
        val = entry.get(key)
        if val is not None and not _is_num(val):
            raise ValueError(f"名单条目 {sid!r} {key} 非法")
    if not _is_num(entry.get("created_at")) or not _is_num(entry.get("updated_at")):
        raise ValueError(f"名单条目 {sid!r} 缺少时间戳")
    mt = entry.get("max_turns")
    if isinstance(mt, bool) or not isinstance(mt, int) or mt < 0:
        raise ValueError(f"名单条目 {sid!r} max_turns 非法")
    prog = entry.get("progress")
    if not isinstance(prog, dict):
        raise ValueError(f"名单条目 {sid!r} progress 非法")
    p_missing = [k for k in ROSTER_PROGRESS_FIELDS if k not in prog]
    if p_missing:
        raise ValueError(f"名单条目 {sid!r} progress 缺字段: {p_missing}")
    if not isinstance(prog.get("progress_available"), bool):
        raise ValueError(f"名单条目 {sid!r} progress.progress_available 非法")
    for key in ("turns_used", "tool_calls_count", "elapsed_ms", "max_turns"):
        v = prog.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"名单条目 {sid!r} progress.{key} 非法")
    for key in ("current_action", "last_error"):
        if not isinstance(prog.get(key), str):
            raise ValueError(f"名单条目 {sid!r} progress.{key} 非法")
    tokens = prog.get("tokens")
    if not isinstance(tokens, dict):
        raise ValueError(f"名单条目 {sid!r} progress.tokens 非法")
    t_missing = [k for k in ROSTER_TOKEN_FIELDS if k not in tokens]
    if t_missing or any(
            isinstance(tokens.get(k), bool) or not isinstance(tokens.get(k), int)
            for k in ROSTER_TOKEN_FIELDS):
        raise ValueError(f"名单条目 {sid!r} progress.tokens 非法")
    p_cost = prog.get("cost")
    if p_cost is not None and not _is_num(p_cost):
        raise ValueError(f"名单条目 {sid!r} progress.cost 非法")
    if entry.get("usage") is not None and not isinstance(entry.get("usage"), dict):
        raise ValueError(f"名单条目 {sid!r} usage 非法")
    if entry.get("cost") is not None and not isinstance(entry.get("cost"), dict):
        raise ValueError(f"名单条目 {sid!r} cost 非法")
    for key in ("result_summary", "error", "cancel_residual"):
        if not isinstance(entry.get(key), str):
            raise ValueError(f"名单条目 {sid!r} {key} 非法")
    steer_pending = entry.get("steer_pending")
    if not isinstance(steer_pending, list) or any(
            not isinstance(x, str) for x in steer_pending):
        raise ValueError(f"名单条目 {sid!r} steer_pending 非法")
    if not isinstance(entry.get("persistent"), bool):
        raise ValueError(f"名单条目 {sid!r} persistent 非法")
    if not isinstance(entry.get("created_by"), str):
        raise ValueError(f"名单条目 {sid!r} created_by 非法")


def validate_roster_data(data: Any) -> dict:
    """校验名单状态（严格协议；fail-visible）。"""
    if not isinstance(data, dict):
        raise ValueError("名单状态不是对象")
    if data.get("version") != ROSTER_VERSION:
        raise ValueError(f"名单状态 version 非法: {data.get('version')!r}")
    total = data.get("total_calls")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise ValueError(f"名单状态 total_calls 非法: {total!r}")
    entries = data.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("名单状态 entries 非法")
    for sid, entry in entries.items():
        _validate_entry(sid, entry)
    return data


def _progress_snapshot_fields(snapshot: dict, *, available: bool = True) -> dict:
    """把 _SubAgentProgress.snapshot() 投影到名单 progress schema。"""
    tokens = snapshot.get("tokens") or {}
    return {
        "progress_available": bool(available),
        "turns_used": int(snapshot.get("turns_used") or 0),
        "max_turns": int(snapshot.get("max_turns") or 0),
        "current_action": str(snapshot.get("current_action") or ""),
        "tool_calls_count": int(snapshot.get("tool_calls_count") or 0),
        "tokens": {
            "input": int(tokens.get("input") or 0),
            "output": int(tokens.get("output") or 0),
            "cache_read": int(tokens.get("cache_read") or 0),
        },
        "cost": snapshot.get("cost"),
        "elapsed_ms": int(snapshot.get("elapsed_ms") or 0),
        "last_error": str(snapshot.get("last_error") or ""),
    }


def _bounded_text(text: Any, limit: int = 300) -> str:
    s = str(text or "").strip()
    if len(s) > limit:
        return s[:limit] + "…"
    return s


class SubAgentRosterService:
    """名单/控制协议实现（状态经 core.state.StateStore；默认 manager 私有内存）。

    11 个工具后端方法 + 中性 add_roster_entry；工具层只做参数校验/结果包装。
    """

    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    # ---- state store -------------------------------------------------
    def _state(self) -> Any:
        getter = self._state_getter
        store = None
        if callable(getter):
            store = getter()
        return store if store is not None else self._own_state_store

    def _load_roster(self) -> dict:
        raw = self._state().read(ROSTER_STATE_KEY)
        if raw is None:
            return _empty_roster()
        return validate_roster_data(copy.deepcopy(raw))

    def _save_roster(self, data: dict) -> None:
        validate_roster_data(data)
        self._state().write(ROSTER_STATE_KEY, copy.deepcopy(data))

    def _entry_or_raise(self, subagent_id: Any, *, data: dict | None = None) -> tuple[dict, dict]:
        sid = str(subagent_id or "").strip()
        if not sid:
            raise ValueError("subagent_id 参数为空")
        if data is None:
            data = self._load_roster()
        entry = data["entries"].get(sid)
        if entry is None:
            raise ValueError(f"子代理不在当前名单: {sid}")
        return sid, entry

    def _roster_entry_or_raise(self, subagent_id: Any) -> dict:
        _sid, entry = self._entry_or_raise(subagent_id)
        return copy.deepcopy(entry)

    def _live_background(self, entry: dict) -> bool:
        tid = entry.get("task_id") or ""
        if not tid:
            return False
        runner = self._deps.background_runner
        if runner is None:
            return False
        getter = getattr(runner, "get", None)
        if not callable(getter):
            return False
        task = getter(tid)
        return task is not None and getattr(task, "status", None) == "running"

    def _live_running(self, sid: str) -> bool:
        with self._active_lock:
            return sid in self._active

    def _display_entry(self, entry: dict) -> dict:
        out = copy.deepcopy(entry)
        stored = entry.get("status")
        if stored == "running" and not self._live_running(entry["subagent_id"]):
            out["display_status"] = "interrupted"
        elif stored == "background" and not self._live_background(entry):
            out["display_status"] = "unknown"
        else:
            out["display_status"] = stored
        return out

    def _session_lease_held(self, sid: str) -> bool:
        mgr = self._deps.session_mgr
        if mgr is None:
            return False
        wl = getattr(mgr, "writer_lease", None)
        if callable(wl):
            try:
                if wl(sid) is not None:
                    return True
            except Exception:                                   # noqa: BLE001
                pass
        sdir = getattr(mgr, "sessions_dir", None)
        if sdir:
            from deeparche.orch.session_lock import lease_is_held
            try:
                return bool(lease_is_held(sdir, sid))
            except Exception:                                   # noqa: BLE001
                return False
        return False

    # ---- 中性 add（底座协议；产品 backend 阶段 2 覆盖校验） ----------
    def add_roster_entry(self, session_id: str, label: str | None = None) -> dict:
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 参数为空")
        norm = None
        if label is not None:
            norm = normalize_subagent_label(label, allow_none=False)
            if norm == "":
                raise ValueError("label 不能为空（清空标签请用 subagent_update）")
        with self._roster_lock:
            data = self._load_roster()
            entries = data["entries"]
            existing = entries.get(sid)
            if existing is not None:
                if norm is not None and norm != existing.get("label"):
                    existing["label"] = norm
                    existing["updated_at"] = _now()
                    self._save_roster(data)
                return self._display_entry(existing)
            now = _now()
            entry = {
                "subagent_id": sid,
                "type": "adopted",
                "label": norm or "",
                "depth": 1,
                "mode": None,
                "status": "adopted",
                "task_id": None,
                "created_at": now,
                "started_at": None,
                "updated_at": now,
                "ended_at": None,
                "max_turns": 0,
                "progress": _empty_progress(available=False),
                "usage": None,
                "cost": None,
                "result_summary": "",
                "error": "",
                "steer_pending": [],
                "cancel_residual": "",
                "persistent": True,
                "created_by": self._parent_session_id(),
            }
            entries[sid] = entry
            self._save_roster(data)
            return self._display_entry(entry)

    # ---- 工具后端：list / status / session ----------------------------
    def subagent_list(self, status: str | None = None,
                      subagent_type: str = "",
                      limit: int | None = None,
                      offset: int = 0) -> dict:
        status_filter = str(status or "").strip()
        if status_filter and status_filter not in ROSTER_DISPLAY_STATUSES:
            raise ValueError(
                f"status 参数非法: {status_filter!r}（可选: "
                f"{'/'.join(ROSTER_DISPLAY_STATUSES)}）")
        type_filter = str(subagent_type or "").strip()
        try:
            lim = _LIST_LIMIT_FALLBACK if limit is None else int(limit)
        except (TypeError, ValueError):
            raise ValueError(f"limit 非法: {limit!r}")
        if lim < 0:
            raise ValueError(f"limit 非法: {limit!r}")
        try:
            off = max(0, int(offset or 0))
        except (TypeError, ValueError):
            raise ValueError(f"offset 非法: {offset!r}")
        with self._roster_lock:
            data = self._load_roster()
            entries = list(data["entries"].values())
        views = [self._display_entry(e) for e in entries]
        if status_filter:
            views = [v for v in views if v["display_status"] == status_filter]
        if type_filter:
            views = [v for v in views if v.get("type") == type_filter]
        views.sort(key=lambda v: (-float(v.get("updated_at") or 0),
                                  str(v.get("subagent_id") or "")))
        total = len(views)
        page = views[off:off + lim] if lim else views[off:]
        with self._active_lock:
            active_count = len(self._active)
        return {
            "entries": page,
            "total": total,
            "roster_total": len(entries),
            "offset": off,
            "limit": lim,
            "active": active_count,
            "max_concurrent": int(getattr(self._policy, "max_concurrent", 0) or 0),
            "max_total": int(getattr(self._policy, "max_total", 0) or 0),
            "total_calls": int(data.get("total_calls") or 0),
        }

    def subagent_status(self, subagent_id: str) -> dict:
        _sid, entry = self._entry_or_raise(subagent_id)
        return self._display_entry(entry)

    # ---- 工具后端：update / remove / cancel / cancel_all --------------
    def subagent_update(self, subagent_id: str, label: str) -> dict:
        if not isinstance(label, str):
            raise ValueError("label 参数须为字符串")
        norm = normalize_subagent_label(label, allow_none=False) or ""
        with self._roster_lock:
            data = self._load_roster()
            sid, entry = self._entry_or_raise(subagent_id, data=data)
            entry["label"] = norm
            entry["updated_at"] = _now()
            self._save_roster(data)
            return self._display_entry(entry)

    def subagent_remove(self, subagent_id: str) -> dict:
        with self._roster_lock:
            data = self._load_roster()
            sid, entry = self._entry_or_raise(subagent_id, data=data)
            if entry["status"] == "running" and self._live_running(sid):
                raise ValueError(f"子代理运行中，拒绝 remove: {sid}（可用 subagent_cancel 或等待结束）")
            if entry["status"] == "background" and self._live_background(entry):
                raise ValueError(f"子代理后台任务运行中，拒绝 remove: {sid}（可用 subagent_cancel）")
            if self._session_lease_held(sid):
                raise ValueError(f"子代理会话持写租约，拒绝 remove: {sid}")
            removed = data["entries"].pop(sid)
            self._save_roster(data)
            return {"subagent_id": sid, "removed": True,
                    "entry": self._display_entry(removed)}

    def subagent_cancel(self, subagent_id: str, flush: bool = False) -> dict:
        with self._roster_lock:
            data = self._load_roster()
            sid, entry = self._entry_or_raise(subagent_id, data=data)
            stored = entry.get("status")
            if stored in ROSTER_TERMINAL_STATUSES or stored == "adopted":
                return {"subagent_id": sid, "cancelled": False,
                        "already": True, "mode": entry.get("mode"),
                        "residual": "", "entry": self._display_entry(entry)}
            if stored == "background":
                tid = str(entry.get("task_id") or "")
                live = self._live_background(entry)
                if not tid or not live:
                    return {"subagent_id": sid, "cancelled": False,
                            "already": True, "mode": "background",
                            "residual": "", "entry": self._display_entry(entry)}
                ok = bool(self.cancel_background(tid, flush=flush))
                residual = ""
                if ok and flush:
                    residual = str(self.cancel_residual(tid) or "")
                if ok:
                    now = _now()
                    entry["status"] = "cancelled"
                    entry["ended_at"] = now
                    entry["updated_at"] = now
                    entry["steer_pending"] = []
                    entry["cancel_residual"] = _bounded_text(residual, 4000)
                    self._save_roster(data)
                return {"subagent_id": sid, "cancelled": ok,
                        "already": not ok, "mode": "background",
                        "residual": residual,
                        "entry": self._display_entry(entry)}
            if stored == "running":
                live = self._live_running(sid)
                ok = bool(self.cancel_subagent(sid)) if live else False
                if ok:
                    now = _now()
                    entry["status"] = "cancelled"
                    entry["ended_at"] = now
                    entry["updated_at"] = now
                    entry["steer_pending"] = []
                    self._save_roster(data)
                return {"subagent_id": sid, "cancelled": ok,
                        "already": not ok, "mode": "sync",
                        "residual": "",
                        "entry": self._display_entry(entry)}
            return {"subagent_id": sid, "cancelled": False,
                    "already": True, "mode": entry.get("mode"),
                    "residual": "", "entry": self._display_entry(entry)}

    def subagent_cancel_all(self, scope: str = "background") -> dict:
        scope_norm = str(scope or "background").strip().lower()
        if scope_norm not in ("background", "active"):
            raise ValueError("scope 参数须为 background/active")
        cancelled_ids: list[str] = []
        with self._roster_lock:
            data = self._load_roster()
            entries = data["entries"]
            now = _now()
            if scope_norm == "background":
                for sid, entry in list(entries.items()):
                    if entry.get("status") != "background":
                        continue
                    if not self._live_background(entry):
                        continue
                    tid = str(entry.get("task_id") or "")
                    if tid and self.cancel_background(tid, flush=False):
                        cancelled_ids.append(sid)
                        entry["status"] = "cancelled"
                        entry["ended_at"] = now
                        entry["updated_at"] = now
                        entry["steer_pending"] = []
                # 兜底：朴素 runner 上未入名单的后台任务也取消（不改名单）
                self.cancel_all_background()
            else:
                self.cancel_all_subagents()
                for sid, entry in list(entries.items()):
                    if entry.get("status") not in ("running", "background"):
                        continue
                    tid = str(entry.get("task_id") or "")
                    if tid:
                        self.cancel_background(tid, flush=False)
                    cancelled_ids.append(sid)
                    entry["status"] = "cancelled"
                    entry["ended_at"] = now
                    entry["updated_at"] = now
                    entry["steer_pending"] = []
                self.cancel_all_background()
                self.cancel_all_pending()
            if cancelled_ids:
                self._save_roster(data)
        return {"scope": scope_norm, "cancelled_ids": cancelled_ids,
                "count": len(cancelled_ids)}

    # ---- 工具后端：wait / steer ---------------------------------------
    def subagent_wait(self, subagent_id: str, timeout_ms: int | None = None) -> str:
        try:
            sid, entry = self._entry_or_raise(subagent_id)
        except ValueError as exc:
            return f"错误: {exc}"
        display = self._display_entry(entry)
        tid = str(entry.get("task_id") or "")
        runner = self._deps.background_runner
        task = None
        if tid and runner is not None:
            getter = getattr(runner, "get", None)
            if callable(getter):
                task = getter(tid)
        if task is not None:
            if getattr(task, "status", None) == "running":
                return self.wait_background(tid, timeout_ms, display_id=sid)
            _res = self.wait_background(tid, timeout_ms, display_id=sid)
            if _res != "(无结果)":
                return _res
        return self._status_line(display)

    def _status_line(self, display: dict) -> str:
        sid = display.get("subagent_id")
        st = display.get("display_status")
        parts = [f"子代理 {sid} 当前状态: {st}"]
        if display.get("label"):
            parts.append(f"标签: {display['label']}")
        if display.get("result_summary"):
            parts.append(f"摘要: {display['result_summary']}")
        if display.get("error"):
            parts.append(f"错误: {display['error']}")
        if st == "adopted":
            parts.append("（adopted 中性条目——可用 subagent 以 subagent_id 续接）")
        elif st in ("interrupted", "unknown"):
            parts.append("（stale——不自动续跑）")
        elif st in ("completed", "error", "denied", "cancelled", "timeout"):
            parts.append("（终态）")
        elif st in ("running",):
            parts.append("（前台同步运行中）")
        return " | ".join(parts)

    def subagent_steer(self, subagent_id: str, message: str) -> str:
        text = str(message or "").strip()
        if not text:
            raise ValueError("message 参数为空")
        with self._roster_lock:
            data = self._load_roster()
            sid, entry = self._entry_or_raise(subagent_id, data=data)
            display = self._display_entry(entry)
            stored = entry.get("status")
            tid = str(entry.get("task_id") or "")
            if stored != "background" or not self._live_background(entry):
                raise ValueError(
                    f"子代理 {sid} 当前状态 {display['display_status']}，"
                    f"不可转向——请用 subagent 续接（subagent_id={sid}）")
            ok = bool(self.steer_background(tid, text))
            if not ok:
                raise ValueError(f"子代理 {sid} 不可转向（后台任务不可用）")
            pending = list(entry.get("steer_pending") or [])
            pending.append(text)
            entry["steer_pending"] = pending
            entry["updated_at"] = _now()
            self._save_roster(data)
        return (f"已投递转向指令: {sid}（若子代理仍在运行，"
                f"将在下一模型轮次生效）")

    # ---- 工具后端：create / resume / background / delete -------------
    def subagent_create(self, task: str, subagent_type: str | None = None,
                        **kwargs: Any) -> Any:
        return self.run_subagent(task, subagent_type, **kwargs)

    def subagent_resume(self, subagent_id: str, task: str,
                        subagent_type: str | None = None,
                        **kwargs: Any) -> Any:
        sid, entry = self._entry_or_raise(subagent_id)
        if subagent_type is None:
            t = str(entry.get("type") or "")
            if t and t != "adopted" and t in getattr(self._policy, "configs", {}):
                subagent_type = t
        kwargs.pop("subagent_id", None)
        kwargs.pop("fresh_id", None)
        label = kwargs.pop("label", None)
        eff_label = (normalize_subagent_label(label, allow_none=False)
                     if label is not None else (entry.get("label") or None))
        if kwargs.get("persistent") is None:
            kwargs["persistent"] = True
        return self.run_subagent(task, subagent_type,
                                 subagent_id=sid, fresh_id=False,
                                 label=eff_label, **kwargs)

    def subagent_background(self, task: str, subagent_type: str | None = None,
                            depends_on: str | None = None,
                            **kwargs: Any) -> dict:
        dep_tid = None
        dep_id = None
        if depends_on:
            try:
                dep_id, dep_entry = self._entry_or_raise(depends_on)
            except ValueError:
                raise ValueError(
                    f"depends_on 必须是当前名单中的后台子代理: "
                    f"{str(depends_on).strip()}（不在当前名单）")
            if dep_entry.get("status") != "background" or not dep_entry.get("task_id"):
                raise ValueError(
                    f"depends_on 必须是当前名单中的后台子代理: {dep_id}"
                    f"（当前状态 {self._display_entry(dep_entry)['display_status']}）")
            dep_tid = str(dep_entry["task_id"])
        kwargs.pop("background", None)
        kwargs.pop("depends_on", None)
        return self._submit_background(
            task, subagent_type, depends_on_task=dep_tid,
            depends_on_display=dep_id, **kwargs)

    def subagent_delete(self, subagent_id: str, *, force: bool = False,
                        cascade: bool = False) -> dict:
        with self._roster_lock:
            data = self._load_roster()
            sid, entry = self._entry_or_raise(subagent_id, data=data)
            if entry["status"] == "running" and self._live_running(sid):
                raise ValueError(f"子代理运行中，拒绝 delete: {sid}")
            if entry["status"] == "background" and self._live_background(entry):
                raise ValueError(f"子代理后台任务运行中，拒绝 delete: {sid}")
            if self._session_lease_held(sid):
                raise ValueError(f"子代理会话持写租约，拒绝 delete: {sid}")
        loaded = None
        if self._deps.session_mgr is not None:
            loaded = self._load_child_record(sid)
        if loaded is None:
            raise ValueError(
                f"子会话不存在: {sid}（悬空条目请用 subagent_remove 清理名单）")
        mgr = self._deps.session_mgr
        deleted = False
        deleter = getattr(mgr, "delete", None)
        if callable(deleter):
            deleted = bool(deleter(sid))
        if not deleted:
            raise ValueError(f"会话删除失败: {sid}")
        with self._roster_lock:
            data = self._load_roster()
            data["entries"].pop(sid, None)
            self._save_roster(data)
        return {"subagent_id": sid, "deleted": True, "cascade": bool(cascade),
                "force": bool(force)}

    # ---- 内部写回钩子（run_subagent/background/driver 调用） ----------
    def _roster_on_start(self, subagent_id: str, cfg: Any, *, mode: str,
                         depth: int, max_turns: int, label: str | None) -> None:
        now = _now()
        with self._roster_lock:
            data = self._load_roster()
            entries = data["entries"]
            entry = entries.get(subagent_id)
            stored_status = "background" if mode == "background" else "running"
            if entry is None:
                entry = {
                    "subagent_id": subagent_id,
                    "type": str(getattr(cfg, "name", "subagent") or "subagent"),
                    "label": label or "",
                    "depth": int(depth or 1),
                    "mode": mode,
                    "status": stored_status,
                    "task_id": None,
                    "created_at": now,
                    "started_at": now,
                    "updated_at": now,
                    "ended_at": None,
                    "max_turns": int(max_turns or 0),
                    "progress": _empty_progress(available=True,
                                                max_turns=max_turns),
                    "usage": None,
                    "cost": None,
                    "result_summary": "",
                    "error": "",
                    "steer_pending": [],
                    "cancel_residual": "",
                    "persistent": True,
                    "created_by": self._parent_session_id(),
                }
                entries[subagent_id] = entry
            else:
                entry["type"] = str(getattr(cfg, "name", "subagent") or "subagent")
                if label:
                    entry["label"] = label
                entry["depth"] = int(depth or 1)
                entry["mode"] = mode
                entry["status"] = stored_status
                if mode != "background":
                    entry["task_id"] = None
                entry["started_at"] = now
                entry["updated_at"] = now
                entry["ended_at"] = None
                entry["max_turns"] = int(max_turns or 0)
                entry["progress"] = _empty_progress(
                    available=True, max_turns=max_turns)
                entry["usage"] = None
                entry["cost"] = None
                entry["result_summary"] = ""
                entry["error"] = ""
                entry["steer_pending"] = []
                entry["cancel_residual"] = ""
            self._save_roster(data)

    def _roster_on_progress(self, subagent_id: str, snapshot: dict) -> None:
        with self._roster_lock:
            data = self._load_roster()
            entry = data["entries"].get(subagent_id)
            if entry is None:
                return
            entry["progress"] = _progress_snapshot_fields(snapshot)
            entry["updated_at"] = _now()
            self._save_roster(data)

    def _roster_on_finish(self, subagent_id: str, result: Any, *,
                          label: str | None = None,
                          progress: dict | None = None) -> None:
        status_map = {
            "ok": "completed", "error": "error", "denied": "denied",
            "cancelled": "cancelled", "timeout": "timeout",
        }
        now = _now()
        incoming_status = status_map.get(
            str(getattr(result, "status", "") or ""), "error")
        with self._roster_lock:
            data = self._load_roster()
            entry = data["entries"].get(subagent_id)
            if entry is None:
                return
            # 终态单调：已有终态不得被迟到/后续结果覆写（取消后 ok 不得
            # 改 completed；error 不得被 cancelled 覆写等）。
            prev_status = str(entry.get("status") or "")
            if (prev_status in ROSTER_TERMINAL_STATUSES
                    and prev_status != incoming_status):
                entry["status"] = prev_status
            else:
                entry["status"] = incoming_status
            entry["ended_at"] = now
            entry["updated_at"] = now
            if label:
                entry["label"] = label
            out = str(getattr(result, "output", "") or "")
            summary = str(getattr(result, "summary", "") or "").strip()
            if not summary:
                summary = out.splitlines()[0] if out else ""
            if incoming_status == "completed":
                entry["result_summary"] = _bounded_text(summary or out, 300)
                entry["error"] = ""
            else:
                entry["error"] = _bounded_text(out or summary, 300)
                if not entry["result_summary"]:
                    entry["result_summary"] = _bounded_text(summary, 300)
            usage = getattr(result, "usage", None)
            if usage is not None:
                try:
                    if hasattr(usage, "to_dict"):
                        usage = usage.to_dict()
                except Exception:                               # noqa: BLE001
                    usage = None
            entry["usage"] = usage if isinstance(usage, dict) else None
            cost = getattr(result, "cost", None)
            entry["cost"] = copy.deepcopy(cost) if isinstance(cost, dict) else None
            if isinstance(progress, dict):
                entry["progress"] = _progress_snapshot_fields(progress)
            else:
                prog = entry.get("progress") or _empty_progress(available=True)
                prog["progress_available"] = False
                prog["last_error"] = entry["error"] if entry["status"] == "error" else ""
                entry["progress"] = prog
            entry["steer_pending"] = []
            self._save_roster(data)

    def _roster_on_error(self, subagent_id: str, message: str) -> None:
        now = _now()
        with self._roster_lock:
            data = self._load_roster()
            entry = data["entries"].get(subagent_id)
            if entry is None:
                return
            if entry.get("status") not in ROSTER_TERMINAL_STATUSES:
                entry["status"] = "error"
                entry["ended_at"] = now
                entry["updated_at"] = now
                entry["error"] = _bounded_text(message, 300)
                entry["steer_pending"] = []
                self._save_roster(data)

    def _roster_sync_steer_pending(self, subagent_id: str,
                                   pending: list[str]) -> None:
        with self._roster_lock:
            data = self._load_roster()
            entry = data["entries"].get(subagent_id)
            if entry is None:
                return
            entry["steer_pending"] = list(pending)
            entry["updated_at"] = _now()
            self._save_roster(data)
