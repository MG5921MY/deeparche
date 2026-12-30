"""
会话恢复核心原语（2026-08-19 阶段2——主/子代理共用单源）。

背景（合并方案）：主代理 resume（orch/actions.py rebuild_context_for_resume）
与子代理续接（orch/subagent.py loaded 分支）各自实现"恢复"——核心 4 步
同构（saved system + turns 重建 + copy_from + 成本恢复）——子代理版无
revert 截断/无 Skill 重放（并行实现漂移）。提取核心到本模块（零 agents
依赖——依赖环打破）——skill/倾向重放等实例语义由调用方按完整实例原则
提供（主代理包装在 actions；子代理在阶段 3.4 Skill 注入时同源补齐）。
"""

from __future__ import annotations

from typing import Any


def rebuild_core(loaded: dict, transcript: list, view_count: int,
                 *, loop: Any, tools: Any,
                 require_spec: bool = False,
                 lease: Any = None,
                 owner_id: Any = None,
                 session_store: Any = None,
                 recover_interrupted: bool = True) -> tuple[Any, Any]:
    """resume 核心恢复原语（主/子代理共用——2026-08-19 阶段2）。

    语义（对齐主代理 resume——子代理续接同一原语——完整实例）：
    - saved system → 新 ContextManager（历史消息与保存时字节一致 → 前缀
      缓存命中保持）
    - 历史 turns 重建：**只重放 EventLog**（R5 2026-10-21）；压缩/prune/
      revert 都是 typed 事件；`messages_log` 仅用于定位 view_count，禁止
      反向重建上下文。
    - Phase A：模型上下文只有 `BOUNDED`（有 `context_window` → `from_window`）
      与 `UNBOUNDED`（无窗口 → 显式 `from_unbounded`）两态；不存在第二条
      `from_events` fallback。
    - P1-6/Phase 2：`loaded` 带 `event_archive` 时，重建后经显式
      `session_store.open_journal(...)` 挂载**可写** EventJournal（同一
      session id；窗口/UNBOUNDED 同路径，sync=False）；读存档（只读 journal）
      在重建完成后关闭，不泄漏 SQLite 连接。
    - AgentLoop.copy_from（继承行为配置——doom 阈值/结果截断/异步默认/
      wait_policy/警告提前量——resume 前后行为零漂移）

    0.45.8（R1）：`require_spec=True` 时，会话必须带 `SystemPromptSpec`
    （产品路径）；缺失/非法 → fail closed（不双读、不启发式迁移）。

    Args:
        loaded: 会话 JSON（load 结果——含 system_prompt/system_spec）
        transcript: 中性转录记录（事件派生；不再吃 UI messages_log）
        view_count: 展示层可见消息数（不参与 Context 重建；软回退只认 RevertEvent）
        loop: 当前 loop（copy_from 继承源——llm/安全/压缩/行为配置）
        tools: 当前工具视图（新 loop 使用）
        require_spec: 产品路径强制 spec（0.45.8）
        session_store: 显式 SessionStore（挂载可写 journal 的唯一来源；
            带 event_archive 的恢复必须提供，禁止由读存档反推存储）
        owner_id: 无 lease 且需获取写租约时的显式运行实例 owner

    Returns:
        (新 context, 新 loop)——无 system_prompt（旧会话/损坏 JSON）返回
        (原 loop.context, 原 loop)——调用方保持现状（防御——不崩溃）
    """
    from deeparche.core.context import (
        ContextManager, SystemPromptSpec, restore_persistent_entries)
    from deeparche.core.loop import AgentLoop

    saved_system = loaded.get("system_prompt", "")
    spec = SystemPromptSpec.from_dict(loaded.get("system_spec"))
    if not saved_system:
        # 2026-08-05（第三轮审计）：旧会话/损坏 JSON 无 system_prompt——
        # 无 system 无法重建——返回当前 loop 的 context（保持现状）
        return loop.context, loop
    if require_spec and spec is None:
        raise ValueError(
            "0.45.8 需要 SystemPromptSpec：该会话不可恢复——请 /new 新建会话"
            "（不支持 auto 兼容读取/启发式迁移）")

    _checkpoint = loaded.get("checkpoint") or {}
    # P4 2026-10-22：事件日志是唯一上下文真源（load 已只读 events.jsonl）。
    _saved_events = loaded.get("events")
    _usage_ledger = _checkpoint.get("usage_ledger")
    _branch = loaded.get("branch")
    _window = loaded.get("context_window")
    _cleanup = getattr(getattr(loop, "context", None),
                       "cleanup_settings", None)
    if _branch:
        # P1-1/P1-2：durable 分支优先——事件集已由 load_window 按 target
        # 裁剪；这里只按同一全局 seq 坐标重建，不补读全量历史。
        context = ContextManager.from_branch(
            saved_system, _saved_events or [],
            next_seq=int(loaded.get("next_seq") or 0),
            usage_ledger=_usage_ledger, spec=spec, cleanup=_cleanup)
    elif _window:
        # Phase 3b：窗口化 resume——只由 durable 窗口 + 窗口/tail 事件重建；
        # prefix/pinned/tail 缺失引用按 event_id 从 EventArchive 读取。
        context = ContextManager.from_window(
            saved_system, _saved_events or [], _window,
            usage_ledger=_usage_ledger, spec=spec, cleanup=_cleanup,
            archive=loaded.get("event_archive"))
    elif not _saved_events:
        # R5 2026-10-21：事件日志是**唯一**上下文真源；缺失即数据损坏，
        # 禁止从 messages_log 回推（旧日志只是 UI 展示流）。
        # 唯一例外：**空会话**（尚无任何消息）本来就没有事件——合法。
        if transcript:
            raise ValueError(
                "resume 失败：会话缺少 events.jsonl（EventLog 真源）——"
                "拒绝从 transcript 回退重建上下文")
        context = ContextManager(
            saved_system, spec=spec,
            cleanup=_cleanup)
    else:
        # Phase A：无 durable window ⇒ 显式 UNBOUNDED 模型状态（唯一全量
        # 模型上下文；不是第二 loader，也不再以 from_events 作为 fallback）。
        context = ContextManager.from_unbounded(
            saved_system, _saved_events, usage_ledger=_usage_ledger,
            spec=spec,
            cleanup=_cleanup)
    # P1-6/Phase 2：resume/重建 Context 后立即经显式 SessionStore 挂载
    # **可写** EventJournal（窗口化/UNBOUNDED 同一路径；事件子集已来自该
    # journal，sync=False 不回灌）。失败（I/O/索引损坏）向上抛 ——
    # fail-visible，不允许“无 journal 继续命令”。
    _archive = loaded.get("event_archive")
    if _archive is not None:
        if session_store is None:
            raise RuntimeError(
                "resume 恢复携带 event_archive 但未提供 SessionStore——"
                "拒绝由读存档反推存储；请显式传 session_store")
        from deeparche.orch.session_journal import ensure_session_journal
        try:
            ensure_session_journal(
                context, session_store, _archive.session_id,
                sync=False, lease=lease, owner_id=owner_id)
        finally:
            # 读存档已被可写 journal 取代：显式关闭（SQLite 连接不泄漏）。
            if getattr(context, "event_journal", None) is not _archive:
                try:
                    _archive.close()
                except Exception:  # noqa: BLE001 —— 关闭失败不掩盖主异常
                    pass
    # S5（OUT-000245）：resume 单入口显式恢复——尾部 open 补写；已插队
    # 历史 reset 到修正时间线（在 build_request 之前；装载后立即执行）。
    # fork 目标按正常 load_window 装配时传 False：目标已是 durable 完整
    # 副本，不得在装配阶段追加/改写事件。
    if recover_interrupted:
        context.recover_interrupted_turn()
    # R5/P1-1 2026-10-21：软回退只认 EventLog 中的 RevertEvent；
    # view_count 仅保留给展示层（截断显示），不再参与 Context 重建。
    # D1（2026-10-18）：**压缩序号与存储对齐**——内存计数进程重建即归零 ⇒
    # 不修则再次压缩会重复编号（超长上下文压多次时 `#1` 反复出现）。
    # 只升不降（防回退视图把序号拉回）。
    _comp = getattr(loop, "compaction", None)
    if _comp is not None:
        if _window:
            # 窗口化 resume 的展示 transcript 只是尾页，可能不含压缩卡片；
            # 序号真源改取 durable 压缩事件（只升不降，仍需单源入口同步）。
            _n = int(loaded.get("compaction_index") or 0)
            if _n:
                from deeparche.core.compaction import COMPACTION_FIELD
                _comp.sync_index_from([{
                    COMPACTION_FIELD: {"index": _n,
                                       "summary": "", "source": "model"},
                }])
        else:
            from deeparche.orch.transcript import turn_dicts
            _comp.sync_index_from(turn_dicts(transcript))
    # 2026-08-24（persistent 分级落盘——三一致）：恢复持久化注入——
    # checkpoint 落盘（finalize_turn 每轮写入）——resume 后注入恢复
    # （每轮 user 前缀继续——模型认知/展示/历史一致——非隐含丢失）。
    # RES-094：主/子/from_branch 共用同一恢复函数（id 稳定单源）。
    restore_persistent_entries(
        context, _checkpoint.get("persistent", []))
    # 2026-09-10（S1 完整激活配套）曾在此保留 loop 上的产品私有作用域标记
    # ——P1 2026-09-16：账本迁至产品侧 components（agents.get_agent_state
    # 单点；组件对象 resume 不重建）——本处平台侧保留逻辑删除（此前 orch
    # 需认识产品私有属性名——职责分离修复）。
    # copy_from 继承全部行为配置（2026-08-05 P1-1 审计修复——resume 前后
    # 行为漂移根治）
    loop = AgentLoop.copy_from(
        loop, context=context, tools=tools, max_turns=loop.max_turns)
    return context, loop
