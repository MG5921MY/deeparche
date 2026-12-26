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

from typing import Any

from deeparche.core.event_window import DEFAULT_PAGE_LIMIT

#: 子代理持久化展示尾页的读取哨兵（只用于 page_before 比较，不写盘）。
_MAX_SEQ = 2 ** 62

#: 本层兜底条数（见模块 docstring——**不是配置面**：配置面是 `[tools]`
#: 两个同名键，经 ToolLimits 由 builtin 显式注入生效值）。
#: 2026-10-19（用户裁定）：与 ToolLimits 同步放宽（50→200 / 30→100）。
_SESSION_LIMIT_FALLBACK = 200
_LIST_LIMIT_FALLBACK = 100


from deeparche.core.loop import AgentLoop
from deeparche.orch.subagent_config import (
    _session_name,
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

    def rebind(self, parent_loop: AgentLoop) -> None:
        """重绑父循环（/sessions resume 会重建 loop 实例——manager 引用需跟随）。

        Args:
            parent_loop: 新的父 AgentLoop（继承源切换）

        R4-2 2026-09-18：frozen deps → replace 派生（只改 parent_loop；
        其余协作者/环境字段保持不变）。
        """
        from dataclasses import replace
        self._deps = replace(self._deps, parent_loop=parent_loop)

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

    def set_parent_session_id(self, sid: str) -> None:
        """更新父会话 id（2026-08-16 有状态子代理——/sessions resume 恢复主会话或
        续接（`--exec "/sessions resume all <id>"`）后，子代理所有权基准跟随切换）。R4-2：replace 派生。"""
        from dataclasses import replace
        # P3 2C：根 manager 重绑——自身 id 同步跟随（若此前等于旧父值）
        _old = self._deps.parent_session_id
        self._deps = replace(
            self._deps, parent_session_id=sid,
            session_id=(sid if (not self._deps.session_id
                                or self._deps.session_id == _old)
                        else self._deps.session_id))

    def _can_access_child(self, cp: dict) -> bool:
        """会话树访问授权（P3 2C fail-closed）。

        允许：直接创建者（parent == 本会话 id）或祖先（本会话 id ∈ lineage）。
        兄弟（同根不同分支）与无关会话一律拒绝。缺字段的旧会话回落
        parent 等值核对；本会话 id 为空 ⇒ 拒绝（fail-closed）。
        """
        me = str(self._deps.session_id or self._deps.parent_session_id or "")
        if not me:
            return False
        if str(cp.get("parent") or "") == me:
            return True
        return me in tuple(cp.get("lineage") or ())

    def _load_child_record(self, subagent_id: str):
        """子代理会话记录（P4：唯一真源 events.jsonl；Phase A 窗口/UNBOUNDED）。"""
        loader = getattr(self._deps.session_mgr, "load_window", None)
        if not callable(loader):
            raise TypeError(
                "SessionStore 必须实现 load_window(session_id)；"
                "旧存储不支持 load 回退")
        return loader(subagent_id)

    def _load_resumable_state(self, subagent_id, do_persist, fresh_id):
        """续接装载段：所有权核对 + 历史消息载入。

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
                    f"子代理会话不存在: {subagent_id}（软失败——"
                    f"可换新子代理或检查 id）")
            checkpoint = loaded.get("checkpoint") or {}
            if (checkpoint.get("agent_type") != "subagent"
                    or checkpoint.get("parent")
                    != (self._deps.session_id
                        or self._deps.parent_session_id)):
                self._raise_deny(
                    "denied",
                    f"子代理会话 {subagent_id} 不属于当前会话"
                    f"（所有权拒绝——只有创建它的父会话可续接）")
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
        if label:
            # 2026-09-10：label 优先级——直接作为会话名（省一次标题 LLM 调用）
            _saved_name = label
        elif not loaded:
            # 会话名（LLM 生成 ≤20 字标题——失败静默；空串保持既有名）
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
        _owner = self._deps.session_id or self._deps.parent_session_id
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
            "root": (self._deps.root_session_id or _owner),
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

    def session_info(self, subagent_id: str, query: str = "",
                     limit: int = _SESSION_LIMIT_FALLBACK,
                     offset: int = 0) -> str:
        """会话信息查询（尾页/检索；不声称完整历史）。

        按 subagent_id 查落盘会话——parent 所有权核对（同续接语义——
        不属于当前父会话 → 可感知拒绝——安全边界）——返回会话元数据
        （id/类型/名称/消息数/状态/用量）+ **当前可见尾页**或检索命中
        片段（limit 截断）。只读（不修改会话）。

        `load_window` 对压缩会话只返回尾页；`windowed`/`compaction_index`
        均来自 loaded，不能把 tail 冒充完整历史。完整历史读取走
        EventJournal 的 history_page/分页迭代；本函数不构造全量列表。

        Args:
            subagent_id: 子代理会话 id（subagent 返回的 session 属性值）
            query: 可选检索关键词（仅命中当前可见尾页的 content/name）
            limit: 返回消息条数上限（**None = 调用方未注入 ⇒ 不限**；
                0/负数同义——平台统一 `0 = 不限制` 语义）

        Returns:
            可读文本（错误/拒绝为明确提示）
        """
        if self._deps.session_mgr is None:
            return "错误: 会话管理器不可用"
        loaded = self._load_child_record(subagent_id)
        if loaded is None:
            return f"错误: 会话不存在: {subagent_id}"
        cp = loaded.get("checkpoint") or {}
        if cp.get("agent_type") != "subagent":
            return f"错误: {subagent_id} 不是子代理会话"
        if not self._can_access_child(cp):
            return (f"已拒绝: 会话 {subagent_id} 不属于当前会话树"
                    f"（fail-closed——兄弟互斥；只有创建者/祖先可访问）")
        meta = loaded.get("meta") or {}
        cost = loaded.get("cost_data") or {}
        _total = cost.get("total") or {}
        _name = getattr(meta, "name", "") or (meta.get("name") if isinstance(meta, dict) else "") or ""
        _count = getattr(meta, "message_count", 0) or 0
        _estimate = bool(getattr(meta, "count_is_estimate", False))
        _count_text = (f"~{_count}" if _estimate and _count >= 0
                       else str(_count or len(loaded.get("transcript") or [])))
        _compaction_index = int(loaded.get("compaction_index") or 0)
        _scope = "tail" if loaded.get("windowed") else "full"
        _scope_text = (
            f"尾页（compaction_index={_compaction_index}；旧页用 history_page）"
            if _scope == "tail" else "完整（显式 UNBOUNDED）")
        head = (
            f"会话: {subagent_id} | 类型: {cp.get('agent', '?')} | "
            f"名称: {_name or '（未命名）'} | "
            f"消息数: {_count_text} | 范围: {_scope_text} | "
            f"状态: {cp.get('status', '?')}")
        if _total:
            head += (f" | 用量: {_total.get('input_tokens', 0):,} in / "
                     f"{_total.get('output_tokens', 0):,} out")
        lines = [head]
        # 条数上限：调用方未注入（None）或显式 0/负数 ⇒ 0 = 不限（平台统一语义）
        cap = limit if limit and limit > 0 else 0  # 2026-09-13；None 见 docstring
        # 2026-11-13（OUT-000233）：消息/命中分页——先取全量（受限于会话大小），
        # 再用 offset/limit 切片；total/page/remaining 由页脚如实给出。
        page_offset = max(0, int(offset or 0))
        from deeparche.orch.transcript import turn_dicts
        messages = turn_dicts(loaded.get("transcript") or [])
        if query:
            q = str(query).lower()
            hits = [m for m in messages
                    if q in str(m.get("content") or "").lower()
                    or q in str(m.get("name") or "").lower()]
            if not hits:
                return head + "\n（检索无命中——范围=当前尾页；完整历史用 history_page）"
            page = (hits[page_offset:page_offset + cap] if cap
                    else hits[page_offset:])
            if not page:
                return head + (f"\n（offset={page_offset} 超出检索命中范围"
                               f"——共 {len(hits)} 条）")
            for m in page:
                lines.append(f"[{m.get('role')}] {str(m.get('content') or '')[:300]}")
            remaining = max(0, len(hits) - page_offset - len(page))
            if remaining or page_offset:
                lines.append(f"…（检索共 {len(hits)} 命中——本页 {len(page)} 条"
                             f"（offset={page_offset}）；剩余 {remaining}；"
                             + (f"继续 offset={page_offset + len(page)}"
                                if remaining else "已到末尾") + "）")
        else:
            page = (messages[page_offset:page_offset + cap] if cap
                    else messages[page_offset:])
            if not page:
                return head + (f"\n（offset={page_offset} 超出消息范围"
                               f"——共 {len(messages)} 条）")
            for m in page:
                content = str(m.get("content") or "")
                if m.get("role") == "assistant" and m.get("tool_calls"):
                    content = "tool_calls: " + ", ".join(
                        tc.get("function", {}).get("name", "?")
                        for tc in m["tool_calls"])
                lines.append(f"[{m.get('role')}] {content[:300]}")
            remaining = max(0, len(messages) - page_offset - len(page))
            if remaining or page_offset or _scope == "tail":
                lines.append(f"…（当前可见尾页共 {len(messages)} 条——本页 {len(page)} 条"
                             f"（offset={page_offset}）；剩余 {remaining}；"
                             + (f"继续 offset={page_offset + len(page)}"
                                if remaining else "已到末尾") + "）")
        return "\n".join(lines)

    def _iter_active_rows(self) -> list[dict]:
        """本 manager 的**整棵活跃子树**行（树只读视图；兄弟不可见）。"""
        rows: list[dict] = []

        def visit(owner: Any, indent: int, seen: set[int]) -> None:
            if id(owner) in seen:
                return
            seen.add(id(owner))
            with owner._active_lock:
                items = list(owner._active.items())
            parent = str(getattr(owner._deps, "session_id", "")
                         or getattr(owner._deps, "parent_session_id", "") or "")
            root = str(getattr(owner._deps, "root_session_id", "") or parent)
            for sid, info in items:
                rows.append({
                    "subagent_id": sid,
                    "type": info.get("type", "?"),
                    "depth": info.get("depth", 1),
                    "tools": len(info["loop"].tools.list_all())
                    if info.get("loop") is not None else 0,
                    "parent": parent,
                    "root": root,
                    "indent": indent,
                })
                sub = info.get("sub_manager")
                if sub is not None:
                    visit(sub, indent + 1, seen)

        visit(self._manager, 0, set())
        return rows

    def _list_persistent_subagents(self, subagent_type: str = "") -> list[dict]:
        """可续接持久子代理会话概览（FileSessionStore——checkpoint 过滤）。

        FileSessionStore.list_sessions 无 agent_type 维度——逐个 load 检查
        checkpoint.agent_type=="subagent"（规模=落盘会话数——可控）；
        parent 所有权核对（只列当前父会话可续接的——同续接语义）。
        S3：返回树行（parent/root/lineage/depth），active/persistent 同一树口径。
        """
        if self._deps.session_mgr is None:
            return []
        out: list[dict] = []
        try:
            for meta in self._deps.session_mgr.list_sessions():
                sid = getattr(meta, "session_id", "")
                if not str(sid).startswith("sub-"):
                    continue  # 子代理会话命名前缀（sub-<parent8>-N）
                loaded = self._load_child_record(sid)
                if not loaded:
                    continue
                cp = loaded.get("checkpoint") or {}
                if cp.get("agent_type") != "subagent":
                    continue
                # P3 2C：fail-closed——只有创建者/祖先可见（兄弟互斥）
                if not self._can_access_child(cp):
                    continue
                if subagent_type and cp.get("agent") != subagent_type:
                    continue
                meta2 = loaded.get("meta") or {}
                lineage = tuple(cp.get("lineage") or ())
                out.append({
                    "subagent_id": str(sid),
                    "name": getattr(meta2, "name", "") or "",
                    "count": getattr(meta2, "message_count", 0) or 0,
                    "parent": str(cp.get("parent") or ""),
                    "root": str(cp.get("root") or ""),
                    "lineage": lineage,
                    "depth": max(1, len(lineage)),
                    "indent": max(0, len(lineage) - 1),
                })
        except Exception:
            pass  # 列表失败不阻断（只读工具——容错）
        out.sort(key=lambda r: (r["depth"], r["subagent_id"]))
        return out

    def list_subagents(self, filter_: str = "active", subagent_type: str = "",
                       limit: int = _LIST_LIMIT_FALLBACK,
                       offset: int = 0, view: str = "flat") -> str:
        """智能体列表（管理工具族入口；S3 树口径 + tree/flat）。

        - filter=active：本 manager **整棵子树**的运行中子代理 + 后台任务
        - filter=persistent：本 manager 子树内可续接持久会话（祖先可见）
        - filter=all：两者合并
        - view=tree：按 parent/root/depth 缩进展示；flat：逐行平铺
        - subagent_type 过滤；limit/offset 分页
        """
        lines = []
        # 条数上限：None（未注入）/0/负数 ⇒ 0 = 不限（平台统一语义）
        cap = limit if limit and limit > 0 else 0  # 2026-09-13；None 见 docstring
        page_offset = max(0, int(offset or 0))
        tree = str(view or "flat").lower() == "tree"
        if str(view or "flat").lower() not in ("flat", "tree"):
            lines.append("错误: view 参数应为 flat/tree")
            return "\n".join(lines)
        # 配额头部（2026-08-19 阶段4——资源状态可见——拒绝时上限自描述）
        lines.append(
            f"配额: {len(self.list_active())}/{self._policy.max_concurrent or '∞'} 并发"
            f"——{self.total_calls}/{self._policy.max_total or '∞'} 总数")
        want_active = filter_ in ("active", "all")
        want_persistent = filter_ in ("persistent", "all")
        if want_active:
            active = self._iter_active_rows()
            bg = self.iter_background_tasks()
            if subagent_type:
                active = [a for a in active if a.get("type") == subagent_type]
            if tree:
                _root = str(getattr(self._deps, "root_session_id", "")
                            or getattr(self._deps, "session_id", "")
                            or getattr(self._deps, "parent_session_id", "") or "-")
                lines.append(f"[运行中树] root={_root}")
            if (cap and len(active) > cap) or page_offset:
                lines.append(f"运行中分页: 共 {len(active)}｜offset={page_offset}"
                             f"｜页大小={cap or '不限'}")
            page_active = (active[page_offset:page_offset + cap] if cap
                           else active[page_offset:])
            for a in page_active:
                _prefix = ("  " * int(a.get("indent", 0)) + "└─ ") if tree else ""
                lines.append(
                    f"{_prefix}[运行中] {a['subagent_id']} | 类型: {a.get('type', '?')} | "
                    f"深度: {a.get('depth', 1)} | 工具: {a.get('tools', 0)}"
                    f" | parent: {a.get('parent', '') or '-'}"
                    f" | root: {a.get('root', '') or '-'}")
            remaining = max(0, len(active) - page_offset - len(page_active))
            if remaining or page_offset:
                lines.append(f"…（运行中共 {len(active)}——本页 {len(page_active)} 条"
                             f"（offset={page_offset}）；剩余 {remaining}；"
                             + (f"继续 offset={page_offset + len(page_active)}"
                                if remaining else "已到末尾") + "）")
            page_bg = (bg[page_offset:page_offset + cap] if cap
                       else bg[page_offset:])
            if page_bg:
                if tree:
                    lines.append("[后台任务] " + ", ".join(
                        (f"{tid}（owner: {owner or '-'}）" if owner else tid)
                        for owner, tid, _lbl in page_bg))
                else:
                    lines.append(f"[后台任务] {', '.join(t for _o, t, _l in page_bg)}")
            if not page_active and not page_bg:
                lines.append(("（无运行中子智能体）"
                              if not active and not bg
                              else f"（offset={page_offset} 超出运行中范围）"))
        if want_persistent and self._deps.session_mgr is not None:
            subs = self._list_persistent_subagents(subagent_type)
            if subs:
                if tree:
                    _root = str(getattr(self._deps, "root_session_id", "")
                                or getattr(self._deps, "session_id", "")
                                or getattr(self._deps, "parent_session_id", "") or "-")
                    lines.append(f"[持久树] root={_root}")
                if (cap and len(subs) > cap) or page_offset:
                    lines.append(f"持久分页: 共 {len(subs)}｜offset={page_offset}"
                                 f"｜页大小={cap or '不限'}")
                page_subs = (subs[page_offset:page_offset + cap] if cap
                             else subs[page_offset:])
                for r in page_subs:
                    _prefix = ("  " * int(r.get("indent", 0)) + "└─ ") if tree else ""
                    _extra = (f" | parent: {r.get('parent') or '-'}"
                              f" | root: {r.get('root') or '-'}"
                              f" | 深度: {r.get('depth', 1)}") if tree else ""
                    lines.append(
                        f"{_prefix}[持久] {r['subagent_id']} | "
                        f"{r.get('name') or '（未命名）'} | {r.get('count', 0)} 条消息"
                        f"（subagent_id 可续接）{_extra}")
                remaining = max(0, len(subs) - page_offset - len(page_subs))
                if remaining or page_offset:
                    lines.append(f"…（持久共 {len(subs)}——本页 {len(page_subs)} 条"
                                 f"（offset={page_offset}）；剩余 {remaining}；"
                                 + (f"继续 offset={page_offset + len(page_subs)}"
                                    if remaining else "已到末尾") + "）")
            else:
                lines.append("（无可续接持久子智能体）")
        if not want_active and not want_persistent:
            lines.append("错误: filter 参数应为 active/persistent/all")
        return "\n".join(lines)
