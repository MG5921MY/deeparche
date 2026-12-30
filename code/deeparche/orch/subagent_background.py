"""subagent_background —— subagent.py 拆分（批 A，纯搬运）。

由 subagent.py 提取的 SubAgentBackgroundService（Phase 5 组合化）：方法与实现零改动；
SubAgentManager 通过多继承组合本 mixin（对外符号与行为不变）。

pytest/回归锚点：tests/test_subagent.py、test_subagent_persistence.py。
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable

# D2（2026-10-16）：用户通道**注入文案**单源解析器——本层只持内置默认 +
# 取用（覆盖表经 `SubAgentPolicy.inject_messages` 显式传入，orch 不读配置）。
from deeparche.core.inject_texts import inject_text

# T7（2026-10-06）：依赖不满足时的结果信封数据源——与 run_subagent 同类型
# （`format_result` 是格式化单源）。
from deeparche.orch.subagent_config import (
    SubAgentResult,
    normalize_subagent_label,
)

# 子代理结果信封的 status 属性（`core/subagent_result.py::format_subagent_result`
# 是唯一生产方；T7 依赖门据此读"任务虽 done、子代理本身失败"这一态）。
_ENVELOPE_STATUS_RE = re.compile(r'\s*<subagent_result\s+status="([^"]*)"')


def _envelope_status(text: Any) -> str | None:
    """读后台任务结果信封的 status（**机械解析**——无信封 ⇒ None）。"""
    m = _ENVELOPE_STATUS_RE.match(str(text or ""))
    return m.group(1) if m else None


class _SubAgentProgress:
    """后台子代理**进度快照**（T2 2026-10-04——线程安全；**不进会话前缀**）。

    消费方：`status_background(task_id, structured=True)`（主代理按需查）。
    更新方：`_drive` 的轮级钩子（工具调用/轮收尾）——**只写本对象**，
    不触碰 context / system / tools 字节（缓存不变式 I2）。

    字段（design F2）：turns_used / max_turns / current_action /
    tool_calls_count / tokens / cost / elapsed_ms / status / last_error。
    """

    def __init__(self, subagent_id: str = "", max_turns: int = 0) -> None:
        self._lock = threading.Lock()
        self.subagent_id = str(subagent_id or "")
        self.status = "running"
        self.turns_used = 0
        self.max_turns = int(max_turns or 0)
        self.current_action = ""
        self.tool_calls_count = 0
        self.tokens = {"input": 0, "output": 0, "cache_read": 0}
        self.started_at = time.time()
        self.last_error = ""
        # T2：成本 tracker（同源——与 subagent_session 的既有用量一致，
        # **不新建第二本账**；None = 未绑定 → cost 用本地累加值）
        self._tracker: Any = None

    def attach_tracker(self, tracker: Any) -> None:
        """绑定子代理的既有 CostTracker（成本单源）。"""
        with self._lock:
            self._tracker = tracker

    # ---- 更新（加锁；调用方来自子代理线程）----

    def note_action(self, action: str) -> None:
        """记录"当前动作"（工具名+参数摘要）并递增工具调用计数。"""
        with self._lock:
            self.current_action = str(action or "")
            self.tool_calls_count += 1

    def note_turn(self, usage: Any = None) -> None:
        """**每次 LLM 调用**恰一次（usage 事件——该次增量）：轮次 +1 + 累加 token。

        T2 修正（P1）：挂 `usage` 事件（`core/loop.py:695`——每次 LLM 调用
        恰一次、值为该次**增量**），**不再挂 `done`**——`done` 一条
        `run_stream` 至多一次且 usage 为**整条 run 的累计值**（工具轮不产
        done）⇒ 轮数与运行中 token 都会失真。
        """
        with self._lock:
            self.turns_used += 1
            if usage is not None:
                for attr, key in (("input_tokens", "input"),
                                  ("output_tokens", "output"),
                                  ("cache_read_tokens", "cache_read")):
                    try:
                        self.tokens[key] += int(getattr(usage, attr, 0) or 0)
                    except Exception:  # noqa: BLE001 —— usage 形状异常不阻断
                        continue

    def set_max_turns(self, n: Any) -> None:
        """绑定**生效** max_turns（`sub_loop.max_turns`——工具参数 > 类型配置
        > 全局 > 0）。**不是工具参数原样**——否则"0（不限）"与真实上限矛盾，
        且 turns_used 与它必须**同一把尺**。"""
        with self._lock:
            self.max_turns = int(n or 0)

    def mark(self, status: str, error: str = "") -> None:
        with self._lock:
            self.status = str(status or "")
            if error:
                self.last_error = str(error)

    def snapshot(self) -> dict:
        """快照（T2 修正：**运行中 cost = null**；终态取既有 tracker 数字）。"""
        with self._lock:
            # 终态才出数字；**成本单源 = 既有 tracker**（无 tracker ⇒ 保持 null
            # ——不伪造 0；P3：删除本地累加字段，回退路径已无意义）
            cost = None
            if self.status != "running" and self._tracker is not None:
                try:
                    cost = round(float(self._tracker.total_cost), 6)
                except Exception:  # noqa: BLE001 —— tracker 形状异常 ⇒ null
                    cost = None
            return {
                "progress_available": True,
                "status": self.status,
                "subagent_id": self.subagent_id,
                "turns_used": self.turns_used,
                "max_turns": self.max_turns,
                "current_action": self.current_action,
                "tool_calls_count": self.tool_calls_count,
                "tokens": dict(self.tokens),
                "cost": cost,
                "elapsed_ms": int((time.time() - self.started_at) * 1000),
                "last_error": self.last_error,
            }


class SubAgentBackgroundService:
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

    def run_subagent_background(
        self,
        task: str,
        subagent_type: str | None = None,
        confirm_handler: Callable[[Any], str] | None = None,
        subagent_id: str | None = None,
        persistent: bool | None = None,
        hooks: bool = True,
        provider: str | None = None,
        model: str | None = None,
        thinking_effort: str | None = None,
        max_turns: int | None = None,
        label: str | None = None,
        only_tools: list | None = None,
        exclude_tools: list | None = None,
        depends_on: str | None = None,
    ) -> str:
        """后台执行子代理（低层 API：返回 task_id；管理协议走 subagent_background）。"""
        info = self._submit_background(
            task, subagent_type, confirm_handler=confirm_handler,
            subagent_id=subagent_id, persistent=persistent, hooks=hooks,
            provider=provider, model=model, thinking_effort=thinking_effort,
            max_turns=max_turns, label=label, only_tools=only_tools,
            exclude_tools=exclude_tools, depends_on=depends_on)
        return str(info["task_id"])

    def _submit_background(
        self,
        task: str,
        subagent_type: str | None = None,
        confirm_handler: Callable[[Any], str] | None = None,
        subagent_id: str | None = None,
        persistent: bool | None = None,
        hooks: bool = True,
        provider: str | None = None,
        model: str | None = None,
        thinking_effort: str | None = None,
        max_turns: int | None = None,
        label: str | None = None,
        only_tools: list | None = None,
        exclude_tools: list | None = None,
        depends_on: str | None = None,
        depends_on_task: str | None = None,
        depends_on_display: str | None = None,
    ) -> dict:
        """后台执行子代理——立即返回 task_id（不阻塞父循环）。

        设计（用户决策 2026-08-03）：异步子代理与工具后台统一容器
        （BackgroundRunner）——主 agent 完成前等待活跃任务完成并注入结果
        （loop done 前 wait_all），不允许子代理空悬或被强制关闭；
        用户可 Ctrl+C 主动取消。结果/usage 处理与同步 run_subagent 一致。

        T7 依赖编排（2026-10-06）：`depends_on=<task_id>` ⇒ 子代理**线程
        开头**阻塞等依赖终态（`BackgroundRunner.wait_one`——复用既有等待
        原语，**不新增机制**），依赖**成功完成**才真正启动子代理。处置一律
        **显式**（不静默照常启动）：

        - 依赖失败/被取消 ⇒ 返回 `<subagent_result status="error">`（正文
          点明**依赖是谁 + 它是什么状态**）——**不启动**子代理；
        - 等待超时 ⇒ 同上（正文含"依赖等待超时"/超时上限）；等待上限 =
          既有 `[subagent] wait_timeout_ms`（缺省 1 小时；0 = 无限——
          **不新增工具参数**）；
        - 依赖不存在（id 从未提交）⇒ 同上，立即失败（不空等）；
        - 环（自依赖 / A→B→A）⇒ **提交期**由 core 拒绝
          （`DependencyCycleError`——不建任务、不起线程）；
        - 缺省（不传）⇒ 行为**逐字节不变**。

        Args:
            task: 子任务描述
            subagent_type: 子代理类型（None = 第一个配置）
            confirm_handler: confirm 决策回调（None = 默认拒绝）
            depends_on: 依赖的后台任务 id（缺省 None = 无依赖）

        Returns:
            后台任务 id（占位文本引用；完成后自动注入）

        Raises:
            RuntimeError: 未配置 BackgroundRunner（后台不可用）
            DependencyCycleError: `depends_on` 成环（提交被拒——未建任务）
        """
        if self._deps.background_runner is None:
            raise RuntimeError("后台执行不可用（未配置 BackgroundRunner）")
        # 创建闸（enabled/max_depth）：早于 sid 分派/依赖等待/后台任务提交——
        # 被禁用或到深度上限时不建任务、不耗配额。工具层先行返回 denied 信封；
        # 本处是直接 API 调用的 fail-visible 兜底。
        denial = self.creation_denial()
        if denial is not None:
            raise PermissionError(denial)
        # T7（2026-10-06）：依赖任务 id（单依赖——空白 = 无依赖；缺省路径
        # 与先前逐字节一致：dep is None ⇒ 不建依赖边、不做任何等待）
        dep = str(depends_on_task or depends_on or "").strip() or None
        if dep and depends_on_task is None:
            # 低层 API 兼容：允许传名单 subagent_id（映射 entry.task_id）
            try:
                _dep_entry = self._roster_entry_or_raise(dep)
            except ValueError:
                _dep_entry = None
            if _dep_entry is not None and _dep_entry.get("task_id"):
                dep = str(_dep_entry["task_id"])
        # 2026-08-18（死锁可终止）：提交前确定 sid（None → 自动生成——
        # run_subagent 显式指定保留）——cancel_callback 闭包捕获：取消时
        # 级联该子代理 loop.cancel（LLM 流即时中断——线程收敛——释放
        # 并发锁）。此前 subagent_cancel 纯软标记（status=error）不中断
        # 线程——死锁子代理（LLM 挂起）占用 max_concurrent 锁——新子代理
        # 无法启动——一直拖着
        #
        # 2026-08-18 修复（审查隐含问题 1——persistent id 格式偏差）：
        # persistent 场景预生成 sid 必须对齐 run_subagent 的 do_persist
        # 命名约定（统一 `sub-<12hex>` 随机预留）——否则 do_persist 分支被
        # elif subagent_id 短路——持久 id 格式与同步路径不一致（模型/
        # 用户可见的 id 形态分裂——唯一性/续接不受影响但约定破坏）
        cfg0 = None
        if subagent_type:
            cfg0 = self.resolve(subagent_type)
        elif self._policy.configs:
            cfg0 = next(iter(self._policy.configs.values()))
        if persistent is None:
            do_persist = bool(cfg0.persistent if cfg0 else False)
        else:
            do_persist = bool(persistent)
        # id 分派单源（2026-09-10——此前本函数复制了同步路径的分派循环）
        sid = self._allocate_subagent_id(subagent_id, loaded=None,
                                         do_persist=do_persist)
        # label 预归一化（仅用于名单预写；非法交由 run_subagent 校验拒绝）
        norm_label: str | None = None
        label_ok = True
        if label is not None:
            try:
                norm_label = normalize_subagent_label(label, allow_none=True) or None
            except ValueError:
                label_ok = False
        _roster_prev: dict | None = None
        _prewrite = bool(do_persist and cfg0 is not None and label_ok)

        def _cancel_cb() -> None:
            with self._active_lock:
                self._cancelled_sids.add(sid)
                info = self._active.get(sid)
            self._publish_child_turn_status(
                sid, "retiring", {"cancelling": True})
            sub_loop = info.get("loop") if info else None
            if sub_loop is not None:
                try:
                    sub_loop.cancel()
                except Exception:
                    pass

        def _ensure_roster_terminal(result: Any) -> None:
            if not do_persist:
                return
            try:
                with self._roster_lock:
                    _data = self._load_roster()
                    _entry = _data["entries"].get(sid)
                    if _entry is None or _entry.get("status") != "background":
                        return
                self._roster_on_finish(sid, result)
            except Exception as exc:                            # noqa: BLE001
                import warnings
                warnings.warn(f"[subagent] 后台名单终态写回失败: {exc}",
                              RuntimeWarning, stacklevel=2)

        def _run_and_record() -> str:
            # T7（2026-10-06）：依赖门——**子代理线程开头**等依赖终态；
            # 依赖未成功完成（失败/取消/超时/不存在）⇒ **不启动子代理**，
            # 以可见结果信封返回处置说明（不静默照常启动）。
            if dep is not None:
                _blocked = self._await_dependency(
                    dep, display=depends_on_display or dep)
                if _blocked is not None:
                    _res = SubAgentResult(
                        status="error", output=_blocked,
                        subagent_id=sid, depth=0, label=norm_label or label)
                    _ensure_roster_terminal(_res)
                    return self.format_result(_res)
            try:
                result = self.run_subagent(
                    task, subagent_type, confirm_handler, allow_pending=True,
                    subagent_id=sid, persistent=persistent,
                    # 预生成 sid 新会话 fresh_id=True；显式 subagent_id
                    # 续接 fresh_id=False（走 loaded 恢复历史消息记忆）。
                    fresh_id=subagent_id is None,
                    hooks=hooks,
                    provider=provider,
                    model=model,
                    thinking_effort=thinking_effort,
                    max_turns=max_turns,
                    label=label,
                    only_tools=only_tools,
                    exclude_tools=exclude_tools,
                    _entry_mode="background",
                )
            except Exception as exc:                            # noqa: BLE001
                if do_persist:
                    try:
                        self._roster_on_error(sid, f"子代理后台执行异常: {exc}")
                    except Exception:                           # noqa: BLE001
                        pass
                raise
            _ensure_roster_terminal(result)
            return self.format_result(result)

        # T2（2026-10-04）：进度对象（**sid 键**——_drive 按 sid 更新；
        # status_background 经 _bg_sids 由 task_id 反查）。创建于 submit
        # **之前**（_drive 在子线程启动后即可能更新——先建后跑，无竞态）。
        progress = _SubAgentProgress(subagent_id=sid,
                                     max_turns=int(max_turns or 0))
        with self._active_lock:
            self._bg_progress[sid] = progress
        # 后台提交前先写 running/background 名单条目（写失败 → 提交前失败，
        # 不建任务不耗配额；提交失败回滚快照不留下幽灵条目）。
        if _prewrite:
            try:
                with self._roster_lock:
                    _roster_prev = self._load_roster()
                _guess_turns = int(
                    max_turns or getattr(cfg0, "max_turns", 0)
                    or getattr(self._policy, "global_max_turns", 0) or 0)
                self._roster_on_start(
                    sid, cfg0, mode="background",
                    depth=self._policy.depth + 1,
                    max_turns=_guess_turns, label=norm_label)
            except Exception:
                with self._active_lock:
                    self._bg_progress.pop(sid, None)
                raise
        # M1.3b：子代理后台任务也绑定父 scope 的 grant/lease；不再 grant=None。
        _scope = getattr(self._deps, "scope", None)
        _parent_tools = getattr(self._parent_loop(), "tools", None)
        _grants = (getattr(_scope, "call_grants", None)
                   if _scope is not None else None)
        if _grants is None:
            _grants = getattr(_parent_tools, "grant_registry", None)
        _leases = (getattr(_scope, "get", lambda *_: None)("call_leases")
                   if _scope is not None else None)
        if _leases is None:
            _leases = getattr(_parent_tools, "lease_registry", None)
        _grant = _lease = None
        try:
            if _grants is None or _leases is None:
                raise RuntimeError("父 scope 缺少 grant/lease registry")
            _grant = _grants.issue("subagent", {"subagent_id": sid,
                                                "task": task})
            _lease = _leases.create(
                _grant,
                timeout_s=getattr(_parent_tools, "lease_timeout_s", None))
            task_id = self._deps.background_runner.submit(
                _run_and_record, {}, cancel_callback=_cancel_cb, wait_for=dep,
                grant=_grant, lease=_lease,
            )
        except Exception:
            if _grant is not None and _grant.active:
                _grant.revoke("submit_failed")
            if _lease is not None and _lease.active:
                _lease.close("submit_failed")
            # T7（2026-10-06）：提交被拒（依赖环 ⇒ DependencyCycleError）
            # 或提交失败 ⇒ 回收**提交前**登记的进度对象（无任务 ⇒ 无
            # task_id→sid 反查路径——留驻即悬挂簿记）
            with self._active_lock:
                self._bg_progress.pop(sid, None)
            if _roster_prev is not None:
                try:
                    with self._roster_lock:
                        self._save_roster(_roster_prev)
                except Exception as exc:                       # noqa: BLE001
                    import warnings
                    warnings.warn(f"[subagent] 后台名单回滚失败: {exc}",
                                  RuntimeWarning, stacklevel=2)
            raise
        with self._active_lock:
            self._bg_sids[task_id] = sid
        # 标签登记（2026-09-10——按 bg task_id 记录——status 展示用）
        if norm_label:
            with self._active_lock:
                self._bg_labels[task_id] = norm_label
        # task_id 回填名单条目（内部映射；模型可见管理 id 仍是 subagent_id）
        if do_persist:
            try:
                with self._roster_lock:
                    _rdata = self._load_roster()
                    _rentry = _rdata["entries"].get(sid)
                    if _rentry is not None:
                        _rentry["task_id"] = task_id
                        _rentry["updated_at"] = time.time()
                        self._save_roster(_rdata)
            except Exception as exc:                           # noqa: BLE001
                import warnings
                warnings.warn(f"[subagent] 后台 task 映射写回失败: {exc}",
                              RuntimeWarning, stacklevel=2)
        return {"subagent_id": sid, "task_id": task_id,
                "label": norm_label or "", "do_persist": do_persist,
                "depends_on_task": dep}

    def _owns_task(self, task_id: str) -> bool:
        runner = self._deps.background_runner
        return runner is not None and runner.get(task_id) is not None

    def _find_task_owner(self, task_id: str,
                         _seen: set[int] | None = None) -> Any:
        """定位 task_id 的**直接父 manager**（root 定向操作经父，不绕过）。"""
        seen = _seen if _seen is not None else set()
        if id(self) in seen:
            return None
        seen.add(id(self))
        if self._owns_task(task_id):
            return self
        with self._active_lock:
            subs = [info.get("sub_manager") for info in self._active.values()
                    if info.get("sub_manager") is not None]
        for sub in subs:
            finder = getattr(sub, "_find_task_owner", None)
            if callable(finder):
                owner = finder(task_id, seen)
                if owner is not None:
                    return owner
        return None

    def _iter_subtree_managers(self, _seen: set[int] | None = None):
        """本 manager + 全部后代 manager（树只读视图/批量清理用）。"""
        seen = _seen if _seen is not None else set()
        if id(self) in seen:
            return
        seen.add(id(self))
        yield self
        with self._active_lock:
            subs = [info.get("sub_manager") for info in self._active.values()
                    if info.get("sub_manager") is not None]
        for sub in subs:
            walker = getattr(sub, "_iter_subtree_managers", None)
            if callable(walker):
                yield from walker(seen)

    def iter_background_tasks(self) -> list[tuple[str, str, str]]:
        """整棵子树的运行中后台任务：`[(owner_sid, task_id, label)]`。"""
        rows: list[tuple[str, str, str]] = []
        for mgr in self._iter_subtree_managers():
            runner = mgr._deps.background_runner
            if runner is None:
                continue
            try:
                ids = runner.list_active_ids()
            except Exception:                              # noqa: BLE001
                continue
            owner = str(getattr(mgr._deps, "session_id", "")
                        or getattr(mgr._deps, "parent_session_id", "") or "")
            for tid in ids:
                rows.append((owner, tid, mgr._bg_labels.get(tid, "")))
        return rows

    def _delegate_task(self, task_id: str, method: str, *args: Any,
                       **kwargs: Any) -> Any:
        """非本 manager 拥有的 task_id ⇒ 交给直接父 manager 执行。"""
        if not task_id or self._owns_task(task_id):
            return None
        owner = self._find_task_owner(task_id)
        if owner is not None and owner is not self:
            fn = getattr(owner, method, None)
            if callable(fn):
                return fn(*args, **kwargs)
        return None

    def _await_dependency(self, depends_on: str,
                          display: str | None = None) -> str | None:
        """等依赖任务到终态（T7 2026-10-06——**单依赖**，等待**有界**）。

        等待原语 = 既有 `BackgroundRunner.wait_one`（阻塞到终态；超时返回
        仍为 running 的任务对象）——本层**不加新机制**。上限 = 既有
        `[subagent] wait_timeout_ms`（缺省 1 小时；0 = 无限——与
        `wait_background` 三态同源，**不新增工具参数**）。

        调用方 = 子代理线程开头（`_run_and_record`）——返回非 None 即
        **不启动子代理**（处置显式：说明依赖是谁 + 它是什么状态）。

        Args:
            depends_on: 依赖的后台任务 id

        Returns:
            None = 依赖**已成功完成**（允许启动）；
            非空文本 = 不启动的可见说明（正文，由调用方包装成结果信封）
        """
        timeout_ms = int(self._policy.wait_timeout_ms or 0)
        timeout = (timeout_ms / 1000.0) if timeout_ms else None  # 0 → None=无限
        shown_dep = str(display or depends_on)
        task = self._deps.background_runner.wait_one(depends_on, timeout)
        if task is None:
            # 依赖 id 从未提交（含"依赖提交被环检测拒绝"）——**立即**失败，
            # 不空等整个超时窗口
            return (f"依赖任务不存在: {shown_dep} ⇒ 本任务不启动"
                    f"（depends_on 处置：不启动 + 可见说明）")
        if task.status == "running":
            shown = "无限等待" if timeout is None else f"{timeout:.1f}s"
            return (f"[依赖等待超时] 已达超时上限 {shown}"
                    f"（[subagent] wait_timeout_ms={timeout_ms}）而依赖 "
                    f"{shown_dep} 仍未完成（状态 running）⇒ 本任务不启动；"
                    f"可先 subagent_wait({shown_dep}) 显式等待后重试")
        if task.status != "done":
            _why = f"：{task.error}" if task.error else ""
            return (f"依赖任务未成功完成: {shown_dep}（任务状态 {task.status}{_why}）"
                    f"⇒ 本任务不启动（depends_on 处置：不启动 + 可见说明）")
        # 任务虽 done，但子代理**自身**失败（LLM 异常/被拒/取消 ⇒ 结果信封
        # status != "ok"——`_drive` 把执行异常收进信封而**不抛**）⇒ 同样不启动；
        # 无信封（非子代理结果文本）⇒ 无从判定，按成功处理（不猜语义）
        _st = _envelope_status(task.result)
        if _st is not None and _st != "ok":
            return (f"依赖子代理未成功完成: {shown_dep}（结果 status={_st}）"
                    f"⇒ 本任务不启动（depends_on 处置：不启动 + 可见说明）")
        return None

    def cancel_background(self, task_id: str, *, flush: bool = False) -> bool:
        """取消后台子代理任务（2026-08-03——对齐 kilo background.cancel）。

        软取消：任务标记 error（结果以"已取消"注入呈现）；线程不可强制终止。

        T4（2026-10-05）：`flush=True` ⇒ **先取残值、再置取消标记**（顺序
        硬约束——`core/background.py:283` 只在 `status=="running"` 时写结果）；
        残值存 `_cancel_residuals[task_id]`，经 `cancel_residual()` **读一次
        即删**地取（R3 2026-10-06：取消原因**恒**"已由用户取消"——残值不进
        `t.error`，否则 `core/background.py:148` 写、`:332` 呈现 ⇒ 同一产出在
        工具返回**与** wait/claim 呈现里各出现一次）。
        **缺省 `flush=False` ⇒ 行为逐字节不变。**

        Args:
            task_id: 后台任务 id（run_subagent_background 返回）
            flush: True = 取消前先取部分产出（残值回收）

        Returns:
            True = 已取消运行中任务；False = 不存在/未运行/后台不可用
        """
        # S3：root/祖先对孙代定向取消经直接父 manager（不跨父直取）。
        # 必须早于本层 runner 可用性检查——祖先可不持有该 task。
        delegated = self._delegate_task(
            task_id, "cancel_background", task_id, flush=flush)
        if delegated is not None:
            return bool(delegated)
        if self._deps.background_runner is None:
            return False
        if flush:
            # **先取残值**（此刻任务仍 running——结果尚未被丢弃）
            # 卫生②（2026-10-05）：若后台线程尚未登记 `_active[sid]`（提交后
            # 的极短窗口），此处取不到 loop ⇒ 残值留空——**行为可接受**
            # （不静默降级为错误，只是本轮无残值可取）。
            with self._active_lock:
                info = self._active.get(self._bg_sids.get(task_id, ""))
            _loop = info.get("loop") if info else None
            if _loop is not None:
                # E1（2026-10-05）：只取**本次任务**追加的轮次（起点索引
                # 由 `_drive` 记录在 `_active[sid]["task_start_turn"]`）
                _res = self._drive_snapshot(
                    _loop, int((info or {}).get("task_start_turn", 0) or 0))
                if _res:
                    with self._active_lock:
                        self._cancel_residuals[task_id] = _res
        # R3（2026-10-05）：reason **保持**"已由用户取消"——不把残值写进取消
        # 原因（`core/background.py:148 t.error = reason` 且 :319 注释明写
        # "取消原因（结果文本呈现）"⇒ 会把"产出内容"混进"取消原因"字段，
        # 且工具返回 + wait/自动注入会让同一产出呈现两次）。残值持久性改由
        # `cancel_residual` **读一次即删** + `close` 不 pop 未读残值实现。
        return self._deps.background_runner.cancel(task_id, reason="已由用户取消")

    def steer_background(self, task_id: str, message: str) -> str:
        """向**运行中**的后台子代理注入补充指令（T5 2026-10-05——不重建任务）。

        路线（T0 判定，**无分支**）：入队 `_steer_pending[sid]`，由 `_drive`
        （**子代理线程**）出队并 `context.inject` ⇒ 与 `build_messages` 同线程
        **串行**（通知已事件化；注入在子代理
        **下一轮** `build_messages`（`core/context.py:416-418`）被消费。

        Returns:
            文本回执（成功 / 未找到 / **已结束 ⇒ 可见失败**——不静默）

        **投递窗口（R4 2026-10-05——回执不承诺"一定生效"）**：两类窄窗下投递
        不会生效，故回执只说明"已投递"：
        ① 子代理恰在此刻结束（入队后 `_drive` 不再出队）⇒ 消息被丢弃；
        ② 注入落在**末轮** `build_messages` 之后（无下一轮）⇒ 无人消费。
        """
        msg = str(message or "").strip()
        if not msg:
            return "错误: message 参数为空（转向指令不得为空）"
        delegated = self._delegate_task(
            task_id, "steer_background", task_id, message)
        if delegated is not None:
            return delegated
        sid = self._bg_sids.get(task_id, "")
        if not sid:
            return f"错误: 未找到后台子代理任务: {task_id}"
        with self._active_lock:
            alive = sid in self._active
            if alive:
                self._steer_pending.setdefault(sid, []).append(msg)
        if not alive:
            return f"错误: 子代理已结束，无法转向: {task_id}"
        return f"已投递（若子代理仍在运行，下一轮生效）: {task_id}"

    def wait_background(self, task_id: str, timeout_ms: int | None = None,
                        *, display_id: str | None = None) -> str:
        """同步等待指定后台子代理完成（2026-08-04——对齐 MiMo actor wait）。

        主 agent 完成自己任务后显式等待需要的子代理——"像同步调用那样"取结果；
        取走后该任务标记 notified——后续自动注入不重复（显式 join 替代自动注入）。

        超时语义（软结果——对齐 MiMo waiter 超时快照）：超时返回"仍在运行"提示
        （非失败）——模型可再次 wait（更长超时）继续等待。

        三态（2026-08-18 定稿——用户确认）：
        - None（缺省）→ 配置默认（[subagent] wait_timeout_ms=3600000——
          1 小时；工具层不传即配置默认）
        - 0 → 无限等待（与 wait_one 内部语义一致——timeout=0 已是无限——
          零映射；0ms 超时无业务意义——空闲作哨兵）
        - 正数 → 显式毫秒
        - -1 → 兼容映射为 0（无限——不推荐使用）

        现状 bug 修复（此前 `(timeout_ms or 0)/1000`）：缺省 0 被 or 吞成
        default_timeout、-1 变负超时——显式转换链。

        Args:
            task_id: 后台任务 id（run_subagent_background 返回）
            timeout_ms: 等待超时（毫秒；None=配置默认/0=无限/正数=毫秒）

        Returns:
            结构化结果文本（<subagent_result> 或 [后台任务完成：错误]）；
            超时/不存在返回明确提示（模型可感知并调整）
        """
        delegated = self._delegate_task(
            task_id, "wait_background", task_id, timeout_ms,
            display_id=display_id)
        if delegated is not None:
            return delegated
        if self._deps.background_runner is None:
            return "错误: 后台执行不可用（未配置 BackgroundRunner）"
        if timeout_ms is None:
            timeout_ms = self._policy.wait_timeout_ms  # 配置默认（1 小时）
        if timeout_ms < 0:
            timeout_ms = 0  # -1 兼容（映射 0=无限）
        timeout = (timeout_ms / 1000.0) if timeout_ms else None  # 0 → None=无限
        task = self._deps.background_runner.wait_one(task_id, timeout)
        _shown_id = display_id or task_id
        if task is None:
            return f"错误: 后台任务不存在: {_shown_id}"
        if task.status == "running":
            shown = "无限等待" if timeout is None else f"{timeout:.0f}s"
            # D2（2026-10-16）：文案可经 `[prompts].inject_messages` 覆盖（键
            # `subagent_wait_timeout`；占位符 `{task_id}` / `{shown}` 由本处填充）；
            # 未配置 ⇒ 内置默认与改动前**逐字节相同**（G5 契约由
            # tests/test_subagent_depends_on.py 的基线断言把守）。
            return inject_text(
                self._policy.inject_messages, "subagent_wait_timeout",
                "[子代理等待超时] 任务 {task_id} 在 {shown} 内未完成——"
                "任务仍在运行（超时 ≠ 失败）：可再次 subagent_wait（更长 timeout_ms）"
                "继续等待，或 subagent_status 查询；仅确认卡死才 subagent_cancel",
            ).format(task_id=_shown_id, shown=shown)
        # 取结果（claim_result 原子：notified 置位——防 wait_all 重复注入）
        return self._deps.background_runner.claim_result(task_id) or "(无结果)"

    def status_background(self, task_id: str, *,
                          structured: bool = False) -> str:
        """查询后台子代理状态（2026-08-04——对齐 MiMo actor status）。

        T2（2026-10-04）：新增 `structured`——True 时返回**进度 JSON**
        （turns_used/current_action/tool_calls_count/tokens/cost/elapsed_ms…）；
        缺省 False ⇒ 返回**现有文本**（逐字节不变——兼容性铁律）。

        Args:
            task_id: 后台任务 id
            structured: True = 返回进度 JSON（进度快照**不进会话前缀**）

        Returns:
            状态文本（running/done/error + 结果或错误摘要）；
            structured=True 时返回 JSON 文本
        """
        delegated = self._delegate_task(
            task_id, "status_background", task_id, structured=structured)
        if delegated is not None:
            return delegated
        if self._deps.background_runner is None:
            return "错误: 后台执行不可用（未配置 BackgroundRunner）"
        task = self._deps.background_runner.get(task_id)
        if task is None:
            return f"错误: 后台任务不存在: {task_id}"
        if structured:
            sid = self._bg_sids.get(task_id, "")
            prog = self._bg_progress.get(sid) if sid else None
            # 无进度对象 ⇒ **不伪造全 0 快照**（T2 修正 P1-5）：明确标记
            # progress_available=false + 数值字段 null（"无数据" ≠ "全 0"）
            snap = (prog.snapshot() if prog is not None
                    else {"progress_available": False, "status": task.status,
                          "subagent_id": sid, "turns_used": None,
                          "max_turns": None, "current_action": None,
                          "tool_calls_count": None, "tokens": None,
                          "cost": None, "elapsed_ms": None, "last_error": ""})
            # 终态以 runner 为准（进度对象可能滞后于任务终态）
            if task.status != "running":
                snap["status"] = "error" if task.status == "error" else "done"
            snap["task_id"] = task_id
            snap["label"] = self._bg_labels.get(task_id, "")
            return json.dumps(snap, ensure_ascii=False)
        # 标签前缀（2026-09-10——label 白名单补齐展示）
        _lbl = self._bg_labels.get(task_id)
        _pfx = f"[{_lbl}] " if _lbl else ""
        if task.status == "running":
            return f"{_pfx}任务 {task_id}: 运行中（{self._deps.background_runner.status_summary()}）"
        if task.status == "error":
            return f"{_pfx}任务 {task_id}: 错误——{task.error}"
        return f"{_pfx}任务 {task_id}: 完成（结果 {len(task.result)} 字）"

    def cancel_all_subagents(self) -> int:
        """级联取消全部活跃子代理（2026-08-03——父取消 → 子代理 LLM 流即时中断）。

        用户 Ctrl+C 时父 loop.cancel() 只停父循环——子代理线程的 loop 需级联
        cancel()（其 LLM 流消费已有 is_cancelled/TurnToken 检查——立即停止回复生成，
        不再消耗 token/等待）。

        Returns:
            级联取消的子代理数
        """
        cancelled = 0
        # 2026-08-14：快照取 active 锁（此前挂 _quota_lock 读 _active——
        # 与写入方锁不一致，遍历期间并发 pop 可 RuntimeError）
        with self._active_lock:
            active = list(self._active.items())
        for sid, info in active:
            with self._active_lock:
                self._cancelled_sids.add(sid)
            self._publish_child_turn_status(
                sid, "retiring", {"cancelling": True})
            sub_loop = info.get("loop")
            if sub_loop is not None:
                try:
                    sub_loop.cancel()
                    cancelled += 1
                except Exception:
                    pass
            # B2 2026-10-21：取消子代理时立即收口它自己的常驻进程；
            # owner=子会话 id（与 child_tools_assembler 的 process_owner 同源）。
            if self._deps.work_dir:
                try:
                    from deeparche.core.process import stop_all_processes
                    stop_all_processes(self._deps.work_dir, owner=sid)
                except Exception:
                    pass
            # S3：cancel_all 走树级联（经直接父的 sub_manager 向下），
            # 不绕过父、不依赖稍后 close 才传播。
            sub_manager = info.get("sub_manager")
            if sub_manager is not None:
                try:
                    cancelled += sub_manager.cancel_all_subagents()
                except Exception:                          # noqa: BLE001
                    pass
        # 待决审批拒绝 + 后台任务标记取消（子代理线程尽快收敛）；
        # S3 broker 子树收口（root 视角全树，普通 manager 自己的子树）。
        self.cancel_all_pending()
        return cancelled

    def cancel_subagent(self, subagent_id: str) -> bool:
        """定向取消一个活跃子代理（经其直接父 manager；子孙递归可达）。"""
        sid = str(subagent_id or "")
        if not sid:
            return False
        with self._active_lock:
            info = self._active.get(sid)
            if info is not None:
                self._cancelled_sids.add(sid)
        if info is not None:
            self._publish_child_turn_status(
                sid, "retiring", {"cancelling": True})
            sub_loop = info.get("loop")
            if sub_loop is not None:
                try:
                    sub_loop.cancel()
                except Exception:                          # noqa: BLE001
                    pass
            if self._deps.work_dir:
                try:
                    from deeparche.core.process import stop_all_processes
                    stop_all_processes(self._deps.work_dir, owner=sid)
                except Exception:                          # noqa: BLE001
                    pass
            broker = getattr(self, "_approval_broker", None)
            if broker is not None:
                broker.cancel_scope(sid, reason="cancelled",
                                    decider="subagent_cancel")
            sub_manager = info.get("sub_manager")
            if sub_manager is not None:
                try:
                    sub_manager.cancel_all_subagents()
                except Exception:                          # noqa: BLE001
                    pass
            return True
        with self._active_lock:
            subs = [info.get("sub_manager") for info in self._active.values()
                    if info.get("sub_manager") is not None]
        for sub in subs:
            finder = getattr(sub, "cancel_subagent", None)
            if callable(finder) and finder(sid):
                return True
        return False

    def cancel_all_background(self) -> int:
        """软取消全部后台子代理任务（2026-08-04——退出统一清理）。

        Returns:
            取消数量
        """
        if self._deps.background_runner is None:
            return 0
        return self._deps.background_runner.cancel_all()

    def finish_subagents(self, mode: str = "wait",
                         cancel_check: Callable[[], bool] | None = None,
                         timeout: float | None = None) -> list[str]:
        """主 agent 回合结束统一收口（2026-08-18——空悬根治唯一完整手段）。

        语义（对齐 kilo/opencode Effect 结构化并发——完成=等待所有 fork；
        异常=scope 关闭中断）：
        - wait：正常完成——等待活跃后台任务完成回传（含异步子代理——
          统一容器）；等待被取消（cancel_check 返回 True）/停滞超时 →
          终止仍活跃的子代理（不空悬）
        - cancel：取消/异常/退出——终止全部活跃子代理（级联 loop.cancel
          ——LLM 流即时中断 + 后台任务软取消+级联回调 + 未决审批拒绝——
          复用既有方法——薄封装）

        覆盖关系（用户讨论确认）：同步子代理=工具取消顺带；异步/后台=
        跨批次——工具取消管不到——本方法是**唯一**能触达跨批次后台子代理
        的会话级语义。

        Args:
            mode: "wait" | "cancel"
            cancel_check: 等待中断回调（用户取消——返回 True 中断等待）
            timeout: 等待超时秒（None = runner 默认停滞检测——3600s=1 小时）

        Returns:
            wait 模式：新完成的结果文本列表（调用方 context.inject——
            user 前缀——缓存零影响）；cancel 模式：空列表
        """
        if mode == "cancel":
            self.cancel_all_subagents()   # 级联 loop.cancel + 未决审批拒绝
            self.cancel_all_background()  # 软取消 + cancel_callback 级联
            return []
        if self._deps.background_runner is None:
            return []
        results = self._deps.background_runner.wait_all(
            cancel_check=cancel_check, timeout=timeout)
        # 等待结束仍有活跃任务（用户取消等待/停滞超时）——终止（不空悬；
        # 停滞任务已被 wait_all 标记 error 且级联中断——此处兜底剩余）
        if self._deps.background_runner.has_active():
            self.cancel_all_subagents()
            self.cancel_all_background()
        return results

    def list_active(self) -> list[dict]:
        """活跃子代理列表（诊断/展示用）。

        Returns:
            [{"subagent_id", "type", "depth", "tools"}] 列表
            （type = 子代理类型名——CLI/TUI 状态显示用）
        """
        # 2026-08-14：快照取 active 锁（此前无锁遍历——并发 close() pop
        # 期间迭代可 RuntimeError）
        with self._active_lock:
            items = list(self._active.items())
        parent = self._parent_session_id()
        root = self._root_session_id()
        return [
            {
                "subagent_id": sid,
                "type": info.get("type", "?"),
                "depth": info["depth"],
                "tools": len(info["loop"].tools.list_all()),
                "parent": parent,
                "root": root,
            }
            for sid, info in items
        ]

    def list_background_tasks(self) -> list[str]:
        """运行中后台任务 id 列表（2026-08-18——诊断/低层管理用：
        可操作候选——可取消的对象）。"""
        if self._deps.background_runner is None:
            return []
        return self._deps.background_runner.list_active_ids()

    def cancel_all_agents(self, scope: str = "background") -> str:
        """批量终止智能体（2026-08-19 阶段4——紧急场景）。

        - scope=background（默认——低危）：软取消全部后台任务（结果丢弃）
        - scope=active：升级级联取消（loop.cancel + 未决审批拒绝 +
          后台软取消——终止全部活跃子代理——不空悬）

        Args:
            scope: background/active

        Returns:
            操作结果文本
        """
        if scope == "background":
            self.cancel_all_background()
            return "已软取消全部后台子代理任务（结果丢弃）"
        if scope == "active":
            self.cancel_all_subagents()   # 级联 loop.cancel + 审批拒绝
            self.cancel_all_background()
            self.cancel_all_pending()
            return "已终止全部活跃子代理（级联取消——不空悬）"
        return "错误: scope 参数应为 background/active"
