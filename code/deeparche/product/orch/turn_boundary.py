"""回合边界刷新（`detach` 语义配套）——**单源**（2026-10-13）。

为什么需要（真实缺口）
----------------------
平台在 `wait_policy="detach"` 下**不注入**后台结果：`core/loop.py` 只在
`wait_all` 分支 `wait_all()` + `context.inject`（detach ⇒ 直接完成）。
而**两面都设 detach**（CLI `main.py`、服务面 `api/runtime.py`）⇒ **detach 面必须
自己取回**。此前 `drain_results` 只有 CLI 交互 REPL 调用（`cli/repl.py`）——
服务面、`--task`/`--exec` **全漏** ⇒ 服务面的后台（子代理 / `background=true`
工具）结果**永久丢失**（既不进上下文、也不落盘）。

三件事（原 `cli/repl.py::_drain_background_events` 的机械部分——**逐字搬移**）
----------------------------------------------------------------------------
1. **后台结果**：`background_runner.drain_results()` → 注入下轮 `user` 前缀
   （一次性 `inject`——对齐 kilo 后台完成通知）+ **落盘 `messages_log`**
   （注入是一次性前缀、不落盘 ⇒ 用户退出/不发消息则永久丢失；
   2026-08-05 审计修复的既有语义，**必须保留**）；
2. **能力变更通知**（A5）：skills 先 `refresh_if_changed()`（P1 独立懒刷新——
   不在 hot_reload），随后 `capabilities.take_notices(...)` → 同模板（提示 +
   注入 + 落盘）；取走即清空（不重复通知）；
3. **快照刷新**：`capabilities.sync_snapshot(...)` → 下次对比基线保持最新。

职责边界（**职责分离**）
------------------------
- 本模块只做**机制**（取回 / 注入 / 落盘 / 刷新）——**不打印**：返回应展示的行，
  由各面决定展示方式（CLI 打印；服务面经事件流发出）；
- `subagent_mgr` 非空 ⇒ 顺带 `background_runner.tick()`（子代理待决审批推进——
  与展示层的 tick 同语义，幂等）。

缓存安全（红线）
----------------
只做 **`user` 前缀注入 + 消息尾部追加**——装配期 `system`/`tools` 字节零触碰。
"""

from __future__ import annotations

import threading
import warnings
from typing import Any

from deeparche.core.inject_texts import inject_text
from deeparche.product.orch.system_notice import wrap

#: 内置默认热重载应用文案（键 `hot_reload_applied`——键集单源
#: `core.inject_texts.INJECT_MESSAGE_KEYS`）。
#:
#: 可配的**只有这段文案**：`wrap("hot_reload", ...)` 的 marker 是**协议**
#: （面按它把该行归因为系统通知、并以系统样式呈现）⇒ 不进模板、不可配。
#: `{names}` = 本次已应用的源名列表（`, ` 连接）——**覆盖时必须保留该占位**，
#: 否则模型只知道"变了"却不知道哪一面变了（正是本条通知要消除的歧义）。
DEFAULT_HOT_RELOAD_APPLIED = "工具面已应用变更：{names}（下一回合生效）"

#: 边界失败告警去重（每类一次——避免每回合刷屏；REAL-13 B3 2026-10-21）。
_WARNED: set[str] = set()
_WARN_LOCK = threading.Lock()


def _warn_once(key: str, message: str) -> None:
    with _WARN_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    warnings.warn(message, RuntimeWarning)


def flush_turn_boundary(*, background_runner: Any = None,
                        context: Any = None,
                        messages_log: list[dict] | None = None,
                        components: Any = None,
                        work_dir: str | None = None,
                        subagent_mgr: Any = None,
                        inject_messages: dict | None = None) -> list[tuple[str, str]]:
    """回合边界刷新——返回**结构化展示行** `[(kind, text)]`（不打印）。

    2026-10-13（**真实终端验证后修正**）：返回类型由 `list[str]` 改为
    `[(kind, text)]`——**两类信息必须分别呈现**：

    - 三类均经 `context.inject(...)` 落 **`sys_notice` 事件**（模型可见 user +
      `kind`；transcript 侧保留 notice 记录）——`messages_log` 由 transcript
      派生，本模块不再 append；
    - `"apply"`（热重载已应用）同样落事件——resume 后仍能看到"工具面已应用
      变更"（工具面在历史里凭空变了）。

    Args:
        background_runner: 后台任务容器（None = 无后台能力 ⇒ 跳过①）
        context: 上下文（事件注入目标；None ⇒ 不注入）
        messages_log: 兼容签名位（**不再写入**；缓存由 transcript 派生）
        components: 装配结果（取 `skill_manager` / `mcp_manager` 做通知与快照）
        work_dir: 工作目录（快照落点基准；None ⇒ 跳过③）
        subagent_mgr: 子代理管理器（非空 ⇒ 顺带 `tick()`）
        inject_messages: `[prompts].inject_messages` 解析结果（None = 未配置 ⇒
            内置默认）。**由装配侧显式传入**并转发给两处消费点（热重载行 +
            能力变更行）——本模块不自己读配置（读取入口单一）。

    Returns:
        结构化行列表（应用行在前、后台结果行次之、能力变更行最后）。
    """
    lines: list[tuple[str, str]] = []

    # ⓿ **热重载应用**（2026-10-13 时机改造）：探测实时（5s 轮询），应用挂本边界。
    # **必须最先**——apply 会触发源 refresh，而 refresh 才会让能力面记录"变更"
    # ⇒ ② 的 `take_notices` 才能取到"本次应用产生的变更"并通知（否则通知滞后一轮）。
    if components is not None:
        _hot = getattr(components, "hot_reload_manager", None)
        if _hot is not None:
            try:
                _applied = _hot.apply_pending()
                if _applied:
                    # **系统通知**（2026-10-14 认知偏差修复）：工具面已变——模型
                    # **必须知道**（否则可能继续用旧工具名）⇒ 带标记**注入 + 落盘**；
                    # 展示仍走系统样式（DIM——由面按 kind 决定，不按用户消息渲染）
                    _body = inject_text(
                        inject_messages, "hot_reload_applied",
                        DEFAULT_HOT_RELOAD_APPLIED).format(
                            names=", ".join(_applied))
                    _msg = wrap("hot_reload", _body)
                    lines.append(("apply", _msg))
                    if context is not None:
                        try:
                            context.inject(_msg, kind="hot_reload")
                        except Exception as exc:                 # noqa: BLE001
                            _warn_once("hot_reload_inject",
                                       f"[turn-boundary] 热重载注入失败: {exc}")
            except Exception as exc:                             # noqa: BLE001
                _warn_once("hot_reload_apply",
                           f"[turn-boundary] 热重载应用失败: {exc}")

    # ① 后台结果（detach 配套：结果必须由面取回并注入 + 落盘）
    if background_runner is not None:
        try:
            completed = background_runner.drain_results() or []
        except Exception as exc:                                 # noqa: BLE001
            _warn_once("background_drain",
                       f"[turn-boundary] 后台结果取回失败: {exc}")
            completed = []
        if completed:
            _raw = [str(t) for t in completed]
            _bg = [wrap("background", _t) for _t in _raw]
            lines.extend(("background", _m) for _m in _bg)
            if context is not None:
                try:
                    context.inject("\n".join(_bg), kind="background")
                except Exception as exc:                         # noqa: BLE001
                    _warn_once("background_inject",
                               f"[turn-boundary] 后台结果注入失败: {exc}")

    # ② 能力变更通知 + ③ 快照刷新（同一家族——技能/MCP 变更可见性）
    if components is not None:
        # ②-a（P1 2026-11-30）skills 独立懒刷新——**必须先于 take_notices**：
        # 本边界发现的增删改才会被同一出口取走并通知（否则滞后一轮）。
        # skills 已不属于 hot_reload（无 skills 源），此调用是其唯一主动刷新点。
        _refresh = getattr(getattr(components, "skill_manager", None),
                           "refresh_if_changed", None)
        if callable(_refresh):
            try:
                _refresh()
            except Exception as exc:                             # noqa: BLE001
                _warn_once("skill_refresh",
                           f"[turn-boundary] 技能库刷新失败: {exc}")
        try:
            from deeparche.product.orch import capabilities as _caps

            notices = _caps.take_notices(
                getattr(components, "skill_manager", None),
                getattr(components, "mcp_manager", None),
                inject_messages=inject_messages) or []
            if notices:
                _nt = [wrap(_k, _t) for _k, _t in notices]
                lines.extend(("notice", _m) for _m in _nt)
                if context is not None:
                    for (_ck, _ct), _cwrapped in zip(notices, _nt):
                        try:
                            context.inject(_cwrapped, kind=_ck)
                        except Exception as exc:                 # noqa: BLE001
                            _warn_once("capabilities_inject",
                                       f"[turn-boundary] 能力通知注入失败: {exc}")
            if work_dir:
                _caps.sync_snapshot(
                    work_dir,
                    getattr(components, "skill_manager", None),
                    getattr(components, "mcp_manager", None))
        except Exception as exc:                                 # noqa: BLE001
            _warn_once("capabilities",
                       f"[turn-boundary] 能力通知/快照失败: {exc}")

    # 子代理待决审批推进（幂等；服务面把 tick 接成自己的审批推进器）
    if subagent_mgr is not None and background_runner is not None:
        tick = getattr(background_runner, "tick", None)
        if callable(tick):
            try:
                tick()
            except Exception as exc:                             # noqa: BLE001
                _warn_once("subagent_tick",
                           f"[turn-boundary] 子代理审批推进失败: {exc}")
        else:
            # 防御：tick 未接线（重装配漏接）——不抛 NoneType，但必须可见。
            _warn_once("subagent_tick_missing",
                       "[turn-boundary] 子代理审批推进未接线"
                       "（background_runner.tick 缺失）")

    # ④ **内部事件**（用户可见、**模型不可见**——2026-10-17 用户裁定）：
    #    标题命名 / 审批结果等经 `internal_events` **排队**（产生点常拿不到
    #    `messages_log`：`auto_title` 在后台线程、`audited_decision` 有 10 个
    #    调用面）⇒ 在此**单点**落盘并返回展示行（与后台结果/能力变更同机制）。
    from deeparche.product.orch.internal_events import drain
    from deeparche.product.orch.roles import BOUNDARY_INTERNAL_PREFIX

    for _ev in drain():
        _sub = str(_ev.get("kind") or "")
        _text = str(_ev.get("text") or "")
        # approval 不落 sys_internal（B1；P5.1c 才事件化）——可见告警一次。
        if _sub == "approval":
            _warn_once("approval_internal",
                       "[turn-boundary] approval 内部事件暂不落事件（P5.1c）")
            lines.append((BOUNDARY_INTERNAL_PREFIX + _sub, _text))
            continue
        if not _ev.get("persisted"):
            _extra = {k: v for k, v in _ev.items()
                      if k not in ("kind", "text", "persisted")}
            payload = {"kind": _sub, "text": _text, **_extra}
            append = getattr(context, "append_control", None)
            if callable(append):
                try:
                    append("sys_internal", payload,
                           critical=(_sub == "title"))
                except Exception as exc:                         # noqa: BLE001
                    _warn_once("internal_event",
                               f"[turn-boundary] 内部事件落盘失败: {exc}")
            else:
                _warn_once("internal_event_no_context",
                           "[turn-boundary] 无 context——内部事件未落盘")
        lines.append((BOUNDARY_INTERNAL_PREFIX + _sub, _text))

    return lines
