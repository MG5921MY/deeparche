"""
后台任务执行底座——工具异步执行的内核能力。

本模块提供"工具/子代理异步执行"的统一容器：提交任务立即返回 task_id
（不阻塞父循环），完成时结果由调用方（AgentLoop）注入上下文。

设计依据（参考项目深挖）：
- kilo task 工具 background=true（task.ts BACKGROUND_DESCRIPTION）：后台启动
  立即返回 + 完成自动通知 + 明示父模型"不要轮询/重复工作"
- 用户决策（2026-08-03）：主 agent 完成前必须等待活跃后台任务（含异步子代理）
  完成并注入结果后继续——不允许子代理空悬或被强制关闭；用户可 Ctrl+C 主动取消

缓存安全（红线）：本模块只产生"结果文本"——注入由调用方走 user 前缀
（context.inject，既有机制），system 字节零变化。

线程安全：任务在独立线程执行（threading.Thread——非线程池——2026-08-19 注释修正）（daemon——进程退出不阻塞）；
状态字典锁保护；与 execute_parallel 的线程约束一致（工具 fn 必须线程安全）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from deeparche.core.inject_texts import inject_text
from deeparche.core.tools import DEFAULT_RESULT_TRUNCATE_CHARS, truncate_result


class DependencyCycleError(RuntimeError):
    """依赖环拒绝（T7 2026-10-06——**提交期** fail-visible）。

    单依赖（`wait_for` = 单个 task_id）下成环 = 自依赖，或 A→B 且 B→A
    这类链式环。拒绝 = **不建任务、不起线程**（不静默照常启动）；
    由调用方以可见失败呈现。

    措辞中立（本模块不承载"依赖失败怎么办"的业务语义——只描述调度事实）。
    """


@dataclass
class BackgroundTask:
    """单个后台任务的状态记录。"""

    task_id: str
    fn: Callable[..., str]           # 任务函数（工具 fn 或子代理执行包装）
    args: dict[str, Any]             # 参数（快照拷贝——调用方可变字典不影响）
    status: str = "running"          # "running" | "done" | "error"
    result: str = ""                 # 完成结果（截断后）
    outcome: str = "unknown"         # process/工具 outcome（P6.1b）
    error: str = ""                  # 异常信息（status=error 时）
    notified: bool = False           # 结果是否已被取走（防重复注入）
    # 依赖边（T7 2026-10-06——**单依赖**）：本任务依赖的任务 id。
    # 用途 = 调度图声明（提交期**有界环检测**）；**等待本身由调用方经
    # wait_one 执行**（core 只提供等待/查询原语——不承载依赖处置语义）。
    # None = 无依赖（缺省 ⇒ 行为逐字节不变）。
    wait_for: str | None = None
    # 完成事件（2026-08-04——subagent_wait 显式等待基础）：
    # 任务终态（done/error/cancel/停滞标记）时 set——等待方可阻塞/超时
    done_event: Any = field(default_factory=threading.Event)
    # 级联中断回调（2026-08-18——死锁可终止）：取消/停滞时调用——子代理
    # 提交时注册 loop.cancel（LLM 流即时中断——线程收敛——释放并发锁——
    # 死锁不再拖占用）；None = 无级联（普通后台任务）
    cancel_callback: Callable[[], None] | None = None
    # M1.3a+：后台工具调用的运行期 grant（None = 非工具/子代理任务）
    grant: Any = None
    # M1.3b：资源租约 + 终态回调（工具 lifecycle；None = 非工具任务）
    lease: Any = None
    on_done: Callable[["BackgroundTask"], None] | None = None
    end_reported: bool = False


class BackgroundRunner:
    """后台任务容器：提交 → 线程执行 → 完成结果待取。

    使用方式（AgentLoop）：
        runner = BackgroundRunner()
        task_id = runner.submit(tool.fn, args)     # 立即返回，不阻塞
        # 主循环完成前：results = runner.wait_all(cancel_check) → 注入
    """

    def __init__(self, truncate_limit: int = DEFAULT_RESULT_TRUNCATE_CHARS,
                 default_timeout: float = 3600.0,
                 inject_messages: dict | None = None, *,
                 id_prefix: str = "bg") -> None:
        """初始化后台任务容器。

        Args:
            truncate_limit: 结果截断阈值（单源 core.tools 常量——与 loop 对齐）
            default_timeout: wait_all 默认等待超时（秒；**2026-09-13 默认
                开放决策：600→3600 = 1 小时**——与显式等待 wait_timeout_ms
                同值对齐，避免回合收口误杀合法长任务；0 = 无限）
            inject_messages: 用户通道注入文案表（D2 2026-10-16——
                `[prompts].inject_messages` 解析结果）。内核不读配置——由
                装配方显式传入；本容器消费 `background_done` / `background_error`
                （终态回执文案）。None/空 = 内置默认（逐字节不变）。
            id_prefix: task id 前缀（S3：子代理树内的 runner 用会话 id 作
                前缀 ⇒ 跨层/跨分支 task id 唯一；缺省 `bg` 保持根语义）。
        """
        self._tasks: dict[str, BackgroundTask] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self._id_prefix = str(id_prefix or "bg").rstrip("-") or "bg"
        self._truncate_limit = truncate_limit
        self._default_timeout = default_timeout
        #: 注入文案表（快照拷贝——调用方后续改字典不影响本容器）
        self._inject_messages: dict = dict(inject_messages or {})
        # 等待期间工作回调（2026-08-03——子代理审批事件通道）：
        # wait_all 每轮轮询时调用（上层注入——如 CLI 处理子代理待决审批；
        # 语义中立：任意上层可设，同 hooks 模式；None = 无）
        self.tick: Callable[[], None] | None = None

    # ---- 任务管理 --------------------------------------------------

    def submit(self, fn: Callable[..., str], args: dict[str, Any] | None = None,
               cancel_callback: Callable[[], None] | None = None, *,
               wait_for: str | None = None,
               grant: Any = None, lease: Any = None,
               on_done: Callable[["BackgroundTask"], None] | None = None) -> str:
        """提交后台任务——立即返回 task_id（不阻塞调用方）。

        Args:
            fn: 任务函数（返回字符串；异常 → 任务标记 error）
            args: 参数（快照拷贝）
            cancel_callback: 级联中断回调（2026-08-18——取消/停滞超时时
                调用；子代理提交注册 loop.cancel——死锁可终止）
            wait_for: 依赖任务 id（T7 2026-10-06——**单依赖**；不做列表/
                DAG）。语义 = 声明"本任务依赖该任务"这条**调度边**；
                提交期据此做**有界环检测**（成环 ⇒ 拒绝）。缺省 None
                ⇒ 行为与先前**逐字节一致**（不入图、不检测）。等待动作
                由调用方经 `wait_one` 执行——本模块只提供等待/查询原语。

        Returns:
            任务 id（"bg-<递增序号>"）

        Raises:
            DependencyCycleError: `wait_for` 与本任务（或既有依赖链）
                成环——**未创建任务、未启动线程**
        """
        dep = str(wait_for or "").strip() or None
        if grant is not None and not grant.active:
            from deeparche.core.call_grant import CallGrantError
            raise CallGrantError("后台任务 grant 已失效，拒绝提交")
        if lease is not None and not lease.active:
            from deeparche.core.call_lease import LeaseClosedError
            raise LeaseClosedError("后台任务 lease 已关闭，拒绝提交")
        with self._lock:
            self._seq += 1
            task_id = f"{self._id_prefix}-{self._seq}"
            if dep:
                _cycle = self._dependency_cycle(task_id, dep)
                if _cycle:
                    raise DependencyCycleError(_cycle)
            task = BackgroundTask(task_id=task_id, fn=fn, args=dict(args or {}),
                                  cancel_callback=cancel_callback, wait_for=dep,
                                  grant=grant, lease=lease, on_done=on_done)
            self._tasks[task_id] = task
        thread = threading.Thread(
            target=self._run, args=(task_id,), daemon=True, name=f"background-{task_id}")
        thread.start()
        return task_id

    def has_active(self) -> bool:
        """是否存在运行中的任务（主循环完成前等待判定）。

        Returns:
            True = 有 running 任务
        """
        with self._lock:
            return any(t.status == "running" for t in self._tasks.values())

    def list_active_ids(self) -> list[str]:
        """运行中任务 id 列表（2026-08-18——/subagent-cancel 补全/诊断用）。"""
        with self._lock:
            return [t.task_id for t in self._tasks.values()
                    if t.status == "running"]

    def get(self, task_id: str) -> BackgroundTask | None:
        """按 id 查询任务状态（供 background_status 类查询工具）。"""
        with self._lock:
            return self._tasks.get(task_id)

    def _finalize_lease(self, t: BackgroundTask, *,
                        cancelled: bool = False,
                        timed_out: bool = False) -> None:
        lease = t.lease
        if lease is None:
            return
        if timed_out:
            lease.close("timeout", timed_out=True)
        elif cancelled:
            lease.close("cancelled")
        else:
            # 结果仍待 claim/collect；只清理资源，不 settle grant。
            lease.worker_finished()
            lease.complete(settle_grant=False)

    def _report_end(self, t: BackgroundTask, *,
                    cancelled: bool = False,
                    timed_out: bool = False) -> None:
        """终态单点：lease 收口 + 上层 lifecycle 回调（恰好一次）。"""
        with self._lock:
            if t.end_reported:
                return
            t.end_reported = True
        self._finalize_lease(t, cancelled=cancelled, timed_out=timed_out)
        cb = t.on_done
        if cb is not None:
            try:
                cb(t)
            except Exception:  # noqa: BLE001 —— 事件写入失败不阻断 runner
                pass

    def cancel(self, task_id: str, reason: str = "已由用户取消") -> bool:
        """软取消任务（2026-08-03——对齐 kilo background.cancel）。

        语义：标记任务 error（结果以"取消"呈现——wait_all 注入时模型可感知）；
        线程本身不可强制终止（daemon）——其结果被丢弃标记。

        升级（2026-08-18——死锁可终止）：软标记后调用级联中断回调
        （cancel_callback——子代理 loop.cancel——LLM 流即时中断——
        线程当前回合结束——收敛——释放并发锁）。此前纯软标记对死锁
        子代理无效（线程继续阻塞——占用并发锁——新子代理无法启动）。

        Args:
            task_id: 任务 id
            reason: 取消原因（结果文本呈现）

        Returns:
            True = 找到运行中任务并取消；False = 不存在/已完成
        """
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None or t.status != "running":
                return False
            t.status = "error"
            t.error = reason
            t.notified = False
        self._report_end(t, cancelled=True)
        t.done_event.set()  # 唤醒 wait_one（2026-08-04）
        self._invoke_cancel_callback(task_id)
        return True

    def wait_all(self, cancel_check: Callable[[], bool] | None = None,
                 timeout: float | None = None) -> list[str]:
        """等待全部运行中任务完成，返回"未通知"的结果文本列表。

        设计（用户决策——主 agent 不空悬后台任务；停滞检测对齐 MiMo）：
        - 阻塞直到无 running 任务（cancel_check 提供时每 0.1s 检查——用户 Ctrl+C
          经 TurnToken/is_cancelled 中断等待，不无限挂起）
        - **等待超时（对齐 MiMo ActorWaiter timeout_ms 默认 600s）**：超时后
          运行中任务标记 error（"停滞超时"——stalled 语义，对齐 MiMo Liveness），
          不再等待——防子代理卡死导致主 agent 永久挂起
        - 返回本次新完成（notified=False）的结果文本；notified 置位防重复注入
        - error 任务以"[后台任务 X 完成：错误] ..."呈现（模型可感知）

        Args:
            cancel_check: 取消检查回调（返回 True 中断等待）；None = 不中断
            timeout: 本次等待超时（秒；None = 用构造 default_timeout；
                0 = 无限——保持旧行为）

        Returns:
            新完成的结果文本列表（调用方 context.inject 注入）
        """
        effective_timeout = self._default_timeout if timeout is None else timeout
        deadline = (time.time() + effective_timeout) if effective_timeout else None
        while True:
            # 等待期间工作（2026-08-03）：tick 回调——如子代理审批处理
            # （父主线程在 wait_all 轮询中弹窗——与子代理线程的 Event 等待互补）
            if self.tick is not None:
                self.tick()
            with self._lock:
                running = [tid for tid, t in self._tasks.items() if t.status == "running"]
            if not running:
                break
            if cancel_check is not None and cancel_check():
                break
            if deadline is not None and time.time() > deadline:
                # 停滞检测（对齐 MiMo Liveness stalled）：超时任务标记 error——
                # 不再等待（防主 agent 永久挂起）；结果以"停滞超时"呈现
                # 2026-08-18（死锁可终止）：标记后级联中断回调（子代理
                # LLM 流即时中断——线程收敛——软标记不再拖占用并发锁）
                with self._lock:
                    for tid, t in self._tasks.items():
                        if t.status == "running":
                            t.status = "error"
                            t.error = f"停滞超时（>{effective_timeout:.0f}s 未完成）" if effective_timeout >= 10 else "停滞超时（未完成）"
                for tid, t in self._tasks.items():
                    if t.status == "error" and "停滞超时" in t.error:
                        self._report_end(t, timed_out=True)
                        t.done_event.set()  # 唤醒 wait_one（2026-08-04）
                        self._invoke_cancel_callback(tid)
                break
            time.sleep(0.1)

        with self._lock:
            return self._collect_done()

    def status_summary(self) -> str:
        """任务总览（诊断/展示：总数/运行中/完成/错误）。"""
        with self._lock:
            total = len(self._tasks)
            running = sum(1 for t in self._tasks.values() if t.status == "running")
            done = sum(1 for t in self._tasks.values() if t.status == "done")
            error = sum(1 for t in self._tasks.values() if t.status == "error")
        return f"后台任务: 共 {total}（运行中 {running} / 完成 {done} / 错误 {error}）"

    def drain_results(self) -> list[str]:
        """取走未通知的完成结果（不等待——detach 语义：主回合不阻塞后台）。

        2026-08-05（wait_policy="detach" 配套）：主回合结束后后台任务继续
        运行——REPL 每轮输入前调用本方法收集新完成结果（打印/通知用户）。

        Returns:
            新完成的结果文本列表（notified 置位——防重复取走）
        """
        with self._lock:
            return self._collect_done()

    # 2026-09-16（F9）：has_running 与 has_active 逐字同实现（重复）——
    # 删除旧名（唯一调用点 repl 已改 has_active；开发期不背兼容别名）。

    # ---- 内部 ------------------------------------------------------

    def _dependency_cycle(self, task_id: str, wait_for: str) -> str:
        """有界链式环检测（T7 2026-10-06——单依赖，不引入图论机制）。

        从"本任务 → wait_for"这条**待建边**出发，沿既有 `wait_for` 边走：

        - 走回 `task_id` ⇒ 环（自依赖 = 一步走回；A→B 且 B→A = 两步）；
        - 走进**已访问**节点 ⇒ 待建边接入既有环（同样永不推进 ⇒ 一并拒绝）；
        - 走到无依赖 / 不存在的任务 ⇒ 无环（依赖可以**晚于**本任务出现）。

        **有界**：`seen` 去重 ⇒ 每个任务至多访问一次 ⇒ ≤ len(_tasks)+1 步。

        调用方须持有 `self._lock`（本方法只读 `_tasks`——不重复加锁）。

        Returns:
            非空 = 拒绝说明（含完整链路，供上层 fail-visible 呈现）；
            空串 = 无环，允许提交
        """
        seen = {task_id}
        chain = [task_id]
        cur = wait_for
        while cur and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            t = self._tasks.get(cur)
            cur = t.wait_for if t is not None else ""
        if not cur:
            return ""
        return ("依赖环拒绝：依赖链 " + " → ".join(chain + [cur])
                + "（拒绝本次提交——未创建任务、未启动执行）")

    def _format_done(self, t: BackgroundTask) -> str:
        """终态结果文本单点（C3 2026-09-16——wait_all/drain/claim 共用格式）。

        约定：error 以"[后台任务 X 完成：错误] ..."呈现（模型可感知）。

        D2（2026-10-16）：由 `@staticmethod` 改为**实例方法**——文案须经
        `[prompts].inject_messages` 覆盖（`background_done` / `background_error`；
        占位符 `{task_id}` / `{result}` / `{error}`）。实例方法而非传参：调用
        点（`_collect_done` / `claim`）已是 `self.` 形式、零改动，且表随容器
        走（子代理各自的 runner 互不串味）。未配置 = 内置默认逐字节同。
        """
        if t.status == "error":
            return inject_text(
                self._inject_messages, "background_error",
                "[后台任务 {task_id} 完成：错误] {error}",
            ).format(task_id=t.task_id, error=t.error)
        return inject_text(
            self._inject_messages, "background_done",
            "[后台任务 {task_id} 完成] {result}",
        ).format(task_id=t.task_id, result=t.result)

    def _collect_done(self) -> list[str]:
        """收集未通知的终态结果并置位（C3 2026-09-16——收集单点）。

        要求：调用方已持有 self._lock。语义中立（不等待——阻塞/非阻塞
        由公开方法各自决定：wait_all 阻塞收口 / drain_results 非阻塞取走）；
        唯一副作用 = notified 置位（防重复注入）。
        """
        outputs: list[str] = []
        for t in self._tasks.values():
            if t.notified or t.status == "running":
                continue
            # M1.3a+：grant 失效（取消/scope close）⇒ 丢弃，不注入。
            if t.grant is not None and not t.grant.active:
                t.notified = True
                continue
            t.notified = True
            if t.grant is not None:
                t.grant.settle()
            outputs.append(self._format_done(t))
        return outputs

    def _run(self, task_id: str) -> None:
        """线程执行体：fn(**args) → 截断 → 状态标记。"""
        task = self._tasks[task_id]
        try:
            result = task.fn(**task.args)
            # 结构化结果解包（2026-09-14——与同步工具路径同语义：取文本 +
            # 媒体/错误码可见计数；此前 dict 直接进 truncate_result →
            # TypeError 被吞为任务错误，或 f-string 打印丢失语义）
            _outcome = "applied"
            if isinstance(result, dict):
                _text = str(result.get("text", ""))
                _media = list(result.get("media") or [])
                _code = result.get("error_code")
                _cand = result.get("outcome")
                if _cand in ("applied", "not_applied", "unknown"):
                    _outcome = _cand
                _notes = []
                if _code:
                    _notes.append(f"错误码 {_code}")
                if _media:
                    _notes.append(f"媒体 {len(_media)} 个（后台任务不注入媒体）")
                result = _text + (f"（{'；'.join(_notes)}）" if _notes else "")
            # 截断单源（2026-09-10——与 AgentLoop 共用 core.tools.truncate_result）
            result = truncate_result(result, self._truncate_limit)
            # M1.3a+：迟到结果栅栏——grant 已撤销/结算不再写入结果。
            if task.grant is not None and not task.grant.active:
                changed = False
                with self._lock:
                    if task.status == "running":
                        task.status = "error"
                        task.error = "已取消（结果丢弃）"
                        changed = True
                if changed:
                    self._report_end(task, cancelled=True)
                return
            changed = False
            with self._lock:
                # 2026-08-13（第四轮审计 P2）：取消竞态——cancel() 标记
                # status="error" 后，_run 完成曾无条件覆盖为 "done"（结果
                # 被注入——取消语义失效）。修正：已取消（非 running）不覆盖。
                if task.status == "running":
                    task.result = result
                    task.outcome = _outcome
                    task.status = "done"
                    changed = True
            if changed:
                self._report_end(task)
        except Exception as exc:
            changed = False
            with self._lock:
                if task.status == "running":
                    task.error = str(exc)
                    task.status = "error"
                    changed = True
            if changed:
                self._report_end(task)
        finally:
            # 完成事件（2026-08-04——subagent_wait 显式等待唤醒）
            task.done_event.set()

    def wait_one(self, task_id: str, timeout: float | None = None) -> BackgroundTask | None:
        """显式等待单个任务完成（2026-08-04——对齐 MiMo actor wait）。

        阻塞直到任务终态（done/error/cancel/停滞标记）；超时返回任务对象
        （调用方检查 status 判定超时——status 仍 running）。

        Args:
            task_id: 任务 id
            timeout: 等待秒数（None = 无限）

        Returns:
            任务对象（可能仍 running = 超时）；不存在返回 None
        """
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            return None
        task.done_event.wait(timeout)
        return task

    def claim_result(self, task_id: str) -> str | None:
        """取走任务结果（2026-08-04——subagent_wait 显式 join 用）。

        原子：结果文本 + notified 置位（防 wait_all 重复注入）；
        错误任务以"[后台任务 X 完成：错误] ..."返回。

        Args:
            task_id: 任务 id

        Returns:
            结果文本；不存在/仍运行中返回 None
        """
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None or t.status == "running" or t.notified:
                return None
            if t.grant is not None and not t.grant.active:
                t.notified = True
                return None
            t.notified = True
            if t.grant is not None:
                t.grant.settle()
            if t.status == "error":
                return self._format_done(t)
            # 成功路径保持原语义：显式 join 返回裸结果（无 "[后台任务 X
            # 完成]" 前缀——与 wait_all 注入路径区分；C3 不合并两语义）
            return t.result

    def cancel_all(self) -> int:
        """软取消全部运行中任务（2026-08-04——退出统一清理）。

        升级（2026-08-18——死锁可终止）：软标记后逐个调用级联中断回调
        （cancel_callback——子代理 LLM 流即时中断——线程收敛——退出
        清理不残留占用并发锁的后台子代理）。

        Returns:
            取消数量
        """
        with self._lock:
            running = [t for t in self._tasks.values() if t.status == "running"]
            for t in running:
                t.status = "error"
                t.error = "已由用户取消（会话结束）"
                t.notified = False
                if t.grant is not None:
                    t.grant.revoke("cancelled")
        for t in running:
            self._report_end(t, cancelled=True)
            t.done_event.set()
            self._invoke_cancel_callback(t.task_id)
        return len(running)

    def _invoke_cancel_callback(self, task_id: str) -> None:
        """调用任务的级联中断回调（锁外执行——回调可能触碰 runner 状态）。

        Args:
            task_id: 任务 id
        """
        with self._lock:
            t = self._tasks.get(task_id)
            cb = getattr(t, "cancel_callback", None) if t is not None else None
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass  # 级联中断尽力而为（设计风格：不掩盖主流程）
