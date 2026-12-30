"""
产品运行时（B3 2026-09-12——对外服务面：任意前端）。

定位（产品分层：产品编排 → **产品 api** → 产品展示）：
- 本模块是产品对"展示层/服务层"的**稳定面**：装配 + 会话 + 命令 + 回合 +
  成本——全部经回调注入（emit/confirm/select/on_event），**零展示依赖**
  （不 import cli/prompt_toolkit/ANSI——CLI 只是消费者之一，WebUI/服务/
  批处理同构复用）。
- `Agent` 门面 = 本运行时的极简包装（教学入口）；`product.cli` = 另一个
  展示层（终端）。

用法（服务/批处理——无终端）：

    rt = ProductRuntime(work_dir=".", provider="deepseek")
    result = rt.run("分析当前目录", on_approval=lambda info: "approve")
    print(result.final_content, rt.cost_summary())
    for ev in rt.stream("继续"):          # 增量渲染（DisplayEvent 流）
        ...
    _att = rt.attach("controller")
    rt.execute_command(_att.attachment_id, "/sessions", emit=print)
    rt.close()

公共契约：见 code/deeparche/CONTRACT.md（产品稳定面）。
"""

from __future__ import annotations

import math
import os
import queue
import time
import uuid
import threading
import warnings
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from deeparche.core.event_window import DEFAULT_PAGE_LIMIT
from deeparche.product.api.display import (
    ApprovalInfo,
    Attachment,
    AttachmentError,
    AttachConflict,
    CostReportInfo,
    EventEnvelope,
    EVENTS_SINCE_DEFAULT_LIMIT,
    EVENTS_SINCE_MAX_LIMIT,
    PermissionDenied,
    SessionNotOpen,
    SessionRef,
    Snapshot,
    StaleGeneration,
    TurnCostInfo,
    event_detail_from_journal,
    events_since_from_journal,
    interaction_window_page_from_window,
    snapshot_from_window,
)
from deeparche.product.orch.approval_api import (
    APPROVAL_LIST_DEFAULT_LIMIT,
    validate_approval_list_limit,
)
from deeparche.product.orch.config_manager import (
    CONFIG_BACKUPS_DEFAULT_LIMIT,
)
from deeparche.product.orch.input_queue import (
    KIND_CONFIRM,
    KIND_USER_TEXT,
    QUEUE_LIST_DEFAULT_LIMIT,
    InputHandlers,
    InputQueue,
    validate_queue_list_limit,
)
from deeparche.orch.service.stream import TurnEventMailbox

if TYPE_CHECKING:  # 注解用（运行期经函数内导入——保持模块导入轻量）
    from deeparche.product.harness.page import (
        CostPageMeta,
        EventPageMeta,
        PageResult,
    )
    from deeparche.product.orch.config import SessionOverrides
    from deeparche.product.orch.session_branch import (
        BranchInfo,
        ForkResult,
        RevertPlan,
        RevertResult,
        UndoResult,
    )
    from deeparche.product.orch.transcript_view import InteractionWindowPage

__all__ = [
    "ProductRuntime", "EVENTS_SINCE_DEFAULT_LIMIT", "EVENTS_SINCE_MAX_LIMIT",
]


def _branch_api_error(exc: BaseException) -> BaseException:
    """分支领域错误 → 产品 API 稳定错误（target 错误原样透传）。"""
    from deeparche.product.orch.session_branch import (
        BranchSessionInactive,
    )
    if isinstance(exc, BranchSessionInactive):
        return SessionNotOpen(str(exc))
    return exc


def _args_display(arguments: Any) -> str:
    """审批参数 → 展示文本（**JSON**——批 B6 2026-09-24）。

    服务面确认卡（WebUI/飞书）直接展示 `args_display`；此前用 `str(dict)`
    = Python repr（单引号 `{'command': '…'}`）——观感差且不可复制为 JSON。
    非 dict（字符串/None/其它）保持 `str` 原样（调用方已决定形状）。
    """
    if isinstance(arguments, dict):
        try:
            import json
            return json.dumps(arguments, ensure_ascii=False)
        except Exception:  # noqa: BLE001 —— 不可序列化 → 退回 str（可见）
            return str(arguments)
    return str(arguments or "")

_CONFIG_TARGETS = ("deeparche", "permissions")


def _config_target_path(work_dir: str, target: str) -> Path:
    """配置 target 只允许类型名；拒绝绝对路径/未知类型。"""
    if target not in _CONFIG_TARGETS:
        raise ValueError(
            f"target 只允许 deeparche|permissions，收到 {target!r}")
    if target == "deeparche":
        from deeparche.product.orch.config import config_write_target
        return Path(config_write_target(work_dir))
    from deeparche.product.orch.config import permission_write_target
    return Path(permission_write_target(work_dir))


def _config_manager(work_dir: str, target: str):
    from deeparche.product.orch.config_manager import ConfigManager
    return ConfigManager(
        _config_target_path(work_dir, target),
        kind=target,
        new_mode=0o600 if target == "deeparche" else 0o644,
    )

_DONE = object()  # stream 线程结束哨兵


def _turn_lifecycle_target(owner: Any) -> Any:
    try:
        return object.__getattribute__(owner, "_manager")
    except AttributeError:
        return owner


def _turn_tracker(owner: Any) -> tuple[Any, threading.Condition]:
    target = _turn_lifecycle_target(owner)
    data = target.__dict__
    cond = data.get("_turn_lifecycle_cond")
    if cond is None:
        cond = threading.Condition()
        data["_turn_lifecycle_cond"] = cond
        data.setdefault("_active_turns", {})
        data.setdefault("_turn_entry_seq", 0)
        data.setdefault("_turn_cancel_waiters", set())
    return target, cond


def _begin_turn_work_for(owner: Any) -> int:
    target, cond = _turn_tracker(owner)
    with cond:
        data = target.__dict__
        seq = int(data.get("_turn_entry_seq", 0) or 0) + 1
        data["_turn_entry_seq"] = seq
        active = data.setdefault("_active_turns", {})
        active[seq] = {"state": "running",
                       "thread": threading.get_ident()}
        return seq


def _finish_turn_work_for(owner: Any, entry_id: int) -> None:
    target, cond = _turn_tracker(owner)
    with cond:
        target.__dict__.setdefault("_active_turns", {}).pop(entry_id, None)
        cond.notify_all()


def _turn_lifecycle_state_for(owner: Any) -> str | None:
    target, cond = _turn_tracker(owner)
    with cond:
        active = target.__dict__.get("_active_turns") or {}
        if not active:
            return None
        if any(bool(e.get("state") == "retiring")
               for e in active.values()):
            return "retiring"
        return "running"


def _mark_turns_retiring_for(owner: Any) -> list[Callable[[], None]]:
    target, cond = _turn_tracker(owner)
    with cond:
        data = target.__dict__
        waiters = list(data.get("_turn_cancel_waiters") or ())
        for entry in (data.get("_active_turns") or {}).values():
            entry["state"] = "retiring"
        cond.notify_all()
    return waiters


def _register_turn_cancel_waiter_for(
        owner: Any, callback: Callable[[], None]) -> None:
    target, cond = _turn_tracker(owner)
    with cond:
        target.__dict__.setdefault("_turn_cancel_waiters", set()).add(callback)


def _unregister_turn_cancel_waiter_for(
        owner: Any, callback: Callable[[], None]) -> None:
    target, cond = _turn_tracker(owner)
    with cond:
        target.__dict__.setdefault("_turn_cancel_waiters", set()).discard(
            callback)


def _wait_turn_lifecycle_settled_for(
        owner: Any, timeout: float | None = None) -> bool:
    target, cond = _turn_tracker(owner)
    deadline = (None if timeout is None
                else time.monotonic() + float(timeout))
    with cond:
        while (target.__dict__.get("_active_turns") or {}):
            if deadline is None:
                cond.wait()
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            cond.wait(remaining)
        return True


def _payload_cancel_requested(payload: Any) -> bool:
    flag = payload.get("_turn_cancel_flag") if isinstance(payload, dict) \
        else None
    if flag is None:
        return False
    try:
        return bool(flag.is_set())
    except Exception:  # noqa: BLE001 —— 非 Event 对象视为未取消
        return False


def _pre_cancelled_result() -> Any:
    from deeparche.orch.turn import TurnResult
    return TurnResult(
        final_content="", reasoning_text="", tool_msgs=[],
        cancelled=True, dropped=0)


def _stop_hot_reload(components: Any) -> None:
    """停止组件上的热重载管理器（幂等；退出/重装配路径不冒泡）。

    P1-2（REFACTOR-001）：旧 manager 只服务旧 master——发布新装配前必须
    停止，否则旧线程继续对旧注册表刷新。
    """
    hot = (getattr(components, "hot_reload_manager", None)
           if components is not None else None)
    if hot is None:
        return
    try:
        hot.stop()
    except BaseException:            # 退出路径不冒泡（与 MCP 同语义）
        pass


#: `_assemble_workspace` 会写的实例活引用（事务快照/回滚的**唯一清单**）。
_ASSEMBLY_STATE_FIELDS = (
    "_toml_config", "hooks", "skill_manager", "presets", "sandbox_mode",
    "_sandbox_source", "sandbox", "_tools_cfg", "_media_exts", "_sandbox_cfg",
    "_sandbox_failure", "_custom_register_tools", "_register_tools",
    "_subagent_child_tools", "args", "_session_overrides", "_active_provider",
    "_active_model", "_active_agent", "_render_ctx", "assembly", "components",
    "session_mgr", "_messages", "_runtime", "_session_id_override",
    "last_content", "_closed", "_active_decider", "_subagent_mgr",
    "_session_decider",
    "_providers", "_cost_presets", "_pricing_source", "_provider", "_model",
    "_pending_restore_plan", "_restore_info", "work_dir",
    "_display_page_size", "_display_page_cache_pages", "_command_visibility",
    "_input_history", "_branch_plans",
)

#: 重装配生命周期报告顺序（P2-2；`rebuilt` 只列实际执行的项）。
_ASSEMBLY_REBUILT_ORDER = (
    "workspace", "session", "commands", "channel_tools", "tool_view",
    "hot_reload",
)

_MISSING = object()

#: 子代理运行状态提示节流（旧 CLI `runner.tick` 每 10s `⟳ 子代理运行中`）。
#: R5b（2026-12-09）：只在既有审批 tick 内调用（同一 0.1s 轮询——不新增
#: tick/扫描源），输出经交互面注入的 `notice` 即时通道（服务面静默）。
_SUBAGENT_STATUS_INTERVAL_S = 10.0

#: `/sessions` 候选数据 TTL（秒）。只服务 `_candidate_arg_data("sessions")`
#: 的按键级补全：1.0s 内复用同一会话列表，过期/session_mgr/work_dir 变化
#: 后重读；`ProductRuntime.sessions()` 公共语义不变。
_CANDIDATE_SESSIONS_TTL_S = 1.0


def _snapshot_assembly_state(runtime: Any) -> dict[str, Any]:
    """入口快照：只取实例 `__dict__`（不经 `__getattr__` 组合委托）。"""
    data = object.__getattribute__(runtime, "__dict__")
    return {name: data.get(name, _MISSING) for name in _ASSEMBLY_STATE_FIELDS}


def _restore_assembly_state(runtime: Any, snapshot: dict[str, Any]) -> None:
    """失败回滚到入口快照（缺失字段同样恢复为缺失）。"""
    data = object.__getattribute__(runtime, "__dict__")
    for name, value in snapshot.items():
        if value is _MISSING:
            data.pop(name, None)
        else:
            data[name] = value


def _snapshot_channel_state(ledger: dict[str, dict]) -> dict[str, dict]:
    """渠道事务快照：names / registry / registry 内容 / catalog 内容全量。"""
    state: dict[str, dict] = {}
    for name, record in ledger.items():
        registry = record.get("registry")
        catalog = record.get("catalog")
        state[name] = {
            "record": record,
            "names": list(record.get("names") or ()),
            "registry": registry,
            "registry_snapshot": (registry.snapshot()
                                  if hasattr(registry, "snapshot") else None),
            "catalog": catalog,
            "catalog_entries": (dict(getattr(catalog, "entries", {}) or {})
                                if catalog is not None else None),
        }
    return state


def _restore_channel_state(ledger: dict[str, dict],
                           state: dict[str, dict]) -> None:
    """恢复渠道事务入口前的全部可变状态（含失败新建的 binding）。"""
    for name in list(ledger):
        if name not in state:
            del ledger[name]
    for name, saved in state.items():
        record = ledger.get(name)
        if record is None:
            record = saved["record"]
            ledger[name] = record
        record["names"] = list(saved["names"])
        record["registry"] = saved["registry"]
        record["catalog"] = saved["catalog"]
        registry = saved["registry"]
        if registry is not None and saved["registry_snapshot"] is not None:
            registry.restore(saved["registry_snapshot"])
        catalog = saved["catalog"]
        if catalog is not None and saved["catalog_entries"] is not None:
            catalog.entries = dict(saved["catalog_entries"])


def _close_writer_journal(components: Any, *, where: str) -> None:
    """关闭当前 Context 的可写 event journal（detach + close，幂等）。

    R1（2026-12-20）：主会话 journal 可能由平台 ``ensure_session_journal``
    在装配 scope 之外挂载（pending 首轮/命令物化）。``ProductRuntime.close``
    与工作区重载提交点用本 helper 兜底收口——只关闭 writer journal，不触碰
    只读 display journal；失败必须可见（不新增静默吞）。
    """
    context = getattr(components, "context", None)
    journal = (getattr(context, "event_journal", None)
               if context is not None else None)
    if journal is None:
        return
    try:
        detach = getattr(context, "detach_event_journal", None)
        if callable(detach):
            detach()
        journal.close()
    except BaseException as exc:            # noqa: BLE001 —— 退出路径不冒泡
        warnings.warn(
            f"[runtime] {where}关闭会话 event journal 失败: "
            f"{type(exc).__name__}: {exc}",
            RuntimeWarning, stacklevel=2)


def _discard_new_assembly(result: Any) -> None:
    """失败路径回收**本次新建**的装配资源（旧运行时零触碰）。"""
    if result is None:
        return
    components = getattr(result, "components", None)
    _stop_hot_reload(components)
    mcp = getattr(components, "mcp_manager", None)
    if mcp is not None:
        try:
            mcp.stop_all()
        except BaseException:        # 回收路径不冒泡
            pass
    keeper = getattr(components, "cache_keeper", None)
    if keeper is not None:
        try:
            keeper.stop()
        except BaseException:        # 回收路径不冒泡
            pass
    scope = getattr(result, "scope", None)
    if scope is not None:
        try:
            scope.close()
        except BaseException:        # 回收路径不冒泡
            pass


def live_thinking_state(components: Any) -> tuple[bool, str] | None:
    """live adapter thinking 投影（F0/PLAN-000422 T1 单一真源）。

    `/thinking` 的写入点是 `components.adapter`（与 `llm.adapter` 同一实例，
    见 `orch/providers.rebuild_llm`）——命令上下文、startup、restore_info
    都从这里派生，不重算模型配置、不另存状态。

    Returns:
        `(enabled, effort)`；`None` = adapter/thinking 不可用（未装配或测试
        替身）——调用方回退 args。
    """
    adapter = getattr(getattr(components, "llm", None), "adapter", None)
    if adapter is None:
        adapter = getattr(components, "adapter", None)
    cfg = getattr(adapter, "thinking", None)
    if cfg is None:
        return None
    return (bool(getattr(cfg, "enabled", True)),
            str(getattr(cfg, "effort", "") or ""))


class _CompletionState:
    """`CompletionContext.state` 的只读投影（产品 API 层）。

    只暴露属性读取、不提供任何写方法；命令自己的 active provider 经此读取
    当前运行态。属性如实反映运行态，读取失败由 resolver 的异常边界转空
    active（候选面不得阻断输入）。
    """
    __slots__ = ("_rt",)

    def __init__(self, runtime: Any) -> None:
        self._rt = runtime

    @property
    def provider(self) -> str:
        return str(getattr(self._rt, "_active_provider", "") or "")

    @property
    def model(self) -> str:
        return str(getattr(self._rt, "_active_model", "") or "")

    @property
    def agent(self) -> str:
        return str(getattr(self._rt, "_active_agent", "") or "")

    @property
    def thinking(self) -> tuple[bool, str] | None:
        return live_thinking_state(getattr(self._rt, "components", None))

    @property
    def sandbox_mode(self) -> str:
        return str(getattr(self._rt, "sandbox_mode", "") or "")

    @property
    def verbose(self) -> bool:
        return bool(getattr(
            self._rt, "_verbose",
            getattr(getattr(self._rt, "args", None), "verbose", False)))

    @property
    def cost_display(self) -> bool:
        return bool(getattr(self._rt, "_cost_display", True))

    @property
    def work_dir(self) -> str:
        return str(getattr(self._rt, "work_dir", "") or "")

    @property
    def approval_mode(self) -> str:
        from deeparche.product.orch import approval_modes
        status = approval_modes.status(
            self.work_dir, provider=self.provider or None)
        return str(status.get("mode") or "")

    @property
    def approval_presenter(self) -> str:
        from deeparche.product.orch import approval_presenters
        plan = approval_presenters.resolve(self.work_dir)
        return str(plan.declared or "")


class WorkspaceAssembler:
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

    def _assemble_workspace(self, target: str, *,
                            bind_new_session_journal: bool = False) -> dict:
        """工作区装配（**单源**——构造期与工作区重载期同一段代码）。

        把 `target` 作为工作区：加载配置 / 权限 / 指令 / 技能 / MCP / 预设 / 沙箱
        → 重注册工具 → **重装配**（`assemble_session`——它本身建**新会话**，
        `assembly.py` 的 `current_session_id = session.session_id`）→ 提交活引用。

        **为什么是"重装配"而不是"窄化重建"**：配置 / 权限 / 指令 / 技能 / MCP /
        预设全部在装配期固化 ⇒ 只重建执行面（sandbox/工具闭包/渲染/会话目录/
        checkpoint）会让"切到新项目后那里的 `AGENTS.md` / 权限 / 技能不生效"。

        **事务边界（P1-1）**：入口快照所有会写的 `self.*`；build（含渠道工具
        投影与命令注册）只写局部对象/新装配；任何失败回收新装配并恢复快照；
        旧 hot_reload 只在提交时停止。返回生命周期报告（P2-2）供
        `product/orch/reload.py` 透传给命令层（`/cd`、`/workspace use`）。
        """
        from deeparche.product.orch.config_compose import (
            resolve_agent_directory_settings,
            resolve_media_exts,
            resolve_tool_paths,
        )
        from deeparche.orch.model_config import resolve_model_config
        from deeparche.product.orch.assembly import AssemblyConfig, assemble_session
        from deeparche.product.orch.config import (
            load_config,
            resolve_session_config,
        )

        # P1-1（REFACTOR-001）：可预检失败必须发生在任何状态变更之前——
        # 渠道 binding 的 root 存在性检查不改 work_dir/attachment/generation。
        self._preflight_channel_tools()
        work_dir = target
        old_components = getattr(
            getattr(self, "assembly", None), "components", None)
        state = _snapshot_assembly_state(self)
        channel_state = _snapshot_channel_state(self._channel_tools)
        result = None
        # RES-089：工作区重装配 = 当前会话切换；提交新 store 后释放旧租约。
        _old_session_mgr = getattr(self, "session_mgr", None)
        try:
            _record_workdir_trust(work_dir, policy=self.trust_policy)
            if self._ctor["load_env"]:
                # 来源层 .env 加载（A′5——与 CLI 同源；精确 > 模糊）
                from deeparche.product.orch.env import load_env as _load_env
                _load_env(work_dir)
            toml_config = load_config(work_dir)
            # 会话级配置（唯一解析入口——2026-09-13 配置加载语义重设计：
            # 服务面消费配置 + 显式覆盖；展示层不再拍平/注入默认值）
            session_defaults = resolve_session_config(toml_config)
            # 输入历史 API（workspace-scoped；路径/读写/上限/原子性单源在
            # product/orch/input_history；重装配按新 work_dir/配置重建）。
            from deeparche.product.api.input_history import InputHistoryAPI
            input_history = InputHistoryAPI(
                work_dir,
                max_entries=session_defaults.display_input_history_max,
                max_bytes=session_defaults.display_input_history_max_bytes,
                lock_timeout=(
                    session_defaults.display_input_history_lock_timeout),
            )

            # 活动供应商解析（2026-09-16 U1——单源 resolve_active_provider：
            # 与 CLI 同一实现；服务面差异仅"缺省链含 session_defaults.agent_provider"
            # 与"失败直接抛"（ProviderResolutionError ⊂ ValueError）
            from deeparche.product.orch.app import resolve_active_provider
            _resolved = resolve_active_provider(
                toml_config, provider=self._ctor["provider"],
                default_provider=session_defaults.agent_provider,
                model=self._ctor["model"], api_key=self._ctor["api_key"])
            providers = _resolved.providers
            spec = _resolved.spec
            model_name = _resolved.model
            key = _resolved.api_key
            cost_presets = _resolved.cost_presets
            pricing = _resolved.pricing
            model_cfg = resolve_model_config(
                model_name, toml_config, {},
                model_map=getattr(spec, "model_map", None))
            media_exts = resolve_media_exts(toml_config.get("tools"))
            tools_cfg = toml_config.get("tools", {})

            # P0-1（REFACTOR-001）：不得在此重置 `on_approval`——它是 Display/
            # 宿主的活绑定（Display.start 注入审批回调），由 Display.stop
            # 负责恢复旧绑定。装配只消费 `self.on_approval`（如 run）。
            # [hooks] paths 接线（0.6.1 修复——此前仅 CLI 消费；显式 hooks 参数优先）
            hooks = self._ctor["hooks"]
            if hooks is None:
                from deeparche.product.orch.app import load_global_hooks
                hooks = load_global_hooks(toml_config, work_dir)
            hooks = list(hooks or [])
            # Skills 接线（0.6.1 修复——与 CLI 同源：默认目录 + [skills] 追加）
            from deeparche.builtin.skills import register_skill_tools
            from deeparche.product.orch.app import (
                make_mcp_manager,
                make_skill_manager,
                register_subagent_tool,
            )
            skill_manager = make_skill_manager(work_dir, toml_config)
            skill_manager.discover()
            # 预设发现（0.7 接线补齐——与 CLI 同源：默认目录 + [agents] directories）
            from deeparche.product.orch.agents import AgentCatalog
            _agent_settings = resolve_agent_directory_settings(toml_config)
            presets = AgentCatalog.discover(
                work_dir,
                extra_dirs=list(_agent_settings.values),
                include_defaults=_agent_settings.include_defaults)
            # OUT-000161：通用启动面——agent 只做**已发现预设的选择**；
            # 不复制 assembly 的 fallback（None/未知都在装配层之外显式处理）。
            _agent = self._ctor.get("agent")
            default_preset = None
            start_preset = None
            start_preset_name = "code"
            if _agent:
                start_preset = presets.get(_agent)
                if start_preset is None:
                    raise ValueError(f"未知 agent preset: {_agent!r}")
                default_preset = start_preset
                start_preset_name = _agent
            # 工具面策略（0.50.0）：global + 启动智能体 -> 单一 effective。
            from deeparche.product.tools.policy import effective_policy
            _policy_preset = start_preset or presets.get("code")
            _startup_policy = effective_policy(
                tools_cfg,
                getattr(_policy_preset, "tool_policy", None),
                agent_source=(
                    f"智能体预设 {_policy_preset.name!r}"
                    if _policy_preset is not None else "内置默认"))
            # 沙箱解析与创建（0.8.0 审计 B3 修复——接线与 CLI 同源：
            # 参数 > [sandbox].mode > auto；失败策略经 sandbox_policy 单源——
            # 批 A 2026-09-18：**默认 raise**（fail fast——服务面必须知道没有
            # 沙箱保护）；显式 [sandbox].failure="fallback" 时可见降级
            # （warnings 告警——禁止静默直连）；Docker 不可用的内部降级仍由
            # create_sandbox 自身 warnings 显式提示）
            from deeparche.product.orch.sandbox_policy import (
                build_sandbox as _build_sandbox,
            )
            from deeparche.product.orch.sandbox_policy import (
                resolve_sandbox_failure as _resolve_failure,
            )
            from deeparche.product.orch.sandbox_policy import (
                resolve_sandbox_env_whitelist as _resolve_env_wl,
            )
            from deeparche.product.orch.sandbox_policy import (
                resolve_sandbox_limits as _resolve_sb_limits,
            )
            sandbox_cfg = toml_config.get("sandbox") or {}
            failure = _resolve_failure(sandbox_cfg, face_default="raise",
                                       where="ProductRuntime [sandbox].failure")
            sandbox_mode = (self._ctor["sandbox_mode"]
                            or sandbox_cfg.get("mode", "auto"))
            # 模式来源（OUT-000240 `/sandbox status`）：显式 > toml > fallback
            sandbox_source = (
                "显式 sandbox 参数" if self._ctor["sandbox_mode"]
                else ("[sandbox].mode" if sandbox_cfg.get("mode")
                      else "fallback:auto"))
            sandbox = _build_sandbox(
                mode=sandbox_mode, work_dir=work_dir,
                max_capability_level=sandbox_cfg.get(
                    "max_capability_level", "write"),
                failure=failure,
                warn=lambda msg: warnings.warn(
                    f"[runtime] {msg}", RuntimeWarning),
                env_whitelist=_resolve_env_wl(toml_config),
                limits=_resolve_sb_limits(toml_config),
            )
            # 保存装配输入——`_assemble_workspace`（工作区重载复用）需要它们
            custom_register_tools = self._ctor["register_tools"]
            if custom_register_tools is not None:
                # 自定义注册器：**不猜测**它的工具名 ⇒ 子实例工具面走平台 clone
                # （＝注入前行为；F3 的子实例装配只对产品自带注册面成立）
                register_tools = custom_register_tools
                subagent_child_tools = None
            else:
                register_tools, subagent_child_tools = default_tool_registrars(
                    work_dir, tools_cfg, media_exts, sandbox,
                    # 0.50.0 Phase 3：定义池按全局 [tools.policy] 注册；
                    # per-agent 准入由 CapabilitySetBuilder 应用。
                    effective_policy=None,
                    # U2 2026-09-16：persistent 工具族与 CLI 同源注册——
                    # context 延迟绑定（self.components 在装配后填充）
                    context_getter=lambda: self.components.context,
                    # 会话级工具状态（2026-10-13）：服务面自己的活会话 id
                    # （延迟绑定——同一进程可有多个 runtime/会话 ⇒ 不能用进程级全局）
                    session_id_getter=lambda: self.session_id,
                    process_owner=getattr(self, "process_owner", None))

            args = SimpleNamespace(
                thinking=model_cfg.get("thinking", True),
                thinking_effort=model_cfg.get("thinking_effort"),
                # 会话级字段（max_turns / compaction）已迁出 args——
                # 见 session_overrides + 装配层合并（2026-09-13 重设计）
                auto_title=False, verbose=False,
            )
            # 会话级显式覆盖（2026-09-13 配置加载语义重设计）：服务端参数——
            # 有效值由装配层单点合并（显式 > 智能体预设 > toml 四层 > 域默认）
            session_overrides = self._ctor["session_overrides"]
            from deeparche.product.orch.paths import sessions_dir
            from deeparche.product.orch.tools_loader import (
                load_tool_registrars,
                stamp_user_scope,
            )
            # 会话目录随 work_dir（A′5——服务场景 work_dir 与落盘位置一致）
            # 2026-10-13（构造单源）：改经 `make_session_store`——同时装上会话旁路产物
            # 名册（工具状态等随复制/移动/删除一起走）
            # PLAN-000446 Phase 2：产品默认 SQLite（每会话 session.meta.json + session.db）
            from deeparche.product.orch.session_store import make_session_store
            session_mgr = make_session_store(sessions_dir(work_dir))
            # [tools] paths 接线（A′5）；归属戳记（2026-09-15——scope="user"
            # 供热重载注销——与 CLI 路径同源）；策略拒绝在 entry import 前短路。
            tool_registrars = stamp_user_scope(load_tool_registrars(
                resolve_tool_paths(tools_cfg), work_dir,
                # 定义池 = 全局策略；per-agent 准入在 scoped 构建时应用
                policy=None,
                source_prefix="user_tools"))
            if tool_registrars:
                from deeparche.product.tools.namespace import (
                    make_user_registrar_group,
                )
                tool_registrars = [make_user_registrar_group(
                    tool_registrars,
                    config_scope=str((tools_cfg or {}).get(
                        "config_scope") or "scoped"),
                    policy=None)]
            # H1 2026-09-25（统一模板占位符）：渲染上下文（服务面 live 取值——
            # /provider /model /agent 切换后自动生效；装配点接入请求前渲染器）
            from deeparche.product.orch.template import RenderContext
            render_ctx = RenderContext(
                session_id=lambda: self.session_id,
                work_dir=work_dir,
                provider_id=lambda: self._active_provider,
                model=lambda: self._active_model,
                agent_name=lambda: self._active_agent,
            )
            from deeparche.product.api import commands as _commands_mod
            result = assemble_session(AssemblyConfig(
                work_dir=work_dir,
                toml_config=toml_config,
                args=args,
                overrides=session_overrides,
                active_spec=spec,
                api_key=key,
                start_model=model_name,
                pricing=pricing,
                media_exts=media_exts,
                tools_cfg=tools_cfg,
                effective_policy=_startup_policy,
                # OUT-000161：额外工具源目录（装配转交热重载源工厂）
                extra_dirs=list(self._ctor.get("extra_dirs") or []),
                prompts_cfg=toml_config.get("prompts", {}),
                safety_cfg=toml_config.get("safety", {}),
                register_tools=register_tools,
                # always-on 业务命令层（与 CLI 同源）：主/子 scoped registry
                # 构建时注入（不参与 [tools.policy]）。
                always_on_commands=_commands_mod.register_commands,
                # F3（2026-10-13）：子实例产品工具面装配（None = 自定义注册器 ⇒ 走 clone）
                subagent_child_tools=subagent_child_tools,
                tool_registrars=tool_registrars,
                hooks=hooks,
                # 子代理/MCP/预设接线（0.7 补齐——与 CLI 同源；开发者模拟 s7 暴露：
                # 此前 [[mcp.servers]]/subagent 工具在服务面永不生效）
                presets=presets,
                agent_catalog=presets,
                default_preset=default_preset,
                start_preset_name=start_preset_name,
                start_preset=start_preset,
                subagent_tool_register=(
                    lambda reg, mgr: register_subagent_tool(
                        reg, mgr, providers, toml_config, cost_presets,
                        work_dir=work_dir)),
                # mcp_config 透传（2026-09-15 发行验证修复——现场冒烟暴露：
                # 与 CLI（main.py）接线漂移——[mcp] lazy_threshold 在服务面
                # 静默失效；同 0.7 "服务面永不生效" 类）
                mcp_manager_factory=lambda reg: make_mcp_manager(
                    reg, tools_cfg, work_dir,
                    mcp_config=toml_config.get("mcp") or {}),
                # Skills（默认目录发现 + 展示层技能工具注册——0.6.1）
                skill_manager=skill_manager,
                skill_tool_register=register_skill_tools,
                providers=providers,
                cost_presets=cost_presets,
                thinking_efforts=model_cfg.get(
                    "thinking_efforts", ("high", "medium", "low")),
                max_output_tokens=model_cfg.get("max_output_tokens"),
                context_window=model_cfg.get("context_window", 0),
                capabilities=model_cfg,
                sampling=model_cfg.get("sampling"),
                session_mgr=session_mgr,
                # 阶段1 动态当前会话 id（/sessions resume//new/fork 后
                # 子代理上下文跟随；替代 set_parent_session_id/rebind 补丁）
                session_id_getter=lambda: self.session_id,
                # P1 R2：子代理 live feed 注册 sink（经动态 Host 绑定转发；
                # orch 仅鸭子类型调用，不 import product）
                subagent_live_feed_sink=self._live_feed_sink,
                bind_new_session_journal=bind_new_session_journal,
                writer_owner=self._writer_owner(),
                wait_policy="detach",
                render_ctx=render_ctx,
            ))
            if self._ctor["llm"] is not None:  # 高级覆盖（测试/自定义协议）——装配后替换
                result.loop.llm = self._ctor["llm"]
                try:
                    result.components.llm = self._ctor["llm"]
                except Exception:
                    pass
            active_agent = str(
                getattr(getattr(result, "start_preset", None), "name", "") or "")
            # 子代理审批 tick 接线（与 CLI 同源——服务面此前缺失：子代理内部
            # 审批无人 resolve → 等待 600s 超时拒绝；s7 场景 E 实测暴露；
            # 运行器在装配结果字段——与 CLI banner 接线同对象）
            _runner = getattr(result, "background_runner", None)
            if _runner is not None and getattr(_runner, "tick", None) is None:
                _runner.tick = self._tick_subagent_approvals

            # 发布新装配前的最后一步（在新 master/新 components 上执行）：
            # 渠道工具投影 + 业务命令重注册——失败仍由外层事务回滚。
            rebuilt_set = {"workspace", "session", "commands", "tool_view"}
            not_rebuilt: list[dict[str, str]] = []
            if self._channel_tools:
                self._reconcile_channel_tools(
                    work_dir=work_dir,
                    registry=result.tools,
                    components=result.components,
                    assembly=result)
                rebuilt_set.add("channel_tools")
            else:
                not_rebuilt.append({
                    "item": "channel_tools",
                    "reason": "无激活渠道工具绑定（未投影）",
                })
            # 重装配后 scoped registry 已由 CapabilitySetBuilder 构建；
            # 提交前再做一次 always-on 命令同步（同一 scoped registry，
            # 幂等覆盖——保证命令层与当前消费源一致且失败可回滚）。
            _commands_mod.register_commands(result.tools)
            # 后续 /agent 切换与热重载必须继续注入同一 always-on 命令层
            # （同一 scoped registry；失败在装配事务内可见）。
            _cap_builder = getattr(
                result.components, "capability_builder", None)
            if _cap_builder is not None:
                _cap_builder.always_on_commands = (
                    _commands_mod.register_commands,)
            new_hot = getattr(result.components, "hot_reload_manager", None)
            if new_hot is not None:
                rebuilt_set.add("hot_reload")
            else:
                not_rebuilt.append({
                    "item": "hot_reload",
                    "reason": "装配未提供热重载管理器（always-on 装配异常）",
                })

            # ---- commit（此后不再执行可失败步骤）-------------------------
            # P1-2：旧 manager 只服务旧 master——提交新装配时才停止。
            _stop_hot_reload(old_components)
            # R1（2026-12-20）：工作区重载 = 会话切换——旧装配的 writer
            # journal 随旧会话收口（否则 Windows 上旧 session.db 一直被
            # 打开的 SQLite 连接占用）。只在提交点执行；失败回滚时旧
            # journal 保持原样（事务语义不变）。
            _close_writer_journal(old_components, where="工作区重载：旧会话")
            self.assembly = result
            self.components = result.components
            self.session_mgr = session_mgr
            if (_old_session_mgr is not None
                    and _old_session_mgr is not session_mgr):
                try:
                    _old_session_mgr.close()
                except BaseException:    # 切换路径不冒泡（租约释放尽力而为）
                    pass
            self._messages: list[dict] = []
            self._runtime = None
            self._session_id_override: str | None = None
            self.last_content = ""
            self._closed = False
            # 当前回合审批回调（事件签名——子代理审批 tick 复用；见下）
            self._active_decider: Callable[[Any], str] | None = None
            # R5（2026-12-09）：**会话级**审批回调（tick 的唯一真源）——
            # 回合结束 `_active_decider` 清空后，子代理待批仍须可推进
            # （旧 CLI `runner.tick` live `loop.resolve_confirm` 同语义）。
            # 由 `_make_decider` 在每次入队回合决策时写回（展示层注入）；
            # `on_approval` 构造默认参与兜底（无回合回调时的 session 级来源）。
            self._session_decider: Callable[[Any], str] | None = None
            # 子代理管理器引用（装配结果字段——tick 收集待决审批用）
            self._subagent_mgr = getattr(result, "subagent_mgr", None)
            # 产品语义恢复（2026-09-14）：开关 + 恢复计划所需引用（providers/
            # toml/cost_presets 此前未留存——restore 计划从 checkpoint 读取）
            self._providers = providers
            self._toml_config = toml_config
            self._cost_presets = cost_presets
            self._pricing_source = str(_resolved.pricing_source or "")
            # 活动供应商 id（U1 2026-09-16：经单源解析结果的 spec.id——原 pid 局部
            # 变量随内联解析一并移除）
            self._provider = spec.id
            self._model = model_name
            self._pending_restore_plan: Any = None
            #: 最近一次 **resume** 的配置恢复结果（只读投影给 harness
            #: `session.restore_info`；open/新会话保持 None = source "none"）。
            self._restore_info: dict[str, Any] | None = None
            self.hooks = hooks
            self.skill_manager = skill_manager
            self.presets = presets
            self.sandbox_mode = sandbox_mode
            self._sandbox_source = sandbox_source
            self.sandbox = sandbox
            self._tools_cfg = tools_cfg
            self._effective_policy = _startup_policy
            self._media_exts = media_exts
            self._sandbox_cfg = sandbox_cfg
            self._sandbox_failure = failure
            self._custom_register_tools = custom_register_tools
            self._register_tools = register_tools
            self._subagent_child_tools = subagent_child_tools
            self.args = args
            self._session_overrides = session_overrides
            # 展示页默认大小/缓存页数（2026-11-19）：只保存配置默认值；
            # 实际页读取由 `_display_window` / `history_page` 消费。
            self._display_page_size = session_defaults.display_event_page_size
            self._display_page_cache_pages = (
                session_defaults.display_event_page_cache_pages)
            # 命令展示可见性（产品展示投影；只影响 Snapshot/history_page 的
            # 面向用户记录，不改 EventLog/DisplayProjector/模型上下文）。
            self._command_visibility = session_defaults.command_visibility
            # 输入历史（不进入 EventLog/session/模型上下文；仅 workspace 文件）
            self._input_history = input_history
            self._active_provider = spec.id
            self._active_model = model_name
            self._active_agent = active_agent
            self._render_ctx = render_ctx
            # P1-1：reconcile/register_commands 全部成功后再发布新工作区。
            self.work_dir = work_dir

            return {
                "session_id": result.current_session_id,
                "rebuilt": [
                    name for name in _ASSEMBLY_REBUILT_ORDER
                    if name in rebuilt_set
                ],
                "not_rebuilt": not_rebuilt,
                "preserved": [{"item": "on_approval", "state": "live"}],
            }
        except BaseException:
            _discard_new_assembly(result)
            # names 只是投影缓存；registry/catalog 也要随事务回滚，否则
            # 失败装配会把 binding 指向半成品 channel registry。
            _restore_channel_state(self._channel_tools, channel_state)
            _restore_assembly_state(self, state)
            raise

    @property
    def toml_config(self) -> dict:
        """合并后的 toml 配置（只读——展示面读配置单源；S2 2026-09-26）。"""
        return dict(getattr(self, "_toml_config", None) or {})

    # ---- 渠道作用域工具（2026-11-11 OUT-000214） -----------------------
    def _sync_channel_roots_to_manager(self, *,
                                       components: Any = None) -> None:
        """把 channel root 账本镜像到 tools manager（生命周期仍归本类）。

        P2a：tools manager 只聚合 owner/scope/root 与变化检测；channel 的
        install/uninstall、独立 registry 与视图投影仍由 ProductRuntime 负责。
        `components` 显式传入用于重装配事务（新装配尚未提交到 self）。
        """
        comps = components if components is not None else self.components
        mgr = getattr(comps, "tool_source_manager", None)
        if mgr is None:
            return
        mgr.set_channel_roots({
            name: record.get("root")
            for name, record in self._channel_tools.items()
            if record.get("root")})

    def _new_channel_registry(self, master: Any) -> Any:
        """创建不进入 master 的 channel registry（共享授权/进程宿主）。"""
        from deeparche.core.tools import ToolRegistry
        reg = ToolRegistry()
        reg.grant_registry = getattr(master, "grant_registry", None)
        reg.lease_registry = getattr(master, "lease_registry", None)
        reg.process_host = getattr(master, "process_host", None)
        return reg

    def install_channel_tools(self, channel_name: str, tool_root: Any,
                              tools_config: dict | None = None) -> list[str]:
        """装载渠道工具 pack：独立 channel registry + 当前 loop 视图重建。

        - 复用 `product/tools` 的统一 pack 链（无第二 scanner/parser/plan）；
        - 渠道 ToolDef/CommandDef 只进入独立 registry，绝不写 master；
        - `ToolDef.scope = "channel:<name>"` 语义保持不变（仅作用域标记）；
        - 引用计数按 **ProductRuntime 作用域**：跨 `ChannelLauncher` 实例
          （controller/observer 各自 launcher）重复 install 也只增计数；
        - `tools_config=None` 默认使用本 runtime 已加载的根 `[tools]`
          （与产品/用户/agent pack 同一 scoped 契约，不读取第二份 TOML）；
          显式 dict（含 `{}`）完全接管，不合并根 `[tools]`；
        - 失败不上半成品：加载失败直接抛出（plan 原子回退）。
        """
        name = str(channel_name or "").strip()
        if not name:
            raise ValueError("channel_name 不能为空")
        record = self._channel_tools.get(name)
        if record is not None:
            record["refs"] += 1
            return list(record["names"])
        root = Path(tool_root)
        if not root.is_dir():
            raise ValueError(f"渠道 {name!r} tools 目录不存在: {root}")
        if tools_config is None:
            # DEC-000132/000133：渠道工具默认配置源 = 本 runtime 已加载的
            # 根 [tools] 快照；显式 dict（含 {}）完全接管、不合并。
            tools_config = dict(getattr(self, "_tools_cfg", None) or {})
        from deeparche.product.tools.namespace import PackageCatalog
        record = {
            "names": [], "root": str(root), "refs": 1,
            "config": (dict(tools_config)
                       if isinstance(tools_config, dict) else tools_config),
            # 渠道使用独立 registry + PackageCatalog；不进入全局 master。
            "catalog": PackageCatalog(),
            "registry": None,
        }
        state = _snapshot_channel_state(self._channel_tools)
        try:
            names = self._register_channel_record(name, record)
            self._channel_tools[name] = record
            self._reapply_channel_tools_view()
            self._sync_channel_roots_to_manager()
        except BaseException:
            _restore_channel_state(self._channel_tools, state)
            raise
        return list(names)

    def uninstall_channel_tools(self, channel_name: str) -> None:
        """卸载渠道工具（引用归零后清独立 registry 并从当前视图移除）。"""
        name = str(channel_name or "").strip()
        record = self._channel_tools.get(name)
        if record is None:
            return
        record["refs"] = int(record.get("refs", 1)) - 1
        if record["refs"] > 0:
            return
        del self._channel_tools[name]
        channel_reg = record.get("registry")
        getattr(self, "_retired_channel_names", set()).update(record.get("names") or ())
        if channel_reg is not None:
            getattr(self, "_retired_channel_commands", set()).update(
                channel_reg.command_names())
            # 只清 channel registry；master 从未包含 channel ToolDef。
            channel_reg.restore({"tools": {}, "commands": {}})
        record["names"] = []
        self._reapply_channel_tools_view()
        self._sync_channel_roots_to_manager()

    def _register_channel_record(self, name: str, record: dict,
                                 *, work_dir: str | None = None,
                                 registry: Any = None) -> list[str]:
        """把单个渠道 binding 的 pack root 注册到独立 channel registry。

        单源（P2-4）：install（首次装载）与 reconcile（重装配投影）共用；
        复用 `product/tools` 统一 pack 链——不新增第二 scanner/parser/plan。
        `registry` 显式传入时表示**新装配的 master**（事务 build 阶段——
        channel registry 从它继承授权/进程宿主，但绝不写入它）。
        """
        from deeparche.product.tools.namespace import PackageCatalog
        from deeparche.product.tools.policy import (
            PolicySpec,
            merge_policies,
        )
        from deeparche.product.tools.registry import register_tool_pack_root
        root = Path(record.get("root") or "")
        if not root.is_dir():
            raise ValueError(
                f"渠道 {name!r} tools 目录不存在: {root}")
        wd = work_dir if work_dir is not None else self.work_dir
        master = registry if registry is not None else self.tools
        target = self._new_channel_registry(master)
        catalog = record.get("catalog")
        if not isinstance(catalog, PackageCatalog):
            catalog = PackageCatalog()
            record["catalog"] = catalog
        # 渠道 scope 的 effective 策略 = 全局策略 + 渠道自身 [tools.policy]；
        # 不把渠道 unit 放进全局 catalog。
        # 渠道 config：默认 = 本 runtime 根 [tools] 快照（policy 与全局同源，
        # merge 幂等）；显式渠道 config 只读取其 `policy` 子表，未知渠道键
        # 交给渠道/工具 pack handler（不按 [tools] owned 顶层校验）。
        channel_cfg = record.get("config")
        if channel_cfg is not None and not isinstance(channel_cfg, dict):
            raise ValueError("渠道工具配置必须是表")
        _channel_policy = merge_policies(
            PolicySpec.from_tools_config(getattr(self, "_tools_cfg", None)),
            PolicySpec.from_policy_table(
                (channel_cfg or {}).get("policy")),
            agent_source=f"渠道 {name!r}")
        names = register_tool_pack_root(
            target, root,
            source_prefix=f"channel:{name}",
            work_dir=wd,
            tools_config=channel_cfg,
            origin="declared",
            policy=_channel_policy,
            catalog=catalog)
        other_tools: set[str] = set()
        other_cmds: set[str] = set()
        for other_name, other in self._channel_tools.items():
            if other is record:
                continue
            other_tools.update(other.get("names") or ())
            other_reg = other.get("registry")
            if other_reg is not None:
                other_cmds.update(other_reg.command_names())
        master_names = set(master.names)
        conflicts = set(names) & (master_names | other_tools)
        conflict_cmds = (set(target.command_names())
                         & (set(master.command_names()) | other_cmds))
        if conflicts or conflict_cmds:
            target.restore({"tools": {}, "commands": {}})
            raise ValueError(
                f"渠道 {name!r} 与全局/其他渠道冲突: "
                f"tools={sorted(conflicts)} commands={sorted(conflict_cmds)}")
        record["registry"] = target
        for tool_name in names:
            tool = target.get(tool_name)
            if tool is not None:
                tool.scope = f"channel:{name}"
        getattr(self, "_retired_channel_names", set()).difference_update(names)
        getattr(self, "_retired_channel_commands", set()).difference_update(
            target.command_names())
        record["names"] = list(names)
        return list(names)

    def _preflight_channel_tools(self) -> None:
        """重装配前可预检（P1-1）：所有激活渠道 binding 的 root 必须存在。

        只读——不改 work_dir/attachment/generation/master；失败直接抛错，
        由调用方在任何状态变更之前中止。
        """
        for name, record in self._channel_tools.items():
            root = Path(record.get("root") or "")
            if not root.is_dir():
                raise ValueError(
                    f"渠道 {name!r} tools 目录不存在: {root}")

    def _reconcile_channel_tools(self, *, work_dir: str | None = None,
                                 registry: Any = None,
                                 components: Any = None,
                                 assembly: Any = None) -> None:
        """`/cd` 重装配后：按仍激活绑定重投影渠道工具（单一装配后投影点）。

        `_channel_tools` 的 root/config 是生命周期真源；names 只是投影缓存。
        这里复用 product/tools 的统一 pack 链为每个 binding 重建独立
        channel registry，整体替换 names，再重建当前视图；不新增第二
        scanner/parser/plan。`registry/components/assembly` = 事务 build
        阶段的新装配目标（channel registry 从新 master 继承授权/进程宿主）。
        """
        if not self._channel_tools:
            return
        wd = work_dir if work_dir is not None else self.work_dir
        state = _snapshot_channel_state(self._channel_tools)
        try:
            for name, record in list(self._channel_tools.items()):
                self._register_channel_record(
                    name, record, work_dir=wd, registry=registry)
            self._reapply_channel_tools_view(
                registry=registry, components=components, assembly=assembly)
            # 新装配尚未提交：必须显式指向本次 build 的 components。
            self._sync_channel_roots_to_manager(components=components)
        except BaseException:
            _restore_channel_state(self._channel_tools, state)
            raise

    def _rebuild_tool_view_from_master(self, *, registry: Any = None,
                                       components: Any = None,
                                       assembly: Any = None) -> Any:
        """从 master + 独立 channel registries 重建当前视图（唯一重建点）。

        - master 提供全局工具/命令；channel registry 只贡献激活渠道条目；
        - 保留当前视图 allow 集，但先移除所有 channel 名称，避免残留；
        - 同步 `components.tools` / `loop.tools` / `assembly.tools`；
        - master 永不写入 channel ToolDef/CommandDef。
        """
        from deeparche.core.tools import ToolRegistry
        master = (registry if registry is not None
                  else (getattr(self, "tools", None) or self.master_tools))
        comps = components if components is not None else self.components
        asm = assembly if assembly is not None else self.assembly
        current = comps.tools
        active_names: set[str] = set()
        all_channel_names: set[str] = set()
        all_channel_cmds: set[str] = set()
        for record in self._channel_tools.values():
            names = set(record.get("names") or ())
            all_channel_names.update(names)
            active_names.update(names)
            channel_reg = record.get("registry")
            if channel_reg is not None:
                all_channel_cmds.update(channel_reg.command_names())
        allow = (set(current.names) - all_channel_names
                 - getattr(self, "_retired_channel_names", set())) | active_names
        snap = master.snapshot()
        base_has_channels = any(
            str(getattr(tool, "scope", "")).startswith("channel:")
            for tool in snap["tools"].values())
        excluded_names = all_channel_names | getattr(
            self, "_retired_channel_names", set())
        excluded_cmds = set(getattr(self, "_retired_channel_commands", set()))
        if base_has_channels:
            excluded_cmds |= all_channel_cmds
        tools = {name: tool for name, tool in snap["tools"].items()
                 if name in allow and name not in excluded_names}
        commands = {name: cmd for name, cmd in snap["commands"].items()
                    if name not in excluded_cmds}
        for channel_name, record in self._channel_tools.items():
            channel_reg = record.get("registry")
            if channel_reg is None:
                continue
            ch = channel_reg.snapshot()
            for name, tool in ch["tools"].items():
                if name in tools:
                    raise ValueError(
                        f"渠道 {channel_name!r} 工具 {name!r} 与视图冲突")
                tools[name] = tool
            for name, command in ch["commands"].items():
                # 同名（含 alias）一律 fail-visible；不得让渠道覆盖全局命令。
                if name in commands:
                    raise ValueError(
                        f"渠道 {channel_name!r} 命令 {name!r} 与视图冲突")
                commands[name] = command
        view = ToolRegistry()
        if hasattr(master, "grant_registry"):
            view.grant_registry = master.grant_registry
        if hasattr(master, "lease_registry"):
            view.lease_registry = master.lease_registry
        if hasattr(master, "process_host"):
            view.process_host = master.process_host
        view.restore({"tools": tools, "commands": commands})
        comps.tools = view
        loop = getattr(comps, "loop", None)
        if loop is not None:
            loop.tools = view
        if hasattr(asm, "tools"):
            asm.tools = view
        # 当前 scoped 能力集跟随渠道投影（hot reload/rebuild 的基线）。
        cap = getattr(comps, "capability_set", None)
        if cap is not None and hasattr(cap, "registry"):
            try:
                cap.registry = view
            except Exception:                            # noqa: BLE001
                pass
        return view

    def _reapply_channel_tools_view(self, *, registry: Any = None,
                                    components: Any = None,
                                    assembly: Any = None) -> None:
        """把激活渠道工具并入当前视图（/agent、/sessions resume、uninstall 后重投影）。"""
        # 即使最后一个 channel 已卸载也要重建，否则旧视图会残留 channel 名。
        self._rebuild_tool_view_from_master(
            registry=registry, components=components, assembly=assembly)

    # ---------------------------------------------------------- 输入历史（API）
    def input_history(self, *, limit: int | None = None) -> list[str]:
        """读取当前工作区输入历史（最近 `limit` 条；不进入模型上下文）。

        已有硬上限：[display].input_history_max（默认 200 条）与
        `input_history_max_bytes`（默认 1MB）；非无界集合，不做 cursor 分页。
        """
        return self._input_history.input_history(limit=limit)

    @property
    def input_history_bound(self) -> int:
        """输入历史硬上限（条数；`BoundedView.bound` 的单源）。"""
        return self._input_history.max_entries

    def record_input_history(self, text: str) -> None:
        """记录一条输入历史（空输入忽略；不写 EventLog/session）。"""
        self._input_history.record_input_history(text)

    def clear_input_history(self) -> None:
        """清空当前工作区输入历史。"""
        self._input_history.clear_input_history()

    def config_source(self) -> dict[str, str | None]:
        """当前配置来源（只读；返回渠道安全的结构化 DTO）。

        - 不返回 `ConfigSource` orch 对象；
        - 不返回任何 secret；
        - 不写盘、不缓存、不改变来源优先级。
        """
        from deeparche.product.orch.config import resolve_config_source

        src = resolve_config_source(self.work_dir)
        return {
            "layer": src.layer,
            "directory": str(src.dir) if src.dir is not None else None,
            "label": src.label,
        }

    def package_catalog(self) -> list[dict]:
        """当前 target registry 的只读包目录（package_ref/source/status/tools）。

        从统一 admission 的 PackageCatalog 派生；不是第二份工具名表。
        """
        from deeparche.product.tools.namespace import (
            package_catalog_snapshot,
            record_runtime_package_catalog,
        )
        # 运行期回调包（subagent/skills/mcp/model_info）随 scoped registry
        # 物化；查询时按当前消费面刷新 status，不伪造注册。
        record_runtime_package_catalog(
            self.tools, getattr(self, "_tools_cfg", None),
            policy=getattr(self, "_effective_policy", None))
        return package_catalog_snapshot(self.tools)

    # ------------------------------------------------------------ 配置读写
    def config_get(self, key: str, *, target: str = "deeparche") -> dict:
        """读取配置键（默认返回原始值；不做隐含遮蔽）。"""
        mgr = _config_manager(self.work_dir, target)
        return {"target": target, "key": key, "value": mgr.get(key)}

    def config_list(self, section: str = "", *,
                    target: str = "deeparche") -> dict:
        """列出节内键（只返回 keys，不返回值）。"""
        mgr = _config_manager(self.work_dir, target)
        return {"target": target, "section": section,
                "keys": mgr.keys(section)}

    def config_sections(self, *, target: str = "deeparche") -> list[str]:
        """顶层节名（`/config list` 候选；只读投影）。"""
        mgr = _config_manager(self.work_dir, target)
        return [str(k) for k in mgr.keys("")]

    def config_keys(self, *, target: str = "deeparche") -> list[str]:
        """递归键路径（`/config show|set|unset` 候选；只读投影）。"""
        mgr = _config_manager(self.work_dir, target)
        out: list[str] = []

        def walk(value: Any, prefix: str) -> None:
            if not isinstance(value, dict):
                return
            for key, child in value.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                if isinstance(child, dict):
                    out.append(path)
                    walk(child, path)
                else:
                    out.append(path)

        walk(mgr.load(), "")
        return sorted(set(out))

    def config_set(self, key: str, value: Any, *,
                   target: str = "deeparche") -> dict:
        """写入配置键（委托 ConfigManager；返回原始输入值）。"""
        mgr = _config_manager(self.work_dir, target)
        res = mgr.set(key, value)
        return {
            "target": target,
            "key": key,
            "verified": bool(res.get("verified")),
            "backup": res.get("backup"),
            "value": value,
        }

    def config_unset(self, key: str, *, target: str = "deeparche") -> dict:
        """删除配置键（委托 ConfigManager；保留备份）。"""
        mgr = _config_manager(self.work_dir, target)
        res = mgr.unset(key)
        return {"target": target, "key": key,
                "removed": bool(res.get("removed")),
                "backup": res.get("backup")}

    def config_backups(self, *, target: str = "deeparche",
                       limit: int = CONFIG_BACKUPS_DEFAULT_LIMIT,
                       cursor: str | None = None) -> dict:
        """分页列出备份页（items/next_cursor/has_more；不含绝对路径）。

        稳定 keyset=(mtime, name) 倒序；limit 默认 50、上限 500，
        limit<=0/非法 cursor fail-visible；备份目录/格式/保留策略不变。
        """
        mgr = _config_manager(self.work_dir, target)
        return mgr.backups(limit=limit, cursor=cursor)

    def config_restore(self, name: str, *,
                       target: str = "deeparche") -> dict:
        """从备份文件名恢复（name-only；不返回备份内容/readback/redacted）。"""
        if (not isinstance(name, str) or not name or name in (".", "..")
                or "/" in name or "\\" in name
                or Path(name).name != name
                or Path(name).is_absolute()
                or Path(name).drive):
            raise ValueError(f"备份名必须是直接文件名: {name!r}")
        from deeparche.product.orch.config_manager import backup_path
        mgr = _config_manager(self.work_dir, target)
        src = backup_path(mgr.path, kind=target).parent / name
        res = mgr.restore(src)
        return {
            "target": target,
            "name": name,
            "verified": bool(res.get("verified")),
            "pre_backup": res.get("pre_backup"),
        }

    # ------------------------------------------------------ approval transport
    def _approval_pending_internal(self,
                                   session_id: str | None = None) -> list[dict]:
        """待批审批 DTO（FileApprovalBus transport 的结构化投影）。"""
        from deeparche.product.orch.approval_api import FileApprovalBus
        bus = FileApprovalBus(self.work_dir)
        reqs = bus.list_pending(session_id=session_id)
        return [{
            "request_id": r.request_id,
            "kind": r.kind,
            "tool_name": r.tool_name,
            "args_display": r.args_display,
            "args_raw": r.args_raw,
            "args_hash": r.args_hash,
            "risk": r.risk,
            "system_reason": r.system_reason,
            "model_reason": r.model_reason,
            "requester": r.requester,
            "session_id": r.session_id,
            "call_id": r.call_id,
            "created_at": r.created_at,
            "timeout_s": r.timeout_s,
            "default_on_timeout": r.default_on_timeout,
        } for r in reqs]

    def _approval_decide_internal(self, request_id: str, word: str, *,
                                  agent_id: str = "") -> dict:
        """作答待批（复用 answer_word/FileApprovalBus/decide_as_agent）。"""
        from deeparche.product.orch.approval_api import (
            FileApprovalBus, allows_remember,
        )
        from deeparche.product.orch.approval_relay import (
            agent_decider, answer_word, decide_as_agent,
        )

        decision = answer_word(word)
        if decision is None:
            return {"request_id": request_id, "accepted": False,
                    "decision": "", "reason": "未知作答", "decider": ""}
        bus = FileApprovalBus(self.work_dir)
        req = bus.get(request_id)
        if req is None:
            return {"request_id": request_id, "accepted": False,
                    "decision": "", "reason": "未找到待批",
                    "decider": ""}
        if decision == "remember" and not allows_remember(req):
            return {"request_id": request_id, "accepted": False,
                    "decision": decision,
                    "reason": "命令确认不支持 remember", "decider": ""}
        if agent_id:
            who = agent_decider(agent_id)
            ok, reason = decide_as_agent(
                self.work_dir, request_id, word, agent_id=agent_id,
                note="via approval API")
            return {"request_id": request_id, "accepted": bool(ok),
                    "decision": decision if ok else "",
                    "reason": reason, "decider": who}
        ok = bus.decide(request_id, decision, decider="api",
                        note="via approval API")
        return {"request_id": request_id, "accepted": bool(ok),
                "decision": decision if ok else "",
                "reason": "已受理" if ok else "已被更早的作答决定",
                "decider": "api"}

    # ------------------------------------------------------ approval display
    def _local_approval_service(self) -> Any:
        """当前 runtime 的 scope-owned local approval service（无则 None）。"""
        try:
            service = getattr(self, "_approval_service", None)
            if service is not None:
                return service
            service = getattr(self.loop, "approval", None)
            if service is None:
                service = getattr(self.context, "approval_port", None)
            return service
        except Exception:  # noqa: BLE001
            return None

    def _approval_dto(self, req: Any, *, presenter: str,
                      effective_presenter: str,
                      approval_source: str, can_decide: bool) -> dict:
        from deeparche.product.orch.approval_api import ApprovalView
        return ApprovalView(
            request_id=req.request_id,
            kind=req.kind,
            tool_name=req.tool_name,
            args_display=req.args_display,
            args_raw=req.args_raw,
            args_hash=req.args_hash,
            risk=req.risk,
            system_reason=req.system_reason,
            model_reason=req.model_reason,
            requester=req.requester,
            session_id=req.session_id,
            call_id=req.call_id,
            created_at=req.created_at,
            timeout_s=req.timeout_s,
            default_on_timeout=req.default_on_timeout,
            presenter=presenter,
            effective_presenter=effective_presenter,
            approval_source=approval_source,
            can_decide=bool(can_decide),
        ).to_dict()

    # ------------------------------------------------------ display surface
    @property
    def generation(self) -> int:
        return self._generation

    @property
    def session_ref(self) -> SessionRef:
        return SessionRef(self.work_dir, self.session_id,
                          getattr(self, "_generation", 1))

    def _attachment_guard(self) -> threading.RLock:
        """attachment registry 锁（兼容 __new__ 轻量测试实例的惰性初始化）。"""
        try:
            lock = object.__getattribute__(self, "_attachment_lock")
        except AttributeError:
            lock = threading.RLock()
            object.__setattr__(self, "_attachment_lock", lock)
        return lock

    def get_attachment(self, attachment_id: str) -> Attachment | None:
        with self._attachment_guard():
            return self._attachments.get(attachment_id)

    def attach(self, role: str = "controller", after_seq: int = 0) -> Attachment:
        """为当前 session 创建展示 attachment；单 controller / 多 observer。"""
        if role not in ("controller", "observer"):
            raise ValueError(f"未知 attachment role: {role!r}")
        with self._attachment_guard():
            if role == "controller" and self._controller_attachment_id is not None:
                raise AttachConflict(
                    f"session {self.session_id!r} 已有 controller: "
                    f"{self._controller_attachment_id!r}")
            attachment_id = f"att-{uuid.uuid4().hex}"
            lease_id = (f"lease-{uuid.uuid4().hex}"
                        if role == "controller" else None)
            attachment = Attachment(
                attachment_id=attachment_id,
                session_ref=self.session_ref,
                role=role,
                lease_id=lease_id,
                cursor=max(0, int(after_seq)),
            )
            self._attachments[attachment_id] = attachment
            if role == "controller":
                self._controller_attachment_id = attachment_id
            return attachment

    def detach(self, attachment_id: str) -> None:
        with self._attachment_guard():
            attachment = self._attachments.pop(attachment_id, None)
            if attachment is None:
                raise AttachmentError(f"attachment 不存在: {attachment_id!r}")
            if self._controller_attachment_id == attachment_id:
                self._controller_attachment_id = None

    def detach_all(self) -> None:
        with self._attachment_guard():
            for attachment_id, attachment in self._attachments.items():
                self._stale_attachments[attachment_id] = attachment.session_ref
            self._attachments.clear()
            self._controller_attachment_id = None

    def transfer_controller(self, from_attachment_id: str,
                            to_attachment_id: str, *,
                            keep_as_observer: bool = False) -> Attachment:
        with self._attachment_guard():
            source = self._attachments.get(from_attachment_id)
            target = self._attachments.get(to_attachment_id)
            if source is None or target is None:
                raise AttachmentError("controller 转移的 attachment 不存在")
            if self._controller_attachment_id != from_attachment_id:
                raise PermissionDenied("源 attachment 不是 controller")
            if target.role == "controller":
                raise AttachConflict("目标 attachment 已是 controller")
            updated = replace(target, role="controller",
                              lease_id=f"lease-{uuid.uuid4().hex}")
            self._attachments[to_attachment_id] = updated
            self._controller_attachment_id = to_attachment_id
            if keep_as_observer:
                self._attachments[from_attachment_id] = replace(
                    source, role="observer", lease_id=None)
            else:
                self._attachments.pop(from_attachment_id, None)
            return updated

    def _require_attachment(self, attachment_id: str,
                            *, write: bool = False) -> Attachment:
        with self._attachment_guard():
            attachment = self._attachments.get(attachment_id)
            if attachment is None:
                if attachment_id in getattr(self, "_stale_attachments", {}):
                    raise StaleGeneration(
                        f"attachment 已因 generation 切换失效: {attachment_id!r}")
                raise AttachmentError(f"attachment 不存在: {attachment_id!r}")
            if attachment.session_ref != self.session_ref:
                raise StaleGeneration(
                    f"attachment 已过期: {attachment.session_ref} != "
                    f"{self.session_ref}")
            if write and attachment.role != "controller":
                raise PermissionDenied("observer attachment 只读")
            return attachment

    def events_since(self, attachment_id: str, after_seq: int,
                     limit: int = EVENTS_SINCE_DEFAULT_LIMIT,
                     ) -> PageResult[EventEnvelope, EventPageMeta]:
        """从 EventLog 派生事件页 `PageResult[EventEnvelope, EventPageMeta]`。

        必须携带有效 attachment；只读取 `(after_seq, after_seq+limit]`
        （`EventJournal.page_after`），不加载全量事件；`page.truncated` 是
        **游标越界信号**（旧游标早于日志最早 seq），与展示字段裁切无关。
        `limit` 是原始事件数（默认/上限见模块常量），**不读取** `[display]`；
        `page.next_cursor` 只在 `has_more=True` 时给出最后一条事件 seq。
        """
        attachment = self._require_attachment(attachment_id)
        return events_since_from_journal(
            self._display_journal(), attachment.session_ref,
            after_seq, limit)

    def event_detail(self, attachment_id: str, event_id: str) -> EventEnvelope:
        """按 event_id 读取单个完整原始事件（EventEnvelope；不裁剪）。

        - 只经只读事件端口 `journal.get_event(event_id)` 单源取事件
          （SQLite 走 event_id UNIQUE 索引；不重放/project 全历史）；
        - payload 保持原始完整内容（不经过展示投影）；
        - 只读：不写盘、不改 attachment/runtime 状态；
        - 不存在/非法 event_id（空/空白/非字符串）⇒ `EventNotFoundError`
          （Harness 映射为 `event_not_found` fail-visible）。
        """
        attachment = self._require_attachment(attachment_id)
        return event_detail_from_journal(
            self._display_journal(), attachment.session_ref, event_id)

    def session_snapshot(self, attachment_id: str) -> Snapshot:
        """当前展示快照：state.transcript 为**尾页**交互页。

        由 `TranscriptWindow.tail()` 派生（`[display].event_page_size` 只是
        内部事件扫描页大小；尾页最多 20 个完整 unit，单 unit 无论多大都
        完整返回；没有 max_bytes/8 MiB 页预算）；页基线只按索引控制事件+
        目标 seq 构建；不加载全量事件、不调用 load_events；旧页经
        `history_page(cursor=before_cursor)` 读取。
        `cursor` 是尾页最新选中完整 unit 的 end_seq；`before_cursor` 是
        当前页最旧选中完整 unit 的 start_seq（仍有更旧 unit 时；否则
        None）；下一次 `before(before_cursor)` 会进入候选 unit（候选更旧）；
        `has_more` 表示仍有更旧完整 unit；`view_epoch` 与交互页同源。
        `latest_seq` 是当前日志最新 seq（`event.since` 坐标），可与 `cursor`
        不同，二者不得互相替代。只有一个当前契约；不提供全量 transcript
        兼容层。记录经完整展示投影：正常语义字段不裁切；大 `media_base64`
        以 `media_ref`（`retrieval="event.detail"`）表示；原始事件不变，
        完整内容用 `event_detail`。
        """
        attachment = self._require_attachment(attachment_id)
        return snapshot_from_window(
            self._display_window(), attachment.session_ref,
            getattr(self, "_command_visibility", None))

    def _display_journal(self) -> Any:
        """当前 session 的分页 journal（按 session/work_dir 缓存；只读派生）。"""
        sessions_dir = str(self.session_mgr.sessions_dir)
        sid = str(self.session_id)
        journal = getattr(self, "_display_journal_obj", None)
        if (journal is None
                or getattr(self, "_display_journal_session", None) != sid
                or getattr(self, "_display_journal_dir", None) != sessions_dir):
            # 展示读路径只读：index 由 session open/recover 显式维护；
            # 缺失/损坏由 page 读取 fail-visible，不能在这里 rebuild/写盘。
            open_journal = getattr(self.session_mgr, "open_journal", None)
            if not callable(open_journal):
                raise RuntimeError(
                    "会话存储缺少 open_journal（SessionStore 契约）——"
                    "展示读路径无法打开事件日志")
            old_journal = getattr(self, "_display_journal_obj", None)
            journal = open_journal(sid, read_only=True)
            if old_journal is not None and old_journal is not journal:
                # 会话/工作区切换：旧只读 journal（SQLite 连接）显式关闭。
                try:
                    old_journal.close()
                except Exception:       # noqa: BLE001 —— 展示切换不冒泡
                    pass
            self._display_journal_obj = journal
            self._display_journal_session = sid
            self._display_journal_dir = sessions_dir
        return journal

    def _display_window(self) -> Any:
        """当前 session 的展示页读取器（按 session/work_dir 缓存；派生视图）。

        `[display].event_page_size` / `event_page_cache_pages` 只控制内部
        事件扫描页大小/缓存页数（`_assemble_workspace` 保存）；交互页预算
        是 InteractionUnit 数（默认 20，最大 100），没有字节页预算。
        装配前/裸测试宿主按契约默认值回落（100/3）。
        """
        from deeparche.product.orch.transcript_view import (
            DEFAULT_EVENT_PAGE_CACHE_PAGES, TranscriptWindow)
        journal = self._display_journal()
        page_size = int(getattr(self, "_display_page_size",
                                DEFAULT_PAGE_LIMIT))
        cache_pages = int(getattr(self, "_display_page_cache_pages",
                                  DEFAULT_EVENT_PAGE_CACHE_PAGES))
        window = getattr(self, "_transcript_window", None)
        if (window is None
                or getattr(self, "_transcript_window_journal", None)
                is not journal
                or getattr(self, "_transcript_window_page_size", None)
                != page_size
                or getattr(self, "_transcript_window_cache_pages", None)
                != cache_pages):
            window = TranscriptWindow(
                journal,
                page_events=page_size,
                max_cached_pages=cache_pages)
            self._transcript_window = window
            self._transcript_window_journal = journal
            self._transcript_window_page_size = page_size
            self._transcript_window_cache_pages = cache_pages
        return window

    def history_page(self, attachment_id: str, *,
                     cursor: int | None = None,
                     direction: str = "backward",
                     limit: int | None = None) -> InteractionWindowPage:
        """读取一页交互展示结果（EventLog 派生；不加载全量事件）。

        - `cursor=None` ⇒ 初始尾页（仅 backward）；
        - `cursor=<seq>` + `direction="backward"|"forward"` ⇒ 相邻页；
        - `limit` 是 InteractionUnit 数（默认 20，范围 1..100），不是事件
          扫描页；响应没有 max_bytes/8 MiB 页预算；
        - backward 页：`before_cursor` 是本页最旧选中完整 unit 的
          start_seq，下一次 `before(before_cursor)` 会进入候选 unit
          （候选更旧）；`has_more` 表示仍有更旧完整 unit；
        - forward 页：`after_cursor` 是本页最新选中完整 unit 的 end_seq，
          下一次 `after(after_cursor)` 会进入候选 unit（候选更新）；
          `has_more` 按 forward 方向表示仍有更新 unit；
        - 页缓存有界；旧页失败不影响当前尾页（调用方保留自己的尾页）。
        """
        self._require_attachment(attachment_id)
        return interaction_window_page_from_window(
            self._display_window(), cursor=cursor, direction=direction,
            unit_limit=limit,
            command_visibility=getattr(self, "_command_visibility", None))

    def _page_cursor_scope(self) -> str:
        from deeparche.product.orch.session_service import cursor_scope
        return f"{cursor_scope(self.work_dir)}|{self.session_id}"

    def _decode_queue_cursor(
            self, cursor: Any, *, scope: str,
            queue_id: str) -> tuple[int, str] | None:
        if cursor is None:
            return None
        if queue_id == "":
            raise ValueError("非法 cursor")
        from deeparche.product.orch.session_service import (
            decode_page_cursor,
        )
        data = decode_page_cursor(cursor, kind="queue_list", scope=scope)
        if str(data.get("q") or "") != queue_id:
            raise ValueError("cursor 不属于当前队列")
        key = data.get("k")
        if not isinstance(key, list) or len(key) != 2:
            raise ValueError("非法 cursor")
        seq, item_id = key
        if (isinstance(seq, bool) or not isinstance(seq, int) or seq < 0
                or not isinstance(item_id, str) or not item_id):
            raise ValueError("非法 cursor")
        return (int(seq), item_id)

    @staticmethod
    def _encode_queue_cursor(
            key: tuple[int, str], *, scope: str, queue_id: str) -> str:
        from deeparche.product.orch.session_service import (
            encode_page_cursor,
        )
        return encode_page_cursor({
            "v": 1, "kind": "queue_list", "scope": scope,
            "q": queue_id, "k": [int(key[0]), str(key[1])],
        })

    def queue_page(self, attachment_id: str, *,
                   limit: int = QUEUE_LIST_DEFAULT_LIMIT,
                   cursor: str | None = None) -> dict:
        """有界 pending 队列页（O(limit) 投影；稳定 keyset：(seq, item_id)）。"""
        self._require_attachment(attachment_id)
        size = validate_queue_list_limit(limit)
        queue_obj = getattr(self, "input_queue", None)
        if queue_obj is None:
            if cursor is not None:
                raise ValueError("非法 cursor")
            return {"items": [], "next_cursor": None,
                    "has_more": False, "depth": 0}
        queue_id = str(getattr(queue_obj, "instance_id", "") or "")
        scope = self._page_cursor_scope()
        after = self._decode_queue_cursor(
            cursor, scope=scope, queue_id=queue_id)
        rows, has_more, depth = queue_obj.pending_page(
            limit=size, after_key=after)
        next_cursor = None
        if has_more and rows:
            next_cursor = self._encode_queue_cursor(
                rows[-1][0], scope=scope, queue_id=queue_id)
        return {
            "items": [row for _key, row in rows],
            "next_cursor": next_cursor,
            "has_more": bool(has_more),
            "depth": int(depth),
        }

    def queue_update(self, attachment_id: str, item_id: str, text: str) -> bool:
        self._require_attachment(attachment_id, write=True)
        return self.input_queue.update_text(item_id, text)

    def queue_remove(self, attachment_id: str, item_id: str) -> bool:
        self._require_attachment(attachment_id, write=True)
        return self.input_queue.remove(item_id)

    def queue_clear(self, attachment_id: str) -> int:
        """清空 pending 业务输入（保留 in_flight；返回移除数）。"""
        self._require_attachment(attachment_id, write=True)
        return self.input_queue.clear_pending()

    @staticmethod
    def _approval_sort_key(req: Any) -> tuple[float, str]:
        try:
            created = float(getattr(req, "created_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            created = 0.0
        if not math.isfinite(created):
            created = 0.0
        return (created, str(getattr(req, "request_id", "") or ""))

    def _decode_approval_cursor(
            self, cursor: Any, *, scope: str) -> tuple[float, str] | None:
        if cursor is None:
            return None
        from deeparche.product.orch.session_service import (
            decode_page_cursor,
        )
        data = decode_page_cursor(cursor, kind="approval_list", scope=scope)
        key = data.get("k")
        if not isinstance(key, list) or len(key) != 2:
            raise ValueError("非法 cursor")
        created, request_id = key
        if (isinstance(created, bool) or not isinstance(created, (int, float))
                or not math.isfinite(float(created))
                or not isinstance(request_id, str) or not request_id):
            raise ValueError("非法 cursor")
        return (float(created), request_id)

    @staticmethod
    def _encode_approval_cursor(
            key: tuple[float, str], *, scope: str) -> str:
        from deeparche.product.orch.session_service import (
            encode_page_cursor,
        )
        return encode_page_cursor({
            "v": 1, "kind": "approval_list", "scope": scope,
            "k": [float(key[0]), str(key[1])],
        })

    def _merged_approval_entries(self) -> list[tuple[Any, bool]]:
        """local+bus 合并去重（同一 request_id 保留 local 对象，presenter 取事实）。"""
        from deeparche.product.orch.approval_api import FileApprovalBus
        bus_reqs = {
            r.request_id: r
            for r in FileApprovalBus(self.work_dir).list_pending(
                session_id=self.session_id)
        }
        merged: dict[str, tuple[Any, bool]] = {}
        service = self._local_approval_service()
        if service is not None:
            for req in service.list_pending():
                if (req.session_id
                        and req.session_id != self.session_id):
                    continue
                merged[req.request_id] = (
                    req, req.request_id in bus_reqs)
        for rid, req in bus_reqs.items():
            if rid in merged:
                continue
            merged[rid] = (req, True)
        entries = list(merged.values())
        entries.sort(key=lambda pair: self._approval_sort_key(pair[0]))
        return entries

    def approvals(self, attachment_id: str, *,
                  limit: int = APPROVAL_LIST_DEFAULT_LIMIT,
                  cursor: str | None = None) -> dict:
        """合并 local pending 与 bus transport pending 的有界游标页。

        deferred request 仍由 ScopedApprovalPending 创建；同一 request_id 已发布到
        bus 时，展示 presenter 以 transport 事实为准（bus），不是 local。
        稳定 keyset：`(created_at, request_id)` 升序。
        """
        attachment = self._require_attachment(attachment_id)
        size = validate_approval_list_limit(limit)
        scope = self._page_cursor_scope()
        after = self._decode_approval_cursor(cursor, scope=scope)
        entries = self._merged_approval_entries()
        if after is not None:
            entries = [pair for pair in entries
                       if self._approval_sort_key(pair[0]) > after]
        has_more = len(entries) > size
        page_entries = entries[:size]
        can_decide = attachment.role == "controller"
        items = []
        for req, via_bus in page_entries:
            items.append(self._approval_dto(
                req,
                presenter="bus" if via_bus else "local",
                effective_presenter="bus" if via_bus else "local",
                approval_source="bus" if via_bus else "local",
                can_decide=can_decide))
        next_cursor = None
        if has_more and page_entries:
            next_cursor = self._encode_approval_cursor(
                self._approval_sort_key(page_entries[-1][0]), scope=scope)
        return {"items": items, "next_cursor": next_cursor,
                "has_more": bool(has_more)}

    def approval_get(self, attachment_id: str,
                     request_id: str) -> dict | None:
        """按 request_id 直接查 local/bus（不扫描全部待决列表）。"""
        attachment = self._require_attachment(attachment_id)
        rid = str(request_id or "").strip()
        if not rid:
            return None
        service = self._local_approval_service()
        local = service.get_pending(rid) if service is not None else None
        if local is not None and (local.session_id
                                  and local.session_id != self.session_id):
            local = None
        from deeparche.product.orch.approval_api import FileApprovalBus
        bus = FileApprovalBus(self.work_dir)
        candidate = bus.get(rid)
        bus_req = None
        if (candidate is not None and not bus.is_settled(rid)
                and candidate.session_id == self.session_id):
            bus_req = candidate
        if local is None and bus_req is None:
            return None
        req = local if local is not None else bus_req
        via_bus = bus_req is not None
        return self._approval_dto(
            req,
            presenter="bus" if via_bus else "local",
            effective_presenter="bus" if via_bus else "local",
            approval_source="bus" if via_bus else "local",
            can_decide=attachment.role == "controller")

    def _pending_approval_count(self) -> int:
        return len(self._merged_approval_entries())

    def decide_approval(self, attachment_id: str, request_id: str, word: str,
                        *, agent_id: str = "") -> dict:
        """统一作答：local pending → ScopedApprovalPending.resolve；bus → bus.decide。"""
        attachment = self._require_attachment(attachment_id, write=True)
        if attachment.role != "controller":
            raise PermissionDenied("observer attachment 只读")
        from deeparche.product.orch.approval_api import (
            REMEMBER, allows_remember, same_source_forbidden,
        )
        from deeparche.product.orch.approval_relay import (
            agent_decider, answer_word,
        )

        decision = answer_word(word)
        if decision is None:
            return {"request_id": request_id, "accepted": False,
                    "decision": "", "reason": "未知作答", "decider": "",
                    "presenter": "", "effective_presenter": ""}
        who = agent_decider(agent_id) if agent_id else "api"
        service = self._local_approval_service()
        local = service.get_pending(request_id) if service is not None else None
        from deeparche.product.orch.approval_api import FileApprovalBus
        bus = FileApprovalBus(self.work_dir)
        bus_req = bus.get(request_id)
        if bus_req is not None or local is not None:
            if local is None:
                # deferred 只能由 ScopedApprovalPending 创建；没有 canonical
                # service 就拒绝，禁止 API 直接对 bus 写第二套终态。
                return {"request_id": request_id, "accepted": False,
                        "decision": "", "reason": "未找到审批 owner（无 local pending）",
                        "decider": who, "presenter": "bus",
                        "effective_presenter": "bus"}
            if decision == REMEMBER and not allows_remember(local):
                return {"request_id": request_id, "accepted": False,
                        "decision": decision,
                        "reason": "命令确认不支持 remember",
                        "decider": "", "presenter": "bus" if bus_req else "local",
                        "effective_presenter": "bus" if bus_req else "local"}
            if same_source_forbidden(local.requester, who):
                return {"request_id": request_id, "accepted": False,
                        "decision": "", "reason": "同源禁止",
                        "decider": who, "presenter": "bus" if bus_req else "local",
                        "effective_presenter": "bus" if bus_req else "local"}
            if bus_req is not None:
                # transport 先落首答（bus 只做 transport）；然后 canonical
                # service._terminal 写 EventLog/audit/outbox。
                existing = bus.get_decision(request_id)
                if existing is None:
                    bus.decide(request_id, decision, decider=who,
                               note="via approval API")
                    existing = bus.get_decision(request_id)
                if existing is None:
                    return {"request_id": request_id, "accepted": False,
                            "decision": "", "reason": "总线作答未落盘",
                            "decider": who, "presenter": "bus",
                            "effective_presenter": "bus"}
                outcome = service.resolve_request(
                    request_id, existing.decision,
                    decider=existing.decider or who)
                return {"request_id": request_id, "accepted": True,
                        "decision": existing.decision, "reason": "已受理",
                        "decider": existing.decider or who,
                        "presenter": "bus", "effective_presenter": "bus",
                        "outcome_status": getattr(outcome, "status", "")}
            ticket = getattr(self.loop, "_confirm_ticket", None)
            if (ticket is not None
                    and str(getattr(ticket, "request_id", "")) == request_id):
                # active loop：必须走 loop.resolve_confirm 才能唤醒生成器；
                # 它内部调用同一个 ScopedApprovalPending.resolve。
                self.loop.resolve_confirm(decision, decider=who)
                outcome = getattr(self.loop, "_confirm_outcome", None)
                error = getattr(self.loop, "_confirm_error", None)
                accepted = outcome is not None and not error
                return {"request_id": request_id, "accepted": bool(accepted),
                        "decision": decision if accepted else "",
                        "reason": ("已受理" if accepted
                                   else f"决议落盘失败：{error or 'no outcome'}"),
                        "decider": who, "presenter": "local",
                        "effective_presenter": "local"}
            outcome = service.resolve_request(
                request_id, decision, decider=who)
            return {"request_id": request_id, "accepted": True,
                    "decision": decision, "reason": "已受理",
                    "decider": who, "presenter": "local",
                    "effective_presenter": "local",
                    "outcome_status": getattr(outcome, "status", "")}
        return {"request_id": request_id, "accepted": False,
                "decision": "", "reason": "未找到待批", "decider": who,
                "presenter": "", "effective_presenter": ""}

    @property
    def providers(self) -> dict:
        """已注册供应商映射 {id: ProviderSpec}（只读——命令参数候选/切换数据源）。

        2026-09-28：此前 `server.command_args` 经 `getattr(rt, "providers")`
        取值，但属性不存在 → 恒空 dict → `/provider` 候选列表为空。
        本属性暴露装配期 `self._providers`（resolve_active_provider 单源）。

        W-UI9-pre（2026-09-29）：并行批合并曾**重复定义**本属性（同名两处、
        体相同）——此处收敛为唯一实现（单源；ruff F811 归零）。
        """
        return dict(getattr(self, "_providers", None) or {})

    @property
    def agent_presets(self) -> dict:
        """智能体预设映射 {name: AgentPreset}（只读——`/agent` 二级候选数据源）。"""
        return dict(getattr(self.assembly, "agent_presets", None) or {})

    @property
    def default_preset(self) -> Any:
        """内置默认智能体预设（`/agent` 候选 "build" 项）。"""
        return getattr(self.assembly, "default_preset", None)

    def reload_workspace(self, target: str) -> dict:
        """切工作区（**重装配 + 新会话**）——序列单源在 `product/orch/reload.py`。

        2026-11-07 OUT-000146：经 `product.api.reload_workspace` 薄包装委托；
        CLI 侧同一入口，各面只提供 rebuild。

        语义（用户 2026-10-15 裁定）：切工作区 = **等价于用新 work_dir 重启**——
        重载配置 / 权限 / 指令 / 技能 / MCP / 沙箱 / 工具 + **开新会话**
        （原会话按 work_dir 保留，`/sessions resume` 可回）。
        实现委托 `_assemble_workspace`（**单源**——与构造期同一段代码）；
        归一化 / 信任门禁 / 幂等 / 结果契约由序列给出（本方法不重复判门禁）。
        """
        from deeparche.product.api import reload_workspace as _seq

        self._ensure_turn_lifecycle_idle()

        def _rebuild(resolved: str) -> dict:
            # P1-1（REFACTOR-001）：可预检失败（渠道 binding root 缺失）必须
            # 在 detach/generation/装配之前中止——不留下旧 attachment 失效 +
            # 半注册的中间态。
            self._preflight_channel_tools()
            # 信任档与构造期**同源**（A1-c 2026-10-13）：**先判后改**——
            # `enforce` 档拒绝时立即抛错，不留半更新状态（登记门禁已在序列层判过）
            _record_workdir_trust(resolved, policy=self.trust_policy,
                                  reason="服务面运行期切换工作目录")
            result = self._assemble_workspace(resolved)
            # PLAN-000455 T3：切工作区 = 新会话——旧会话未提交的 revert
            # plan/fence 不可跨会话复活（装配成功后才收口，失败不误杀）。
            self._abort_pending_branch_plans()
            # P1-1：detach/generation 只在装配成功提交之后——失败不得失效
            # 旧 attachment / 递增 generation。
            self.detach_all()
            self._generation += 1
            self._live_feed_rotate("stale_generation")
            return result

        result = _seq(target=target, rebuild=_rebuild, current=self.work_dir)
        # P2-3（2026-11-12）：切换工作区 = 新会话——旧会话的待消费输入不得
        # 跨 workspace 执行。PLAN-000417 T1：统一走会话队列所有权切换
        # （旧队列 close 只丢 pending；in_flight 的 /cd 由执行层完成）；
        # 幂等 noop 没有换会话，pending 仍有效。
        if result.get("ok") and not result.get("noop"):
            self._sync_input_queue_owner()
            result["queue"] = "cleared"
        else:
            result["queue"] = "preserved"
        return result

    def rebind_sandbox(self, mode: str) -> dict:
        """运行期切换沙箱（`/sandbox <模式>`）——重建沙箱 + 工具面幂等重注册。

        与 CLI 侧 `product/orch/app.py::_rebuild_sandbox` **同构**：沙箱经
        `sandbox_policy.build_sandbox`（单源）重建，工具面按新后端**同名重注册**
        （`ToolRegistry` 同名覆盖语义）；状态写回 `self.*`。
        """
        self._ensure_turn_lifecycle_idle()
        from deeparche.product.orch.sandbox_policy import (
            build_sandbox as _build_sandbox,
        )
        from deeparche.product.orch.sandbox_policy import (
            resolve_sandbox_env_whitelist as _resolve_env_wl,
        )
        from deeparche.product.orch.sandbox_policy import (
            resolve_sandbox_limits as _resolve_sb_limits,
        )

        # S4：先构建**局部**对象；构建/注册/视图任一失败都不得发布 runtime
        # 状态（此前先写 self.sandbox_mode / self.sandbox ⇒ 失败后"新 mode +
        # 旧 runner"或"旧 mode + 新 view"的静默分叉）。
        target_mode = str(mode)
        new_sandbox = _build_sandbox(
            mode=target_mode, work_dir=self.work_dir,
            max_capability_level=self._sandbox_cfg.get("max_capability_level", "write"),
            failure=self._sandbox_failure,
            warn=lambda msg: warnings.warn(f"[runtime] {msg}", RuntimeWarning),
            env_whitelist=_resolve_env_wl({"sandbox": self._sandbox_cfg}),
            limits=_resolve_sb_limits({"sandbox": self._sandbox_cfg}),
        )
        if self._custom_register_tools is not None:
            new_register_tools = self._custom_register_tools
            new_subagent_child_tools = None
        else:
            new_register_tools, new_subagent_child_tools = default_tool_registrars(
                self.work_dir, self._tools_cfg, self._media_exts, new_sandbox,
                # 定义池按全局策略；per-agent 准入在 scoped 重建时应用
                effective_policy=None,
                context_getter=lambda: self.components.context,
                session_id_getter=lambda: self.session_id,
                process_owner=getattr(self, "process_owner", None),
                strict=True)
        # 子实例工具面装配器同样捕获了旧沙箱 ⇒ 经 deps 单点替换跟随。
        # 先构造新 deps（可失败步骤在视图发布前完成），提交后再赋值。
        _mgr = getattr(self.assembly, "subagent_mgr", None)
        _deps = getattr(_mgr, "_deps", None)
        new_deps = None
        if (_deps is not None and new_subagent_child_tools is not None
                and getattr(_deps, "child_tools_assembler", None) is not None):
            from dataclasses import replace as _replace
            new_deps = _replace(
                _deps, child_tools_assembler=new_subagent_child_tools)
        # P0-2（REFACTOR-001）：新注册器必须应用到 **master_tools**（产品工具
        # 唯一真源）——此前直接写 `components.tools`（当前视图）⇒ 只改了副本，
        # 下一次从 master 派生视图（/agent、渠道 reconcile、resume）就回滚成
        # 旧沙箱闭包（"界面说切了、执行走旧后端"）。同名重注册（`ToolRegistry`
        # 覆盖语义）与 CLI `_rebuild_sandbox` 同构；视图统一从 master 重建。
        # S2（OUT-000242）：master 同名重注册 + 视图重建是一个事务；失败时
        # 恢复旧注册表与旧视图引用（否则"失败不发布 self.*"仍会留下新 shell
        # 闭包在 master/components/loop 中）。
        master = self.master_tools if self.components is not None else None
        snapshot = master.snapshot() if master is not None else None
        comps = self.components
        loop = getattr(comps, "loop", None) if comps is not None else None
        prev_tools = getattr(comps, "tools", None) if comps is not None else None
        prev_loop_tools = getattr(loop, "tools", None) if loop is not None else None
        prev_cap = getattr(comps, "capability_set", None) if comps is not None else None
        has_asm_tools = hasattr(self.assembly, "tools")
        prev_asm_tools = getattr(self.assembly, "tools", None)
        view = None
        if new_register_tools is not None and master is not None:
            try:
                new_register_tools(master)
                builder = getattr(comps, "capability_builder", None)
                if builder is not None:
                    from deeparche.product.orch.agents import get_agent_state
                    from deeparche.product.tools.policy import effective_policy
                    _state = get_agent_state(comps)
                    _preset = _state.preset
                    if _preset is None:
                        _preset = getattr(self.assembly, "start_preset", None)
                    _policy = effective_policy(
                        (self._toml_config or {}).get("tools"),
                        getattr(_preset, "tool_policy", None),
                        agent_source=f"智能体预设 {getattr(_preset, 'name', '')!r}")
                    cap = builder.build(
                        _preset, _policy, base=master,
                        load_preset_tools=False)
                    view = cap.registry
                    comps.capability_set = cap
                    comps.tools = view
                    if loop is not None:
                        loop.tools = view
                    if has_asm_tools:
                        self.assembly.tools = view
                    if self._channel_tools:
                        self._reapply_channel_tools_view(
                            registry=view, components=comps,
                            assembly=self.assembly)
                        view = comps.tools
                else:
                    view = self._rebuild_tool_view_from_master()
            except Exception:
                if snapshot is not None:
                    master.restore(snapshot)
                if comps is not None:
                    comps.tools = prev_tools
                    comps.capability_set = prev_cap
                if loop is not None:
                    loop.tools = prev_loop_tools
                if has_asm_tools:
                    self.assembly.tools = prev_asm_tools
                raise

        # ---- commit（此后只做不会失败的状态赋值）-------------------------
        self.sandbox = new_sandbox
        self.sandbox_mode = target_mode
        self._register_tools = new_register_tools
        self._subagent_child_tools = new_subagent_child_tools
        self._sandbox_source = "运行期命令（已写回 [sandbox].mode）"
        if new_deps is not None:
            _mgr._deps = new_deps
        return {"ok": True, "mode": self.sandbox_mode,
                "runner": type(new_sandbox).__name__
                          if new_sandbox is not None else None,
                # 命令层用它同步 `ctx.sandbox_runner`（status 的 effective 真源）
                "runner_object": new_sandbox,
                # 命令层用它同步 `ctx.tools` / `loop.tools`（sync 不回退旧视图）
                "view": view}

    def _rebind_resume_approval(self, old_context: Any, old_loop: Any,
                                context: Any, loop: Any,
                                session_id: str) -> None:
        """M1.2d：服务面 resume 的新 scope/approval port 重绑。"""
        from deeparche.orch.scope import SessionScope
        from deeparche.product.orch.actions.base import (
            _rebind_resume_approval,
        )
        old_scope = getattr(self.assembly, "scope", None)
        try:
            new_scope = (old_scope.child(session_id=session_id)
                         if old_scope is not None
                         else SessionScope(session_id=session_id))
        except Exception:  # noqa: BLE001 —— 旧 scope 已关闭：安全回退新根
            new_scope = SessionScope(session_id=session_id)
        _rebind_resume_approval(
            old_loop=old_loop, old_context=old_context,
            context=context, loop=loop, scope=new_scope,
            session_id=session_id, work_dir=self.work_dir)
        try:
            new_scope.own("writer_owner", self._writer_owner())
        except Exception:  # noqa: BLE001 —— 桥接登记失败不阻断已有重绑
            pass
        self.assembly.scope = new_scope

    def _ensure_runtime(self) -> Any:
        """构造/复用会话运行时（消息日志保持引用——运行时与产品同源）。"""
        rt = self._runtime
        if rt is None:
            from deeparche.orch.runtime import SessionRuntime
            from deeparche.product.orch.revert import (
                finalize as revert_finalize,
            )
            from deeparche.product.orch.revert import (
                snapshot_begin,
                snapshot_recorder,
            )
            rt = SessionRuntime(
                self.components, self.session_mgr,
                session_id=self.session_id, messages_log=self._messages,
                args=self.args,
                snapshot=snapshot_recorder(self.components),
                snapshot_begin=snapshot_begin(self.components),
                revert_finalize=revert_finalize,
                subagent_mgr=self._subagent_mgr,
                approval_rebind=self._rebind_resume_approval,
                owner_id=self._writer_owner())
            self._runtime = rt
        return rt

    def _approval_owned_by_port(self) -> bool:
        """loop/context 是否已有 ApprovalPort（terminal 业务 audit owner）。"""
        try:
            loop = self.loop
            ctx = self.context
        except Exception:  # noqa: BLE001 —— 纯 callback 测试替身无装配
            return False
        return bool(getattr(loop, "approval", None)
                    or getattr(ctx, "approval_port", None))

    def _make_decider(self, cb: Callable[..., str] | None) -> Callable[[Any], str]:
        """审批回调适配：单参 `ApprovalInfo` 门面 → 事件签名（非法值/异常 → deny）。

        2026-09-14（审计补齐——服务面审批审计）：每次决策落审计——
        含"无回调自动拒绝"（approver="policy"）与"回调异常/非法值拒绝"
        （approver="error"）两条安全路径；服务面（WebUI/脚本/第三方前端）
        审批具备审计轨迹。
        2026-09-16（U3 单源）：落盘经 `audited_decision` 单点（审计策略
        ——截断/失败不阻断——与 CLI 同一实现）。
        2026-09-24（批 B6）：`args_display` 改 **JSON** 显示（此前 `str(dict)`
        = Python repr 单引号——WebUI/飞书确认卡直接展示，观感/可复制性差）。
        2026-11-08（OUT-000159）：有 ApprovalPort 时 terminal 是业务 audit
        owner；API callback 只决策、不重复落审。
        2026-12-09（DEC-000126 D2）：五参门面一步替换为
        `on_approval(info: ApprovalInfo)`——身份随信息对象直达回调，
        不再依赖展示字符串反查或线程局部透传。
        """
        from deeparche.product.orch.approval_pending import audit_decision
        owned_by_port = self._approval_owned_by_port()

        def _audit(event: Any, decision: str, approver: str) -> str:
            if owned_by_port:
                return decision
            return audit_decision(
                self.work_dir,
                getattr(event, "tool_name", "") or "",
                decision,
                summary=str(getattr(event, "tool_arguments", "") or ""),
                approver=approver)

        if cb is None:
            return lambda event: _audit(event, "deny", "policy")

        def _decide(event: Any) -> str:
            # DEC-000126 D2：身份随 `ApprovalInfo` 直达回调（与 confirm_request
            # 事件同一 ticket）；展示字段只是展示，不反向解析。
            from deeparche.product.orch.approval_identity import take_source
            tool_name = getattr(event, "tool_name", "") or ""
            tool_arguments = getattr(event, "tool_arguments", "")
            risk_line_text = ""
            try:
                from deeparche.product.orch.tool_risk import risk_line
                _tools = getattr(self, "tools", None)
                risk_line_text = risk_line(
                    _tools.get(tool_name) if _tools is not None else None)
            except Exception:                            # noqa: BLE001
                risk_line_text = ""
            model_reason = ""
            if isinstance(tool_arguments, dict):
                _mr = str(tool_arguments.get("reason", "") or "").strip()
                model_reason = (_mr[:80] + "...") if len(_mr) > 80 else _mr
            info = ApprovalInfo(
                request_id=str(getattr(event, "request_id", "") or ""),
                session_id=str(
                    getattr(self, "session_id", "")
                    or getattr(event, "session_id", "") or ""),
                call_id=str(getattr(event, "tool_call_id", "") or ""),
                args_hash=str(getattr(event, "args_hash", "") or ""),
                source=take_source(),
                tool_name=tool_name,
                args_display=_args_display(tool_arguments),
                risk_line=risk_line_text,
                model_reason=model_reason,
                system_reason=str(getattr(event, "reason", "") or ""),
                status="requested",
            )
            try:
                decision = cb(info)
                if decision not in ("approve", "deny", "remember"):
                    return _audit(event, "deny", "error")
                return _audit(event, decision, "api")
            except Exception:
                return _audit(event, "deny", "error")

        return _decide

    def _command_registry(self) -> Any:
        """命令注册表（scoped registry——与 CLI 分发同源）。"""
        return self.tools


class SessionRuntime:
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

    @property
    def loop(self) -> Any:
        return self.components.loop

    @property
    def context(self) -> Any:
        return self.components.context

    @property
    def session(self) -> Any:
        return self.components.session

    @property
    def tools(self) -> Any:
        return self.components.tools

    @property
    def master_tools(self) -> Any:
        return getattr(self.assembly, "master_tools", None) or self.tools

    @property
    def turn_retiring(self) -> bool:
        """可见 retiring 投影：当前有已请求取消、等待 worker settle 的回合。"""
        return _turn_lifecycle_state_for(self) == "retiring"

    def run(self, task: str, *,
            on_approval: Callable[[ApprovalInfo], str] | None = None,
            on_event: Callable[[Any], None] | None = None,
            emit: Callable[[str, str], None] | None = None) -> Any:
        """执行一个完整回合（同步）——返回 TurnResult（含 final_content）。

        批4（2026-09-22）：业务输入经**输入队列**（唯一入口——单会话
            FIFO 串行）；handler 内仍走既有 `_run_turn`（零第二套业务）。
            队列拒绝（超深）→ RuntimeError（可见——不静默丢弃）。
        """
        cancel_flag = threading.Event()

        def _arm_cancel() -> None:
            cancel_flag.set()

        _register_turn_cancel_waiter_for(self, _arm_cancel)
        r = None
        try:
            r = self.input_queue.enqueue(
                KIND_USER_TEXT,
                {"task": task, "on_approval": on_approval,
                 "on_event": on_event, "emit": emit,
                 "_turn_cancel_flag": cancel_flag},
                source="api")
            if not r.accepted:
                raise RuntimeError(f"输入未被受理：{r.error}")
            # 自动续跑（A4 2026-10-13）：`auto_continue=True` ⇒ 队列消费语义变为
            # **队空才停**（与 CLI REPL `process_all()` 同语义）——回合边界入队的
            # 续跑条目（`source="continuation"`）**真正执行**（此前只入队无人消费
            # ⇒ 服务面永不续跑）。默认 False ⇒ 既有行为逐字不变。
            return self.input_queue.process_until(r.item_id,
                                                  drain=self.auto_continue)
        finally:
            _unregister_turn_cancel_waiter_for(self, _arm_cancel)

    def stream(self, task: str, *,
               on_approval: Callable[[ApprovalInfo], str] | None = None
               ) -> Iterator[Any]:
        """执行一个完整回合（流式）——产出 api DisplayEvent 事件流。

        回合在后台线程驱动（run_turn 同步链），事件经可取消邮箱转发——
        调用方正常消费完后本轮已 finalize（消息入库/快照/会话保存）。
        `close()`/提前弃流立即请求取消并返回（不 join 后台 worker）；worker
        继续在后台 finalize，settle 后释放单消费者/driver 状态。
        """
        mailbox = TurnEventMailbox()
        box: dict[str, Any] = {}
        cancel_flag = threading.Event()

        def _arm_cancel() -> None:
            cancel_flag.set()
            mailbox.cancel()

        _register_turn_cancel_waiter_for(self, _arm_cancel)
        # 批4：业务输入经队列（调用方线程入队——FIFO 顺序确定；worker
        # 内经 process_until 消费自己那条——事件流机制不变）
        try:
            _r = self.input_queue.enqueue(
                KIND_USER_TEXT,
                {"task": task, "on_approval": on_approval,
                 "on_event": mailbox.put,
                 "_turn_cancel_flag": cancel_flag},
                source="api")
            if not _r.accepted:
                raise RuntimeError(f"输入未被受理：{_r.error}")
        except BaseException:
            _unregister_turn_cancel_waiter_for(self, _arm_cancel)
            raise

        def _produce() -> None:
            try:
                # 自动续跑（A4 2026-10-13）：与 `run()` **同源**——
                # `auto_continue=True` 时续跑回合在**同一事件流**内继续产出
                # （流到队空才收尾）；默认 False ⇒ 一条流 = 一个回合（不变）。
                box["result"] = self.input_queue.process_until(
                    _r.item_id, drain=self.auto_continue)
            except BaseException as exc:  # noqa: BLE001 —— 转发到消费侧
                box["error"] = exc
            finally:
                mailbox.put(_DONE)

        worker = threading.Thread(target=_produce, daemon=True)
        worker.start()
        try:
            while True:
                item = mailbox.get()
                if item is None or item is _DONE:
                    break
                yield item
        finally:
            _unregister_turn_cancel_waiter_for(self, _arm_cancel)
            # 消费者提前弃流/提前取消：请求取消后立即返回（不 join worker）；
            # 正常完成时 box 已有结果/错误，不重复取消。
            if "result" not in box and "error" not in box:
                cancel_flag.set()
                try:
                    self.cancel()
                except Exception:
                    pass
        if "error" in box:
            raise box["error"]

    def _queue_user_text(self, payload: dict) -> Any:
        """业务文本 handler（既有 `_run_turn` 路径——等价原 run 语义）。

        S4（2026-09-26）：`media_parts`（多模态）与 `user_extra`（如 images——
        展示层键）由 payload 透传；平台/服务层只做透传与合并（零约定）。
        0.26.1：`user_ts`（入队时刻）透传——用户消息 ts 单源（队列打点）。
        """
        # 取消已先于回合真正启动（close/取消竞态）：不启动新的 LLM/工具副作用，
        # 返回真实取消结果（不伪造完成；队列条目照常完成）。
        if _payload_cancel_requested(payload):
            self.last_content = ""
            return _pre_cancelled_result()
        # R4（2026-12-08）：交互来源标记（`turn.stream(source=...)` 透传）——
        # `cli` = 用户新输入；`continuation` = 续跑驱动的回合；`task` =
        # `--task` 单任务（非 REPL 输入）；缺省（api/run）= 程序化面。
        # R4c（2026-12-09）：B7 用户活动通知由**交互面在读取输入后、分发前**
        # 统一发出一次（旧 CLI `repl.py:394` 同位置）；运行时不再按 source
        # 重复通知——否则 CLI 回合会双通知（来源两次暂停/两行提示）。
        _origin = str(payload.get("source") or "")
        _emit_origin = payload.get("emit")
        # R4b（2026-12-08）：即时展示通道——节奏提示（`⏱ …`）必须在
        # interval 睡眠**之前**可见；`emit` 是回合边界行（CLI 收尾才打印）。
        _notice_origin = payload.get("notice")
        if not callable(_notice_origin):
            _notice_origin = _emit_origin
        # R5b（2026-12-09）：子代理运行状态提示复用同一即时通道——只接受
        # 显式 `notice`（`emit` 是回合边界收集器，不能承载等待中的进度行）；
        # 之后由既有 `_tick_subagent_approvals` 节流调用（不新增扫描源）。
        _status_notice = payload.get("notice")
        if callable(_status_notice):
            self._status_notice = _status_notice
        result = self._run_turn(payload["task"],
                                on_approval=payload.get("on_approval"),
                                on_event=payload.get("on_event"),
                                emit=payload.get("emit"),
                                media_parts=payload.get("media_parts"),
                                user_ts=payload.get("ts"),
                                user_extra=payload.get("user_extra"),
                                queue_wait_ms=payload.get("queue_wait_ms"))
        self.last_content = result.final_content
        # **回合边界刷新**（2026-10-13 单源）：detach 语义配套——平台在
        # `wait_policy="detach"` 下不注入后台结果（`core/loop.py` 只在 wait_all
        # 分支注入）⇒ 面必须自己取回。服务面此前**完全没有**：后台（子代理 /
        # background 工具）结果既不进上下文、也不落盘 ⇒ **永久丢失**。
        # 展示经**既有 emit 通道**（CLIENT 文本面——与回合内输出同一条路）。
        _emit = payload.get("emit")
        try:
            _lines = self.flush_boundary()
            if _lines and callable(_emit):
                # 结构化行 `(kind, text)`：`apply` = 机制提示（热重载已应用），
                # 其余 = 用户可见文本（后台结果 / 能力变更）——两者都经既有 emit
                # 通道推给客户端（level 统一 "info"；细分交由展示层按 kind 决定）
                for _kind, _line in _lines:
                    _emit(_line, "info")
        except Exception as exc:     # noqa: BLE001 —— 刷新失败不改变回合结果
            warnings.warn(f"[runtime] 回合边界刷新失败: {exc}", RuntimeWarning)
        # 回合结束的 goal 生命周期已在装配层 `components.after_turn` 内执行
        # （平台 run_turn 收尾调用；CLI/API/--task 同源，无第二接线点）。
        # **回合间续跑**（2026-10-13——A4 单源）：驱动件在
        # `continuation.next_turn_input`（与 CLI **同一实现**）；服务面此前**永不续跑**
        # （有 `/goal` 与 goal 工具族、长驻进程，却没有任何驱动点）。
        # 语义：goal 的 user 投影块已由 `components.after_turn` 写入；本驱动件
        # 只决定是否入队下一回合输入（不再在来源内自行注入第二份块）。
        # **是否真的起下一回合**由构造档 `auto_continue` 决定（**默认 False**）：
        # 开 ⇒ 队列消费语义 = "队空才停"（`process_until(drain=True)`，与 CLI
        # REPL 的 `process_all()` **同语义**）⇒ 入队的续跑条目被执行；关 ⇒ 条目
        # 留在队列等**下一次显式驱动**（`run()`/`stream()`）⇒ 零意外成本
        # （`[tools.goal].auto_continue` 默认 true ⇒ 默认开等于"部署即自燃"）。
        # 节奏：服务面**无** `interval_s` 等待（`interval_wait=False`）——间隔是
        # **交互面**语义（给用户反应时间 + 可 Ctrl+C 中断）；程序化面在回合处理
        # 内 sleep 只会拖长调用方等待，节奏由调用方/队列自身决定。
        # R4c（2026-12-09）：`task`（`--task` 单任务）不是交互输入，也不得
        # 生成续跑条目——旧 CLI task 路径直接 `run_turn` 后就退出（无
        # `next_turn_input`/interval/入队）；否则 pending 会被后续 REPL
        # `_maybe_continue` 消费成非预期回合。
        if _origin == "task":
            return result
        try:
            from deeparche.product.orch import continuation as _cont

            _cost = None
            try:
                _cost = float(getattr(self.components.cost_tracker,
                                      "total_cost", None))
            except (TypeError, ValueError):
                _cost = None
            _nxt = _cont.next_turn_input(
                work_dir=self.work_dir, context=self.components.context,
                session_id=self.session_id, cost_total=_cost,
                # 服务面**无** interval 等待（下一次驱动本身就是间隔）；交互
                # 来源（cli / continuation 回合）恢复旧 CLI 节奏：⏱ 提示 +
                # interval_s 睡眠（R4 2026-12-08——由来源自持 interval_s）。
                interval_wait=_origin in ("cli", "continuation"),
                # D2（2026-10-16）：注入文案表（续跑段 `goal_inject`）从装配产物取
                inject_messages=getattr(self.components, "inject_messages", None),
                # R4b：节奏提示走即时通道（区间睡眠之前可见）；续跑正文
                # （注入文案）不是必须立即展示的内容，仍走回合边界 emit。
                on_notice=(lambda line: _notice_origin(line, "info"))
                if callable(_notice_origin) else None)
            if _nxt:
                self.input_queue.enqueue(KIND_USER_TEXT, {"task": _nxt},
                                         source="continuation")
        except Exception as exc:     # noqa: BLE001 —— 续跑失败不改变回合结果
            warnings.warn(f"[runtime] 回合间续跑失败: {exc}", RuntimeWarning)
        return result

    def notify_user_activity(self, *, reason: str = "") -> list[str]:
        """告知续跑来源"用户有新输入/命令"（B7）——委托 continuation 单源。

        Returns:
            展示行（来源自持文案；通常 0/1 行）。空表 = 无来源接管/已暂停。
        """
        try:
            _cost = float(getattr(
                self.components.cost_tracker, "total_cost", None))
        except (TypeError, ValueError):
            _cost = None
        from deeparche.product.orch import continuation as _cont
        return list(_cont.notify_user_activity(
            work_dir=self.work_dir, context=self.components.context,
            session_id=self.session_id, cost_total=_cost,
            reason=reason or "检测到用户新输入/命令"))

    def flush_boundary(self) -> list[tuple[str, str]]:
        """空闲/回合边界 drain（幂等——无待收内容即空表）。

        单源委托 `flush_turn_boundary`（后台结果 / 能力变更 / 热重载）——
        交互面在**下一提示前**调用（旧 CLI `_drain_background_events`），
        也由回合内 `_queue_user_text` 回合收口调用（既有语义）。
        """
        from deeparche.product.orch.turn_boundary import flush_turn_boundary
        lines = flush_turn_boundary(
            background_runner=getattr(self.assembly, "background_runner", None),
            context=self.components.context, messages_log=self._messages,
            components=self.components, work_dir=self.work_dir,
            subagent_mgr=self._subagent_mgr,
            # D2（2026-10-16）：注入文案表（能力变更通知 `skills_updated` /
            # `mcp_updated` + 热重载行）——从装配产物取（真源唯一；
            # 服务面**不自己读 toml**：原始全局节 ≠ 并层结果）
            inject_messages=getattr(self.components, "inject_messages", None))
        if lines:
            # 边界注入的 notice 事件 → 派生展示缓存（单一写者=事件）。
            from deeparche.product.orch.transcript_view import (
                refresh_messages_log)
            refresh_messages_log(self.components.context, self._messages)
        return list(lines)

    def cancel(self) -> None:
        """取消当前回合/后台任务（与 CLI Ctrl+C 同一回路：loop.cancel）。

        立即：本回合 token/LLM/工具取消（T1/T2）、根会话未决审批拒绝并唤醒
        （`cancel_pending`）、子代理级联取消（含其 pending 审批）；不 join
        后台 worker/finalize（由 worker 在后台 settle 后释放占用）。
        幂等；无回合在途时无操作（异常吞没——取消路径不阻断调用方）。
        """
        before_state = _turn_lifecycle_state_for(self)
        waiters = _mark_turns_retiring_for(self)
        if before_state == "running":
            self._publish_live_ephemeral(
                "turn_status",
                {"state": "retiring", "cancelling": True})
        try:
            self.loop.cancel()
        except Exception:
            pass
        _mgr = getattr(self, "_subagent_mgr", None)
        if _mgr is not None:
            try:
                _mgr.cancel_all_subagents()
            except Exception:
                pass
        try:
            _approval = self._local_approval_service()
        except AttributeError:
            _approval = None
        if _approval is not None and hasattr(_approval, "cancel_pending"):
            try:
                _approval.cancel_pending(decider="turn_cancel")
            except Exception:
                pass
        for waiter in waiters:
            try:
                waiter()
            except Exception:
                pass

    def submit(self, attachment_id: str, kind: str,
               payload: dict | None = None, *, source: str = "api"):
        """公共展示入队：必须通过 controller attachment/lease。"""
        self._require_attachment(attachment_id, write=True)
        return self._submit_internal(kind, payload, source=source)

    def _submit_internal(self, kind: str, payload: dict | None = None, *,
                         source: str = "api"):
        """内部/CLI 入队（不暴露为公共展示契约）。"""
        return self.input_queue.enqueue(kind, payload, source=source)

    def _bind_compaction_notice(self) -> None:
        """把自动压缩通知 observer 接到当前 loop（T5）。

        失败只告警、不阻断回合（通知不是压缩本体）；每次回合重接，
        保证 `/sessions resume`、`/new`、`/agent` 换 loop 后仍生效。
        """
        try:
            from deeparche.product.orch.compaction_notice import (
                CompactionInternalObserver,
                bind_compaction_notice,
            )

            if self._compaction_notice is None:
                self._compaction_notice = CompactionInternalObserver(
                    context_getter=lambda: getattr(
                        self.components, "context", None),
                    display_getter=lambda: self._turn_event_sink)
            if not bind_compaction_notice(self.loop, self._compaction_notice):
                warnings.warn(
                    "[压缩] 当前 loop 不支持 set_compaction_observer——"
                    "sys_internal 通知未接线", RuntimeWarning)
        except Exception as exc:  # noqa: BLE001 —— 通知接线不得阻断回合
            warnings.warn(
                f"[压缩] 通知接线失败（不影响回合）: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning)

    def _run_turn(self, task: str,
                  on_approval: Callable[[ApprovalInfo], str] | None = None,
                  on_event: Callable[[Any], None] | None = None,
                  emit: Callable[[str, str], None] | None = None,
                  *,
                  media_parts: list | None = None,
                  user_ts: str | None = None,
                  user_extra: dict | None = None,
                  queue_wait_ms: int | None = None) -> Any:
        """经 SessionRuntime 单源驱动回合（与无头路径同一入口）。

        T4（PLAN-000454）：`queue_wait_ms` 来自 InputQueue 消费点（单调时钟；
        None = 该输入未经入队/未知，不伪造）。
        """
        rt = self._ensure_runtime()
        # PLAN-000418 T1：新会话（延迟物化）的**首次用户输入**——在既有
        # 回合落盘路径（persist_turn/save_index）之前把 active 配置写进
        # 内存 checkpoint；无输入时不会走到这里（不改变落盘时机）。
        _ctx = getattr(self.components, "context", None)
        if _ctx is not None and getattr(_ctx, "event_journal", None) is None:
            from deeparche.product.orch.model_state import snapshot_active_config
            snapshot_active_config(
                getattr(self.components.session, "checkpoint", None),
                provider=str(getattr(self, "_active_provider", "")
                             or getattr(self, "_provider", "") or ""),
                model=str(getattr(self, "_active_model", "")
                          or getattr(self, "_model", "") or ""),
                agent=str(getattr(self, "_active_agent", "") or ""))
        cb = (on_approval if on_approval is not None
              else self.on_approval)
        _decider = self._make_decider(cb)

        # 批4：确认回复经队列（控制消息即时派发——既有 decider 原样执行；
        # source 标签与审计统一；子代理审批 tick 复用同一包装）
        def decider(event: Any, _d=_decider) -> str:
            r = self.input_queue.enqueue(KIND_CONFIRM,
                                         {"event": event, "decider": _d},
                                         source="api")
            decision = (r.result or "deny") if r.accepted else "deny"
            self._publish_live_ephemeral(
                "approval_state",
                {"state": "decided",
                 "request_id": str(getattr(event, "request_id", "") or ""),
                 "decision": str(decision)})
            if not r.accepted:
                return "deny"          # 队列异常 → 安全拒绝（不静默放行）
            return r.result or "deny"

        self._active_decider = decider  # 子代理审批 tick 同源复用（本回合）
        # R5：session 级回调与回合回调**同源**（同一 `_decider` 包装）；
        # 回合结束后不清空——子代理待批在回合间仍需同一决策方推进。
        self._session_decider = decider
        try:
            # T5：sys_internal start/end 的即时展示走本回合既有 DisplayEvent
            # 回调（durable 事实由 transcript 的 sys_internal 承载）。
            self._turn_event_sink = on_event
            self._bind_compaction_notice()
            _orig_on_event = on_event

            def _live_on_event(event: Any) -> None:
                self._publish_display_event(event)
                if _orig_on_event is not None:
                    _orig_on_event(event)

            result = rt.run(task, on_confirm=decider,
                            on_event=_live_on_event, emit=emit,
                            media_parts=media_parts, user_ts=user_ts,
                            user_extra=user_extra,
                            queue_wait_ms=queue_wait_ms)
        finally:
            self._turn_event_sink = None
            self._active_decider = None
        # S2（2026-09-23）：会话自动命名（通道 C `title`）——**触发点在平台
        # `run_turn`**（装配经 `BuildConfig.after_turn` 注入 ⇒ 所有面同源）。
        # 2026-10-13：本处原先的显式调用**已删除**——它是"只有服务面接线"的
        # 漂移来源（CLI 三条回合路径因此完全失效）；现由 `run_turn` 统一调用。
        return result

    def sync_from_context(self, ctx: Any) -> None:
        """命令执行后同步（ctx 为唯一真源——对齐 CLI REPL 语义）。"""
        # /cd 会递增 generation；旧装配期 ctx 禁止覆盖新 components。
        ctx_generation = getattr(ctx, "_runtime_generation", None)
        if (ctx_generation is not None
                and ctx_generation != self._generation):
            return
        before_live_key = (str(getattr(self, "session_id", "") or ""),
                           int(getattr(self, "_generation", 1) or 1))
        # 展示开关回写（2026-12-08 R4）：命令上下文是可变状态真源；
        # `/cost-display` `/verbose` 修改后必须跨命令持久（每次 execute 新建
        # 上下文），否则开关下一次命令即失效。CLI 经 CommandOutcome 读取
        # 本状态做打印门控；服务面保持一致语义。
        if hasattr(ctx, "cost_display"):
            self._cost_display = bool(ctx.cost_display)
        if hasattr(ctx, "verbose"):
            self._verbose = bool(ctx.verbose)
            _args_obj = getattr(self, "args", None)
            if _args_obj is not None and hasattr(_args_obj, "verbose"):
                _args_obj.verbose = self._verbose
        if getattr(ctx, "messages_log", None) is not None:
            self._messages = ctx.messages_log
        if getattr(ctx, "current_session_id", None):
            self._session_id_override = ctx.current_session_id
        # 恢复结果只属于被 resume 的那个会话；命令切走会话（/new、/sessions
        # resume 到别的 id）后不得继续暴露旧会话的 restore 状态。
        _info = getattr(self, "_restore_info", None)
        if (isinstance(_info, dict)
                and getattr(ctx, "current_session_id", None)
                and str(ctx.current_session_id)
                != str(_info.get("session_id") or "")):
            self._restore_info = None
        # H1 2026-09-25：渲染上下文 live 事实同步（/provider /model /agent）
        if getattr(ctx, "provider", None):
            self._active_provider = ctx.provider
        if getattr(ctx, "model", None):
            self._active_model = ctx.model
        if getattr(ctx, "start_preset", None) is not None:
            self._active_agent = str(getattr(ctx.start_preset, "name", "") or "")
            # PLAN-000419：`/agent` 成功后的新预设必须回写装配投影——下一次
            # `/model` `/provider` 的 command_context 从 assembly 读 start_preset/
            # agent_prompt_text；不回写会用回启动默认并重置 _active_agent。
            self.assembly.start_preset = ctx.start_preset
            _prompt_text = getattr(ctx, "agent_prompt_text", "")
            if _prompt_text:
                self.assembly.agent_prompt_text = _prompt_text
        # F0（PLAN-000422 T1）：thinking 投影镜像——live adapter.thinking 是
        # `/thinking` 的写入点，args 只作 startup/restore fallback 的镜像。
        # 此前回写门控在 `_restore_info` dict 分支内 ⇒ 新会话（None）永远
        # 停在启动默认；现移出，并在 adapter 不可用（测试替身/未装配）时
        # 采用本命令已解析的 ctx 值——非配置命令两者都为空，不覆盖现有值。
        _live = live_thinking_state(getattr(self, "components", None))
        _thinking: bool | None = None
        _effort = ""
        if _live is not None:
            _thinking, _effort = _live
        elif getattr(ctx, "thinking_effort", None):
            _thinking = bool(getattr(ctx, "thinking", True))
            _effort = str(ctx.thinking_effort)
        _args_obj = getattr(self, "args", None)
        if _args_obj is not None:
            if _thinking is not None and hasattr(_args_obj, "thinking"):
                _args_obj.thinking = bool(_thinking)
            # 非 /thinking 命令不得把已有 effort 覆盖为 None。
            if _effort and hasattr(_args_obj, "thinking_effort"):
                _args_obj.thinking_effort = str(_effort)
        # R1（REVIEW-000688）：同会话配置切换（/provider /model /agent
        # /thinking）后，restore_info.active_* 必须跟随当前运行时；saved/
        # source/restored/fallback_reason 保持恢复来源语义，不因切配置改写。
        _info = getattr(self, "_restore_info", None)
        if isinstance(_info, dict):
            _info["active_provider"] = str(
                getattr(self, "_active_provider", "") or "")
            _info["active_model"] = str(
                getattr(self, "_active_model", "") or "")
            _info["active_agent"] = str(
                getattr(self, "_active_agent", "") or "")
            if _effort:
                _info["active_effort"] = str(_effort)
        if getattr(ctx, "loop", None) is not None:
            self.components.loop = ctx.loop
        if getattr(ctx, "context", None) is not None:
            self.components.context = ctx.context
        if getattr(ctx, "session", None) is not None:
            self.components.session = ctx.session
        if getattr(ctx, "tools", None) is not None:
            self.components.tools = ctx.tools
        # M1.2d：/sessions resume 换的是新 SessionScope；后续命令上下文必须跟随，
        # 否则下一次 command_context_from 会拿到旧 scope/service。
        if getattr(ctx, "scope", None) is not None:
            self.assembly.scope = ctx.scope
        # 2026-12-05：assembly 是 command_context_from 的桥接源——命令切换
        # 会话/loop/context/tools 后必须与活引用同源，否则下一次 command
        # 会从旧 context 派生 pending/journal 状态（/new 后尤其错误）。
        if getattr(ctx, "current_session_id", None):
            self.assembly.current_session_id = ctx.current_session_id
        if getattr(ctx, "loop", None) is not None:
            self.assembly.loop = ctx.loop
        if getattr(ctx, "context", None) is not None:
            self.assembly.context = ctx.context
        if getattr(ctx, "session", None) is not None:
            self.assembly.session = ctx.session
        if getattr(ctx, "tools", None) is not None:
            self.assembly.tools = ctx.tools
        rt = self._runtime
        if rt is not None:
            rt.messages_log = self._messages
            rt.session = self.components.session
            if getattr(ctx, "current_session_id", None):
                rt.session_id = ctx.current_session_id
        after_live_key = (str(getattr(self, "session_id", "") or ""),
                          int(getattr(self, "_generation", 1) or 1))
        if after_live_key != before_live_key:
            self._live_feed_rotate("stale_generation")
        elif getattr(self, "_live_feed", None) is not None:
            self._ensure_live_feed()
        # 渠道工具在 /agent（预设视图重建）后必须重新并入当前视图。
        if getattr(self, "_channel_tools", None):
            self._reapply_channel_tools_view()

    # ----------------------------------------------- 会话时间线分支（API）
    def _branch_context(self) -> Any:
        ctx = self.command_context()
        ctx._runtime_generation = int(self._generation)
        return ctx

    def _abort_pending_branch_plans(self) -> None:
        """放弃未提交的回退计划（PLAN-000455 T3 abort 收口；幂等）。

        revert plan 持有 session mutation fence reservation；新建计划替代、
        fork/resume 会话切换、runtime 关闭时必须 abort，否则旧 reservation
        会持续阻塞后台 token。
        """
        plans = dict(getattr(self, "_branch_plans", {}) or {})
        if not plans:
            return
        self._branch_plans.clear()
        from deeparche.product.orch.session_branch import abort_branch_plan
        for plan in plans.values():
            try:
                abort_branch_plan(plan)
            except Exception:                             # noqa: BLE001
                # 收口失败不遮蔽当前操作（计划已在本地消费）。
                pass

    def _ensure_branch_idle(self) -> None:
        """fork/revert plan/commit/undo 的并发闸门（流式/排队/待批拒绝）。"""
        from deeparche.orch.session_lock import SessionBusy

        self._ensure_turn_lifecycle_idle()
        in_flight = getattr(self.input_queue, "in_flight", None)
        if in_flight is not None:
            raise SessionBusy(str(self.session_id), None)
        pending = getattr(self.input_queue, "list_pending", None)
        if callable(pending) and list(pending() or []):
            raise SessionBusy(str(self.session_id), None)
        service = self._local_approval_service()
        pending = getattr(service, "list_pending", None)
        if callable(pending):
            try:
                if list(pending() or []):
                    raise SessionBusy(str(self.session_id), None)
            except SessionBusy:
                raise
            except Exception:                             # noqa: BLE001
                pass

    def fork_session(self, attachment_id: str, *,
                     event_id: str | None = None) -> ForkResult:
        """API：从当前时间线分叉（只复制对话；无文件/after/include-target）。

        `event_id` 必须是可见 user turn start（目标 user event 不进入新分支）；
        assistant/tool/control 一律拒绝（`target_not_user_turn`）。
        成功后旧 attachment/generation 失效，返回新 controller attachment。
        """
        from deeparche.product.orch.session_branch import (
            SessionBranchService,
        )

        self._require_attachment(attachment_id, write=True)
        self._ensure_branch_idle()
        # fork = 会话切换：旧的未提交 revert plan 不可再提交，先 abort。
        self._abort_pending_branch_plans()
        ctx = self._branch_context()
        service = SessionBranchService(ctx)
        try:
            plan = (service.plan_fork_event(service.session_ref, event_id)
                    if event_id else service.plan_fork_head(service.session_ref))
            try:
                result = service.commit_fork(plan)
            finally:
                # commit 正常/异常都会释放；此处 abort 幂等兜底。
                service.abort_branch_plan(plan)
        except Exception as exc:                          # noqa: BLE001
            raise _branch_api_error(exc) from exc
        self.sync_from_context(ctx)
        self.detach_all()
        self._generation += 1
        self._live_feed_rotate("stale_generation")
        attachment = self.attach("controller")
        # PLAN-000417 T1：fork 成功 = 会话切换——旧队列关闭、新会话空队列。
        self._sync_input_queue_owner()
        return replace(result, new_attachment_id=attachment.attachment_id,
                       cursor=int(attachment.cursor))

    def revert_plan(self, attachment_id: str, *, event_id: str | None = None,
                    turn: int | None = None,
                    checkpoint: str | None = None,
                    scope: str) -> RevertPlan:
        """API：生成只读回退计划（plan_id 留给 revert_commit 校验）。

        `event_id` 必须是可见 user turn start；计划同时报告
        `target_event_id`（实际 cut boundary）与 `target_user_event_id`
        （用户选择的 user turn），两者不互相代偿。
        """
        from deeparche.product.orch.session_branch import (
            SessionBranchService,
        )

        self._require_attachment(attachment_id, write=True)
        self._ensure_branch_idle()
        given = [x for x in (event_id, turn, checkpoint) if x is not None]
        if len(given) != 1:
            raise ValueError("revert_plan 必须且只能给 event_id/turn/checkpoint 之一")
        # 新建计划替代：旧未提交计划必须 abort，释放其 fence reservation。
        self._abort_pending_branch_plans()
        ctx = self._branch_context()
        service = SessionBranchService(ctx)
        try:
            if event_id is not None:
                plan = service.plan_revert_event(
                    service.session_ref, str(event_id), str(scope))
            elif turn is not None:
                plan = service.plan_revert_turn(
                    service.session_ref, int(turn), str(scope))
            else:
                plan = service.plan_revert_checkpoint(
                    service.session_ref, str(checkpoint), str(scope))
        except Exception as exc:                          # noqa: BLE001
            raise _branch_api_error(exc) from exc
        self._branch_plans[plan.plan_id] = plan
        return service.public_revert_plan(plan)

    def revert_commit(self, attachment_id: str,
                      plan_id: str) -> RevertResult:
        """API：提交由同会话 revert_plan 生成的计划（view/head 变化拒绝）。"""
        from deeparche.product.orch.session_branch import (
            BranchPlanStale, SessionBranchService,
        )

        self._require_attachment(attachment_id, write=True)
        self._ensure_branch_idle()
        plan = self._branch_plans.pop(str(plan_id), None)
        if plan is None:
            raise ValueError(f"回退计划不存在或已被消费: {plan_id!r}")
        if plan.session_ref != self.session_id:
            from deeparche.product.orch.session_branch import (
                abort_branch_plan,
            )
            abort_branch_plan(plan)
            raise StaleGeneration("stale_view_epoch: 计划与会话不匹配")
        from deeparche.product.orch.session_branch import (
            abort_branch_plan,
        )
        try:
            ctx = self._branch_context()
            service = SessionBranchService(ctx)
            result = service.commit_revert(plan)
        except BranchPlanStale as exc:
            abort_branch_plan(plan)
            raise StaleGeneration(f"stale_view_epoch: {exc}") from exc
        except Exception as exc:                          # noqa: BLE001
            abort_branch_plan(plan)
            raise _branch_api_error(exc) from exc
        self.sync_from_context(ctx)
        return result

    def revert_undo(self, attachment_id: str,
                    steps: int | str = 1) -> UndoResult:
        """API：撤销已有回退；空栈 no-op / performed=False。"""
        from deeparche.product.orch.session_branch import (
            SessionBranchService,
        )

        self._require_attachment(attachment_id, write=True)
        self._ensure_branch_idle()
        ctx = self._branch_context()
        service = SessionBranchService(ctx)
        try:
            result = service.undo_revert(service.session_ref, steps)
        except Exception as exc:                          # noqa: BLE001
            raise _branch_api_error(exc) from exc
        self.sync_from_context(ctx)
        return result

    def branch_info(self, attachment_id: str) -> BranchInfo:
        """API：当前会话的分支/成本/回退栈只读信息。"""
        from deeparche.product.orch.session_branch import (
            SessionBranchService,
        )

        self._require_attachment(attachment_id)
        ctx = self._branch_context()
        service = SessionBranchService(ctx)
        try:
            return service.branch_info(service.session_ref)
        except Exception as exc:                          # noqa: BLE001
            raise _branch_api_error(exc) from exc

    def _tick_subagent_approvals(self) -> None:
        """子代理审批 tick（与 CLI `_subagent_approval_tick` 同源语义）。

        工具等待循环（BackgroundRunner.wait_one）定期调用：递归收集全部
        层待决审批 → **会话级** on_approval 回调决策 → `resolve_approval`
        回传（无待决 = 零成本空转）。回调异常/非法值按拒绝处理
        （`_make_decider` 已归一化——三值透传与 CLI 一致）。

        R5（2026-12-09）：决策方**不是**回合内 `_active_decider`（回合结束
        即清空 ⇒ 回合间子代理待批永久挂起——旧缺陷）。单源：
        `_session_decider`（`_make_decider` 在回合/构造默认回调处写回；
        回合结束不清空）> 回合内 decider（回合内 tick 最快路径）> 构造
        `on_approval`（惰性适配一次）。**无任何决策方 ⇒ 显式拒绝**（全部待批
        deny + 内部事件可见）——不静默挂起（验收 A3）。
        """
        mgr = self._subagent_mgr
        if mgr is None:
            return
        from deeparche.product.orch.approval_pending import run_pending_tick
        decider = self._session_decider or self._active_decider
        if decider is None:
            default_cb = getattr(self, "on_approval", None)
            if default_cb is not None:
                decider = self._make_decider(default_cb)
                self._session_decider = decider
        if decider is None:
            # 无决策方：显式拒绝（安全默认；不静默挂起）。
            # 可见性经 `internal_events`（回合边界统一落盘/展示——与审批
            # 结果同通道），不是 print（服务面无 stdout 约定）。
            try:
                pending = mgr.collect_pending_approvals()
            except Exception:                          # noqa: BLE001
                return
            if not pending:
                self._notify_subagent_running(mgr)
                return
            from deeparche.product.orch.internal_events import queue
            queue("approval",
                  "子代理审批无决策方（on_approval 未接线/无回合回调）"
                  "——已按拒绝收口")
            for amgr, aid, _aev, _source in pending:
                try:
                    amgr.resolve_approval(aid, "deny")
                except Exception:                      # noqa: BLE001
                    pass
            self._notify_subagent_running(mgr)
            return
        from deeparche.product.orch.approval_identity import set_source
        run_pending_tick(
            mgr,
            # 来源标签（"第 N 个 agent…"）随本条同步回调透传——展示层把它当
            # `source`（A3：子代理审批 source 可见；不是审批身份）。
            decide=lambda aev, _source: (
                set_source(_source), decider(aev))[1],
            resolve=lambda amgr, aid, decision:
                amgr.resolve_approval(aid, decision),
        )
        self._notify_subagent_running(mgr)

    def _notify_subagent_running(self, mgr: Any) -> None:
        """旧 CLI `runner.tick` 的 `⟳ 子代理运行中` 提示（R5b 恢复）。

        只在**既有**审批 tick 内调用（同一 `background_runner.tick` 0.1s
        轮询——不新增第二 tick/manager 扫描源）；10s 节流；无活跃子代理
        不输出；展示经交互面注入的 `notice` 即时回调（回合等待中与回合
        间边界 tick 均可见）。未接线（服务面/无头）⇒ 静默——不在
        service 层 print。文案与旧 CLI 一致（`id（type）` 列表）。
        """
        notice = getattr(self, "_status_notice", None)
        if not callable(notice):
            return
        now = time.monotonic()
        if now - float(getattr(self, "_status_at", 0.0) or 0.0) < (
                _SUBAGENT_STATUS_INTERVAL_S):
            return
        # 旧 CLI 同序：窗口到点先记时（无活跃时也把扫描频率限制在 10s
        # 一次——等待循环 0.1s tick 不得每拍 list_active）。
        self._status_at = now
        try:
            active = mgr.list_active()
        except Exception:                              # noqa: BLE001
            return
        if not active:
            return
        desc = ", ".join(
            f"{a.get('subagent_id', '?')}（{a.get('type', '?')}）"
            for a in active)
        try:
            notice(f"  ⟳ 子代理运行中: {desc}", "dim")
        except Exception:                              # noqa: BLE001
            pass


class CommandRuntime:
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

    def _queue_command(self, payload: dict) -> bool:
        """命令 handler（既有命令桥 `execute_command`——注册表分发）。"""
        return self._execute_command_internal(payload["text"],
                                             **(payload.get("ctx_kwargs") or {}))

    def _queue_confirm(self, payload: dict) -> str:
        """确认 handler（既有 decider/回调——三值原样回传）。"""
        decider = payload.get("decider")
        if decider is None:
            return "deny"              # 无决策器 = 安全拒绝（可见）
        return decider(payload["event"])

    def _queue_cancel(self, payload: dict) -> bool:
        """取消 handler（既有取消回路——`loop.cancel`）。"""
        self.cancel()
        return True

    def command_context(self, *, emit: Callable[[str, str], Any] | None = None,
                        confirm: Callable[[str], bool] | None = None,
                        select: Callable[[str, Any], Any] | None = None,
                        render_history: Callable[[list[dict]], Any] | None = None,
                        **overrides: Any) -> Any:
        """构造命令上下文（前端回调注入——官方桥接工厂单源）。"""
        from deeparche.product.api.commands import command_context_from
        # messages_log/args 为展示特有字段——基参不含（避免 multiple values）
        overrides.setdefault("messages_log", self._messages)
        overrides.setdefault("args", self.args)
        # 会话写租约归属：每次命令上下文从活根运行实例注入同一 root owner。
        overrides.setdefault("writer_owner", self._writer_owner())
        # 供应商注册表/活动 spec（/provider /model /agent 切换数据源——
        # 与 CLI overrides 同构；此前未传 → ctx.providers 恒空 → 枚举空/NoneType）
        overrides.setdefault("providers", dict(self._providers or {}))
        overrides.setdefault("active_spec",
                            (self._providers or {}).get(self._active_provider))
        # 活动供应商/模型注入（2026-09-30）：`/approval mode reviewer` 等"未配则继承
        # 当前对话供应商"的语义**依赖 ctx.provider**——此前未传 → 判为空 →
        # 误报"provider 未解析"并拒落盘（用户实测踩到）。单一来源 = 运行时活动值。
        overrides.setdefault("provider", str(self._active_provider or ""))
        overrides.setdefault("model", str(getattr(self, "_active_model", "") or ""))
        # 2026-10-20（装配链审计 D）：**配置面**也必须注入——此前只注入
        # providers/active_spec ⇒ 服务面 `/model` 在 `resolve_model_config` 里读到
        # 空 `[models.*]`（模型级参数全不生效）、`cost_presets` 为 None（定价走
        # 默认）、`media_exts` 缺失（媒体门控少扩展集）。
        overrides.setdefault("toml_config", self._toml_config)
        overrides.setdefault("cost_presets", self._cost_presets)
        overrides.setdefault("media_exts", self._media_exts)
        # 命令展示可见性（只作用于历史/重放视图；live 输出始终显示）。
        overrides.setdefault(
            "command_visibility", getattr(self, "_command_visibility", None))
        # 展示开关（/cost-display /verbose）：命令上下文每次新建 ⇒ 会话内
        # 可变状态由运行时持有；命令后 `sync_from_context` 回写（CLI 读取
        # `CommandOutcome.cost_display/verbose` 做打印门控）。
        overrides.setdefault(
            "cost_display", bool(getattr(self, "_cost_display", True)))
        _args_obj = getattr(self, "args", None)
        overrides.setdefault(
            "verbose",
            bool(getattr(self, "_verbose",
                         getattr(_args_obj, "verbose", False))))
        # F0（PLAN-000422 T1）：thinking 显式契约注入——此前未注入 ⇒ ctx 默认
        # None，/config 回落模型配置、/thinking 无参从列表首档开始，与实际
        # adapter 不同源。真源 = live adapter.thinking（cmd_thinking 写入点）；
        # adapter 不可用才回退 args，再回退 CommandContext 默认。
        _live = live_thinking_state(getattr(self, "components", None))
        if _live is not None:
            overrides.setdefault("thinking", _live[0])
            overrides.setdefault("thinking_effort", _live[1] or None)
        else:
            overrides.setdefault(
                "thinking", bool(getattr(_args_obj, "thinking", True)))
            overrides.setdefault(
                "thinking_effort",
                getattr(_args_obj, "thinking_effort", None) or None)
        # OUT-000312：/agent 预设目录与发现根同源（CLI/API/命令面一致）
        from deeparche.product.orch.config_compose import (
            resolve_agent_directory_settings,
        )
        _agent_settings = resolve_agent_directory_settings(self._toml_config)
        overrides.setdefault("agents_dirs", list(_agent_settings.values))
        overrides.setdefault(
            "agents_include_defaults", _agent_settings.include_defaults)
        # 工作区切换钩子（2026-10-15 语义升级——重装配 + 新会话）：`/cd`、
        # `/workspace use` 据此生效（序列单源 = `product/orch/reload.py`）；
        # 无此钩子的面 ⇒ **可见拒绝**（不静默 no-op）。
        overrides.setdefault("reload_workspace", self.reload_workspace)
        # 运行期切换沙箱（2026-10-02 `/sandbox`）——补齐**镜像缺陷**：此前服务面/
        # 飞书未注入 ⇒ `/sandbox mode <模式>` 三面全失效（CLI 侧另有"注错对象"缺陷）
        overrides.setdefault("rebind_sandbox", self.rebind_sandbox)
        # OUT-000240 C2：status 的 requested/effective/来源真源（服务面槽）。
        # getattr 带默认：裸替身（测试）/装配前状态不得因缺字段崩命令面。
        _sandbox = getattr(self, "sandbox", None)
        overrides.setdefault("sandbox_mode",
                             str(getattr(self, "sandbox_mode", "") or ""))
        overrides.setdefault("sandbox_runner", _sandbox)
        overrides.setdefault(
            "sandbox_effective",
            type(_sandbox).__name__ if _sandbox is not None else "")
        overrides.setdefault("sandbox_source",
                             str(getattr(self, "_sandbox_source", "") or ""))
        ctx = command_context_from(
            self.assembly, session_mgr=self.session_mgr,
            emit=emit, confirm=confirm, select=select,
            render_history=render_history, **overrides)
        # F3（PLAN-000422 T3）：`/cd` / `/workspace use` 会重装配并换 session
        # （generation 递增）；旧 ctx 的 Context/journal 已随旧会话收口。命令
        # 审计在 handler 之后必须写入**新当前 session**，但**不复用/不原地修改**
        # 旧 CommandContext（旧 title 异步线程仍持有旧 Context/session_id）。
        # 该解析器只在 generation 变化（=重装配）时返回新建上下文；其他命令
        # 返回 None（继续用原 ctx）。
        from deeparche.product.orch.actions.base import CommandContext
        if isinstance(ctx, CommandContext):
            ctx._resolve_command_context = (
                lambda: self._command_context_after_rebuild(ctx))
        return ctx

    def _command_context_after_rebuild(self, old_ctx: Any) -> Any | None:
        """重装配换 session 后为命令审计新建 CommandContext（旧 ctx 不变）。

        仅 generation 变化（`reload_workspace` 成功提交）时生效：为新的当前
        session 重新走官方 `command_context()` 桥接，并沿用原展示回调（emit/
        confirm/select/render_history）。返回 None = 未换会话，继续用原 ctx。
        """
        generation = getattr(old_ctx, "_runtime_generation", None)
        if generation is None or int(generation) == int(self._generation):
            return None
        new_ctx = self.command_context(
            emit=getattr(old_ctx, "emit", None),
            confirm=getattr(old_ctx, "_confirm_impl", None),
            select=getattr(old_ctx, "select", None),
            render_history=getattr(old_ctx, "render_history", None),
        )
        new_ctx._runtime_generation = int(self._generation)
        return new_ctx

    def execute_command(self, attachment_id: str, text: str, *,
                        ctx: Any = None, **ctx_kwargs: Any) -> bool:
        """公共展示命令：必须通过 controller attachment/lease。"""
        self._require_attachment(attachment_id, write=True)
        return self._execute_command_internal(text, ctx=ctx, **ctx_kwargs)

    def _execute_command_internal(self, text: str, *, ctx: Any = None,
                                  **ctx_kwargs: Any) -> bool:
        """内部/CLI 命令执行（不暴露为公共展示契约）。"""
        self._last_command_cancelled = False
        spec = self._command_registry().find_command(text)
        if spec is None:
            return False
        if ctx is None:
            ctx = self.command_context(**ctx_kwargs)
        # generation guard：/cd 重装配后旧 ctx 不得回写新 components。
        ctx._runtime_generation = int(self._generation)
        from deeparche.product.api.commands import dispatch_command
        try:
            result = dispatch_command(ctx, spec, text,
                                      after_sync=self.sync_from_context)
        finally:
            # PLAN-000417 T1/T2：命令边界后的**唯一**队列所有权同步点。
            # 命令改变了 session_ref（成功切换）⇒ 旧队列 close + 新会话
            # 新空队列；取消/失败（session_ref 未变）⇒ 旧队列保持。
            self._last_command_cancelled = bool(
                getattr(ctx, "cancelled", False))
            self._sync_input_queue_owner()
        return bool(getattr(result, "ok", False))

    def command_candidates(self, attachment_id: str, text: str,
                           cursor: int | None = None) -> dict:
        """只读 `/` 命令名与参数候选（grammar resolver 单源）。

        返回稳定形状：

            {"mode": "command" | "args" | "",
             "command": "/model", "position": 0, "prefix": "gp",
             "candidates": [{"value", "label", "detail", "active"?}],
             "unknown_command": False}

        - 命令名候选来自运行时命令注册表（不含 CLI 展示层专属命令——
          它们不在注册表）；
        - 参数候选由 `CommandDef.grammar` 声明，经
          `command_completion.resolve_completion` 解析（与 CLI 同一 resolver）；
        - 候选的 `active` 是可选语义字段：仅当前生效候选输出
          `"active": true`；未命中/无 active 数据时省略该键（不输出
          `active: false`，不改变 value/label/detail 与顺序）；
        - 只读：不写盘、不改状态；未知命令 `unknown_command=True` 但不抛错。
        """
        self._require_attachment(attachment_id)
        raw = str(text or "")
        if cursor is None:
            cursor_at = len(raw)
        else:
            cursor_at = max(0, min(int(cursor), len(raw)))
        if "\n" in raw:
            line_end = raw.index("\n")
            raw = raw[:line_end]
            cursor_at = min(cursor_at, line_end)
        if not raw[:cursor_at].lstrip().startswith("/"):
            return self._candidate_result("", "", None, "", [], False)
        from deeparche.core.command_grammar import quote_token
        from deeparche.product.orch.command_completion import resolve_completion
        from deeparche.product.orch.completion_view import CompletionView
        registry = self._command_registry()
        result = resolve_completion(
            raw, cursor_at, registry,
            CompletionView(data_for=self._candidate_arg_data,
                           context=self._completion_context()))
        active_values = set(result.active)
        candidates = []
        for value, label, footer in result.rows:
            row = {"value": quote_token(str(value)), "label": str(label),
                   "detail": str(footer or "")}
            if value in active_values:
                row["active"] = True
            candidates.append(row)
        return self._candidate_result(
            result.mode, result.command, result.position, result.prefix,
            candidates, result.unknown_command,
            token_start=result.token_start, token_end=result.token_end,
            raw_prefix=result.raw_prefix)

    @staticmethod
    def _candidate_result(mode: str, command: str, position: int | None,
                          prefix: str, candidates: list[dict],
                          unknown_command: bool, *, token_start: int = 0,
                          token_end: int = 0, raw_prefix: str = "") -> dict:
        return {"mode": mode, "command": command, "position": position,
                "prefix": prefix, "candidates": candidates,
                "unknown_command": bool(unknown_command),
                "token_start": token_start, "token_end": token_end,
                "raw_prefix": raw_prefix}

    def _completion_context(self) -> Any:
        """补全 provider 的只读上下文（产品 API 层构造；core 不感知）。"""
        from deeparche.product.orch.completion_view import CompletionContext
        return CompletionContext(state=_CompletionState(self))

    @staticmethod
    def _safe_candidates(fn: Any) -> list:
        try:
            return list(fn() or [])
        except Exception:                                     # noqa: BLE001
            return []

    @staticmethod
    def _subcommand_token(text: str, command: str) -> str:
        tokens = str(text or "").lstrip().split()
        if len(tokens) >= 2 and tokens[0].lower() == command:
            return tokens[1].lower()
        return ""

    def event_targets(self, limit: int = 100,
                      before_seq: int | None = None) -> dict:
        """当前会话可见 user turn target 分页（fork/revert event 单源）。

        - 完整事件时间线（不是 `context.events` 当前窗口），经 journal 索引读取
          控制事件与候选页 + 未落盘尾部；首查不调用 `_full_events`；
        - 可见性/安全过滤复用 `TimelineVisibility`/`TimelineIndex` 单源；
        - `limit` 必须为 1..500 的正整数（默认 100）；`limit<=0`/超大/非法
          fail-visible（ValueError）；`before_seq` 为更旧一页的 seq 游标；
        - 返回 `{"rows": [(event_id, label, footer)], "has_more": bool,
          "next_before_seq": int|None}`。
        """
        from deeparche.product.orch.completion_view import (
            visible_event_page, visible_event_page_indexed,
        )
        context = getattr(self, "context", None)
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        live_tail_events = (getattr(context, "events", ()) or ()
                            if context is not None else ())
        if journal is not None and callable(
                getattr(journal, "iter_events", None)):
            return visible_event_page_indexed(
                journal, tail_source_events=live_tail_events,
                limit=limit, before_seq=before_seq)
        return visible_event_page(
            live_tail_events, limit=limit, before_seq=before_seq)

    def _candidate_event_target_rows(self) -> list:
        """fork/revert event 候选的完整 rows（显式分页循环 + 只读缓存）。

        首查/每页走 `event_targets` 索引分页（每页不超过公共上限 500），
        不调用 `_full_events`；缓存只保存拼接后的最终 rows，避免每次按键
        重读。失效键 = 当前 session id + context 身份 + journal 身份 +
        `context.event_version`（长度 + 末事件 ID）：同一版本直接复用；
        新事件版本、会话切换、context 替换 ⇒ key 变化后重建。缓存不写盘，
        不是第二真源；每页结果与 `event_targets` 公共分页等价。
        """
        from deeparche.core.event_window import EVENT_TARGETS_MAX_LIMIT
        context = getattr(self, "context", None)
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        key = (str(self.session_id or ""), context, journal,
               getattr(context, "event_version", None))
        cached = getattr(self, "_event_target_candidates_cache", None)
        if cached is not None and cached[0] == key:
            return list(cached[1])
        pages: list[list[tuple[str, str, str]]] = []
        before_seq: int | None = None
        while True:
            page = self.event_targets(
                limit=EVENT_TARGETS_MAX_LIMIT, before_seq=before_seq)
            pages.append(list(page.get("rows") or []))
            if not page.get("has_more"):
                break
            before_seq = page.get("next_before_seq")
            if before_seq is None:
                raise ValueError(
                    "event_targets has_more=True 但 next_before_seq 为空")
        rows = [row for chunk in reversed(pages) for row in chunk]
        self._event_target_candidates_cache = (key, rows)
        return list(rows)

    def _candidate_sessions(self) -> list:
        """`/sessions` 候选数据（1.0s TTL；只服务候选面）。

        候选按键级高频读取会话目录；1.0s 内复用同一结果（与旧 CLI 本地
        补全 TTL 同值），过期或 session_mgr/work_dir 变化后重读。
        读取异常不写入缓存（下次调用实时重试），错误由候选面的
        `_safe_candidates` 转空候选——候选不阻断输入；
        `ProductRuntime.sessions()` 公共语义不变。
        """
        owner = (getattr(self, "session_mgr", None),
                 str(getattr(self, "work_dir", "") or ""))
        now = time.monotonic()
        cached = getattr(self, "_sessions_candidates_cache", None)
        if (cached is not None and cached[0] == owner
                and now - cached[1] < _CANDIDATE_SESSIONS_TTL_S):
            return list(cached[2])
        sessions = list(self.sessions() or [])
        self._sessions_candidates_cache = (owner, now, sessions)
        return list(sessions)

    def _candidate_arg_data(self, source: str, text: str) -> dict:
        """按候选源注入**仅需的**数据（与 CLI 补全器数据面同源）。"""
        from types import SimpleNamespace
        from deeparche.product.orch.command_args import STATIC_ARGS
        registry = self._command_registry()
        if source in STATIC_ARGS:
            return {}
        if source == "sessions":
            return {"sessions": self._safe_candidates(
                self._candidate_sessions)}
        if source in ("models", "providers"):
            return {"providers": dict(getattr(self, "_providers", {}) or {}),
                    "toml_config": getattr(self, "_toml_config", {}) or {},
                    "active_provider": str(
                        getattr(self, "_active_provider", "") or "")}
        if source == "agents":
            # DEC-000138：候选面 live discovery（当前 work_dir + 当前会话
            # [agents] 配置快照）；不读 self.presets/caps、不 refresh、不写盘。
            from deeparche.product.orch.agents import discover_agent_options
            return {"agents": discover_agent_options(
                str(self.work_dir),
                getattr(self, "_toml_config", {}) or {})}
        if source == "thinking_args":
            from deeparche.product.orch.actions.helpers import (
                _current_model_efforts,
            )
            view = SimpleNamespace(
                components=self.components,
                model=str(getattr(self, "_active_model", "") or ""),
                toml_config=getattr(self, "_toml_config", {}) or {},
                active_spec=(getattr(self, "_providers", {}) or {}).get(
                    getattr(self, "_active_provider", "")),
            )
            return {"efforts": list(_current_model_efforts(view))}
        if source in ("checkpoints", "checkpoint_labels", "revert_undo"):
            return {"checkpoint": dict(
                getattr(getattr(self, "session", None), "checkpoint", {})
                or {})}
        if source == "event_ids":
            return {"event_ids": self._safe_candidates(
                self._candidate_event_target_rows)}
        if source == "mcp_servers":
            mcp = getattr(self.components, "mcp_manager", None)
            return {"mcp_servers": self._safe_candidates(mcp.list_servers)
                    if mcp is not None else []}
        if source == "subagent_roster":
            # 唯一读取：当前运行时根装配的产品 backend（与工具/命令共用
            # 同一实例）只读 roster_entries(self.session_id)（mkdir=False/
            # 不物化/不写盘；异常降级空候选不阻断输入）。
            mgr = getattr(self, "_subagent_mgr", None)
            backend = (getattr(mgr, "_product_subagent_backend", None)
                       if mgr is not None else None)
            if backend is None:
                return {"subagent_roster": []}
            return {"subagent_roster": self._safe_candidates(
                lambda: backend.roster_entries(self.session_id))}
        if source == "workspaces":
            from deeparche.product.orch.workspaces import entries_for
            return {"workspaces": self._safe_candidates(
                lambda: entries_for(self.work_dir))}
        if source == "command_names":
            return {"command_names": [
                (name, str(getattr(registry.find_command(name), "help", "") or ""))
                for name in sorted(registry.command_names())]}
        if source == "approval_ids":
            from deeparche.product.orch.approval_api import FileApprovalBus
            rows = self._safe_candidates(
                lambda: FileApprovalBus(self.work_dir).list_pending(
                    session_id=self.session_id, ensure=False))
            return {"approval_ids": [
                {"id": r.request_id, "tool": r.tool_name,
                 "requester": r.requester} for r in rows]}
        if source == "skill_names":
            mgr = getattr(self, "skill_manager", None)
            rows = self._safe_candidates(mgr.list_skills) if mgr is not None else []
            return {"skill_names": [
                (str(getattr(s, "name", "") or ""),
                 str(getattr(s, "description", "") or "")) for s in rows]}
        if source == "todo_ids":
            from deeparche.builtin.todo_tool import todo_snapshot
            return {"todo_items": self._safe_candidates(
                lambda: todo_snapshot(registry))}
        if source in ("feishu_arg1", "feishu_arg2"):
            tools = (getattr(self, "_toml_config", {}) or {}).get("tools") or {}
            feishu = tools.get("feishu_notify") or {}
            targets = feishu.get("targets") or {}
            return {"feishu_subcommand": self._subcommand_token(
                        text, "/feishu"),
                    "feishu_target_names": [
                        str(name) for name, table in targets.items()
                        if isinstance(table, dict)
                        and table.get("enabled", True) is not False]}
        if source == "feishu_targets":
            tools = (getattr(self, "_toml_config", {}) or {}).get("tools") or {}
            targets = ((tools.get("feishu_notify") or {}).get("targets") or {})
            return {"feishu_target_names": [
                str(name) for name, table in targets.items()
                if isinstance(table, dict) and table.get("enabled", True) is not False]}
        if source == "feishu_kinds":
            return {}
        if source == "persistent_ids":
            context = getattr(self.components, "context", None)
            try:
                rows = (context.list_persistent()
                        if context is not None else [])
            except Exception:                                  # noqa: BLE001
                rows = []
            return {"persistent_ids": rows}
        if source == "cleanup_ops":
            context = getattr(self.components, "context", None)
            try:
                status = (context.cleanup_status()
                          if context is not None else {})
                active = status.get("active", []) if isinstance(status, dict) else []
            except Exception:                                  # noqa: BLE001
                active = []
            return {"cleanup_ops": [
                str(op.get("op_id")) for op in active
                if isinstance(op, dict) and op.get("op_id")]}
        if source in ("config_keys", "config_sections", "config_backups"):
            from deeparche.product.orch.command_args import config_completion_kind
            from deeparche.product.orch.config_manager import (
                CONFIG_BACKUPS_MAX_LIMIT,
            )
            kind = config_completion_kind(text, registry)
            try:
                backup_rows: list[dict] = []
                cursor: str | None = None
                while True:
                    page = self.config_backups(
                        target=kind, limit=CONFIG_BACKUPS_MAX_LIMIT,
                        cursor=cursor)
                    backup_rows.extend(page.get("items") or ())
                    if not page.get("has_more"):
                        break
                    cursor = page.get("next_cursor")
                    if not cursor:
                        raise ValueError(
                            "config backups page has_more 但缺少 next_cursor")
                data = {
                    "config_keys": self.config_keys(target=kind),
                    "config_sections": self.config_sections(target=kind),
                    "config_backups": backup_rows,
                }
            except Exception:                                  # noqa: BLE001
                data = {}
            return {source: data.get(source, [])}
        if source == "reload_sources":
            return {}
        return {}


class CostRuntime:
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

    @property
    def cost_tracker(self) -> Any:
        return self.components.cost_tracker

    def cost_summary(self, context_window: int | None = None) -> str:
        """成本摘要（**多行**——[本轮]/[上下文]/[累计]；展示层可逐行打印）。"""
        return self.cost_tracker.format_summary(context_window=context_window)

    def cost_full(self, context_window: int | None = None) -> str:
        """成本报告（完整——/cost 语义）。"""
        return self.cost_tracker.format_full(context_window=context_window)

    def _full_events(self) -> list:
        """完整事件源（EventJournal 全量 + 未落盘尾部；窗口外历史不丢）。

        - 有 EventJournal（resume/回合挂载）⇒ 全量 `iter_events` + 内存中
          尚未落盘的尾部事件；
        - 无 journal（纯内存/测试）⇒ 当前 Context 事件集；
        - fork 是物理复制/前缀快照：事件日志内的 prefix 事件属于当前会话，
          不得按 `forked_at_seq` 过滤（它只是 lineage 坐标，不是归属边界）。

        本方法是成本报告与 fork/revert event target 的**同一**完整时间线源；
        `context.events` 在压缩后只是当前窗口，不能作为唯一事件源。
        """
        context = getattr(self, "context", None)
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        raw: list[dict] = []
        if journal is not None and callable(getattr(journal, "iter_events", None)):
            raw = list(journal.iter_events())
            last_seq = max((int(ev.get("seq") or 0) for ev in raw), default=0)
            for ev in (getattr(context, "events", ()) or ()):
                seq = int(getattr(ev, "seq", 0) or 0)
                if seq > last_seq:
                    raw.append(ev.to_dict() if hasattr(ev, "to_dict") else ev)
        elif context is not None:
            raw = [ev.to_dict() if hasattr(ev, "to_dict") else ev
                   for ev in (getattr(context, "events", ()) or ())]
        return raw

    def _full_cost_events(self) -> list:
        """成本报告的完整事件源（与 `_full_events` 同一时间线口径）。

        会计口径 = 完整会话实际 API 花费——revert/reset 只改模型/展示视图，
        不抹除已发生成本（与 CostTracker 同口径）。
        """
        return self._full_events()

    _COST_EVENT_SCAN_PAGE = 256

    def _cost_extra_entries(self) -> list:
        from deeparche.llm.pricing import model_call_cost_entries

        tracker = getattr(self, "cost_tracker", None)
        extra = list(getattr(tracker, "keepalive_entries", ())
                     if tracker else ())
        mgr = getattr(self, "_subagent_mgr", None)
        if mgr is not None:
            # 成本独立记账（DEC-000130）：child entries 由名单 + 子会话
            # cost_data 派生（owner=subagent:<id>），不读旧父事件摘要。
            from deeparche.product.orch.cost_view import subagent_cost_entries
            backend = getattr(mgr, "_product_subagent_backend", None)
            if backend is None and callable(
                    getattr(mgr, "roster_entries", None)):
                backend = mgr
            entries: list = []
            if backend is not None:
                try:
                    entries = list(backend.roster_entries(
                        str(getattr(self, "session_id", "") or "")) or [])
                except Exception:                           # noqa: BLE001
                    entries = []
            if entries:
                extra.extend(subagent_cost_entries(
                    getattr(self, "session_mgr", None), entries))
        svc = (getattr(self, "_model_calls", None)
               or getattr(getattr(self, "assembly", None),
                          "model_calls", None))
        if svc is not None and callable(getattr(svc, "cost_lines", None)):
            extra.extend(model_call_cost_entries(svc.cost_lines()))
        return extra

    def _present_turn_cost_texts(self, tracker: Any) -> dict[str, str]:
        from deeparche.product.orch.cost_presenter import (
            event_turn_elapsed,
            event_window_meta,
            present_turn_cost_rows,
        )

        context = getattr(self, "context", None)
        records = (context.usage_records()
                   if context is not None
                   and callable(getattr(context, "usage_records", None))
                   else {})
        components = getattr(self, "components", None)
        compaction = getattr(components, "compaction", None)
        win = getattr(compaction, "max_tokens", None)
        loop = getattr(self, "loop", None)
        capabilities = getattr(loop, "capabilities", None) or {}
        multimodal = bool(capabilities.get("modalities"))
        return present_turn_cost_rows(
            tracker,
            visible_event_ids=[],
            records=records,
            context_window=win,
            multimodal=multimodal,
            event_meta=event_window_meta(context),
            event_elapsed=event_turn_elapsed(context),
            restrict_to_visible=False,
        )

    def cost_report(self, *, include_turn_rows: bool = False,
                    verify: bool = False) -> CostReportInfo:
        from deeparche.llm.pricing import (
            SessionCostReport,
            TurnCost,
        )
        from deeparche.product.api import cost_dto

        if not isinstance(include_turn_rows, bool) or not isinstance(
                verify, bool):
            raise ValueError("include_turn_rows/verify 必须是 bool")
        tracker = getattr(self, "cost_tracker", None)
        cached_turns = [t for t in
                        (getattr(tracker, "structured_turns", ()) or ())
                        if isinstance(t, TurnCost)]
        ledger_diags = cost_dto.ledger_diagnostics(
            tracker, getattr(self, "context", None))
        extra = self._cost_extra_entries()
        session_id = str(getattr(self, "session_id", "") or "")
        diagnostics: list[dict] = list(ledger_diags)
        mismatch = False
        if verify:
            events = self._full_cost_events()
            event_report = SessionCostReport.from_events(events, owner="main")
            cached_report = SessionCostReport.from_turn_costs(cached_turns)
            _ev_totals = {u: m.amount for u, m in
                          event_report.totals_by_unit.items()}
            _ca_totals = {u: m.amount for u, m in
                          cached_report.totals_by_unit.items()}
            _same = (
                len(event_report.turn_costs) == len(cached_turns)
                and _ev_totals == _ca_totals
                and len(event_report.entries) == len(cached_report.entries)
                and event_report.unpriced_usage ==
                cached_report.unpriced_usage)
            if not _same:
                mismatch = True
                diagnostics.append({
                    "kind": "cost_data_mismatch",
                    "message": "cost_data 与完整事件投影不一致——以事件为准",
                    "event_totals": {u: format(a, "f")
                                     for u, a in _ev_totals.items()},
                    "cost_data_totals": {u: format(a, "f")
                                         for u, a in _ca_totals.items()},
                    "event_entries": len(event_report.entries),
                    "cost_data_entries": len(cached_report.entries),
                    "event_turns": len(event_report.turn_costs),
                    "cost_data_turns": len(cached_turns),
                })
            selected = event_report.turn_costs
            report = SessionCostReport.from_turn_costs(
                selected, extra_entries=extra)
            source = "events"
            verified = True
        else:
            report = SessionCostReport.from_turn_costs(
                cached_turns, extra_entries=extra)
            source = "derived"
            verified = False
        turn_texts = (self._present_turn_cost_texts(tracker)
                      if include_turn_rows else {})
        return cost_dto.report_from_session_report(
            report,
            session_id=session_id,
            source=source,
            verified=verified,
            extra_diagnostics=tuple(diagnostics),
            partial_extra=bool(diagnostics) or mismatch,
            include_turn_rows=include_turn_rows,
            turn_texts=turn_texts,
            turns_for_rows=list(report.turn_costs),
        )

    def cost_turns(self, limit: int = 50, before_turn_id: str | None = None,
                   owner: str = "main",
                   ) -> PageResult[TurnCostInfo, CostPageMeta]:
        from deeparche.llm.pricing import TurnCost
        from deeparche.product.api import cost_dto
        from deeparche.product.api.display import TurnCostInfo
        from deeparche.product.harness.page import (
            CostPageMeta, PageCursor, PageResult)
        from deeparche.product.orch.cost_presenter import (
            present_turn_cost_info,
        )

        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError(f"非法 turn limit={limit!r}")
        if before_turn_id is not None and not isinstance(before_turn_id, str):
            raise ValueError(f"非法 before_turn_id={before_turn_id!r}")
        owner = str(owner or "main")
        session_id = str(getattr(self, "session_id", "") or "")
        tracker = getattr(self, "cost_tracker", None)
        ledger_diags = tuple(cost_dto.ledger_diagnostics(
            tracker, getattr(self, "context", None)))
        if owner == "main":
            turns = [t for t in
                     (getattr(tracker, "structured_turns", ()) or ())
                     if isinstance(t, TurnCost)]
            texts = self._present_turn_cost_texts(tracker)
            return cost_dto.turns_page_from_turn_costs(
                turns,
                session_id=session_id,
                owner=owner,
                limit=limit,
                before_turn_id=before_turn_id,
                texts=texts,
                diagnostics=ledger_diags,
            )
        extra = [e for e in self._cost_extra_entries()
                 if str(getattr(e, "owner", "") or "main") == owner]
        groups: dict[str, list] = {}
        order: list[str] = []
        for entry in extra:
            tid = str(getattr(entry, "turn_id", "") or "")
            eid = str(getattr(entry, "event_id", "") or "")
            eid_entry = str(getattr(entry, "entry_id", "") or "")
            key = tid or eid or eid_entry
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(entry)
        rows: list[TurnCostInfo] = []
        for key in order:
            entries = groups[key]
            from deeparche.core.types import Usage
            agg = Usage()
            totals: dict[str, str] = {}
            for entry in entries:
                agg.add(entry.usage)
                if getattr(entry, "total", None) is not None and \
                        entry.total.amount is not None:
                    unit = str(entry.total.unit or "")
                    from decimal import Decimal
                    cur = Decimal(totals.get(unit, "0"))
                    totals[unit] = format(cur + entry.total.amount, "f")
            bound_event = next(
                (str(e.event_id) for e in entries if e.event_id), "") or None
            step_ids = []
            for entry in entries:
                e_event = str(getattr(entry, "event_id", "") or "")
                s_idx = getattr(entry, "step_index", None)
                if e_event and s_idx is not None:
                    step_ids.append(f"{e_event}:{s_idx}")
                elif getattr(entry, "entry_id", None):
                    step_ids.append(str(entry.entry_id))
            info = TurnCostInfo(
                turn_id=key,
                event_id=bound_event,
                owner=owner,
                usage=cost_dto.usage_info(agg),
                step_ids=tuple(step_ids),
                totals_by_unit=totals,
                unpriced=any(not bool(getattr(e, "priced", False))
                             for e in entries),
                text="",
            )
            from dataclasses import replace
            rows.append(replace(info, text=present_turn_cost_info(info)))
        if before_turn_id is not None:
            idx = next((i for i, row in enumerate(rows)
                        if row.turn_id == before_turn_id), None)
            if idx is None:
                return PageResult(
                    items=(),
                    page=CostPageMeta(
                        kind="entity", has_more=False, next_cursor=None,
                        schema=None, session_id=session_id, owner=owner,
                        source="derived",
                        diagnostics=ledger_diags + ({
                            "kind": "before_turn_id_unknown",
                            "before_turn_id": before_turn_id,
                            "message": "分页游标不在当前 owner 账本中——返回空页",
                        },),
                        partial=None,
                    ),
                )
            candidates = rows[:idx]
        else:
            candidates = rows
        start = max(0, len(candidates) - limit)
        page_rows = tuple(candidates[start:])
        has_more = start > 0
        next_before = (page_rows[0].turn_id
                       if has_more and page_rows else None)
        next_cursor = (
            PageCursor(kind="keyset", value=str(next_before),
                       direction="backward")
            if has_more and next_before else None)
        return PageResult(
            items=page_rows,
            page=CostPageMeta(
                kind="entity",
                has_more=bool(has_more),
                next_cursor=next_cursor,
                schema=None,
                session_id=session_id,
                owner=owner,
                source="derived",
                diagnostics=ledger_diags,
                partial=None,
            ),
        )

    def _iter_cost_event_batches_backward(self, *, before_seq=None):
        relevant = ("turn", "sys_turn_meta")
        context = getattr(self, "context", None)
        ctx_events = ((getattr(context, "events", ()) or ())
                      if context is not None else ())
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        if journal is None or not callable(getattr(journal, "page_before", None)):
            batch: list[dict] = []
            seq_events = ctx_events if isinstance(ctx_events, (list, tuple)) \
                else list(ctx_events)
            for raw in reversed(seq_events):
                if not isinstance(raw, dict):
                    kind = str(getattr(raw, "kind", "") or "")
                    if kind not in relevant:
                        continue
                    seq = int(getattr(raw, "seq", 0) or 0)
                    if before_seq is not None and seq >= int(before_seq):
                        continue
                    ev = raw.to_dict() if hasattr(raw, "to_dict") else raw
                else:
                    ev = raw
                    seq = int(ev.get("seq") or 0)
                    if before_seq is not None and seq >= int(before_seq):
                        continue
                    if ev.get("kind") not in relevant:
                        continue
                if isinstance(ev, dict):
                    batch.append(ev)
                if len(batch) >= 128:
                    yield batch
                    batch = []
            if batch:
                yield batch
            return
        latest = int(journal.latest_seq() or 0)
        tail: list[dict] = []
        for raw in ctx_events:
            if not isinstance(raw, dict):
                seq = int(getattr(raw, "seq", 0) or 0)
                if seq <= latest or (before_seq is not None
                                     and seq >= int(before_seq)):
                    continue
                kind = str(getattr(raw, "kind", "") or "")
                if kind not in relevant:
                    continue
                ev = raw.to_dict() if hasattr(raw, "to_dict") else raw
            else:
                ev = raw
                seq = int(ev.get("seq") or 0)
                if seq <= latest or (before_seq is not None
                                     and seq >= int(before_seq)):
                    continue
                if ev.get("kind") not in relevant:
                    continue
            if isinstance(ev, dict):
                tail.append(ev)
        tail.sort(key=lambda e: int(e.get("seq") or 0), reverse=True)
        for i in range(0, len(tail), 128):
            yield tail[i:i + 128]
        cursor = (latest + 1 if before_seq is None
                  else min(int(before_seq), latest + 1))
        while cursor > 1:
            page = journal.page_before(cursor, self._COST_EVENT_SCAN_PAGE)
            events = list(getattr(page, "events", ()) or ())
            if not events:
                break
            batch = [ev for ev in reversed(events)
                     if isinstance(ev, dict) and
                     ev.get("kind") in relevant]
            if batch:
                yield batch
            first = int(events[0].get("seq") or 0)
            if first <= 1 or not getattr(page, "has_before", True):
                break
            cursor = first

    @staticmethod
    def _cost_event_role(event: dict) -> str:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return ""
        turn = payload.get("turn")
        if not isinstance(turn, dict):
            return ""
        return str(turn.get("role") or "")

    @staticmethod
    def _cost_event_has_usage(event: dict) -> bool:
        if event.get("kind") != "turn":
            return False
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return False
        if not isinstance(payload.get("usage"), dict):
            return False
        turn = payload.get("turn")
        return isinstance(turn, dict) and turn.get("role") == "assistant"

    def _lookup_cost_event(self, event_id: str) -> dict | None:
        context = getattr(self, "context", None)
        for raw in (getattr(context, "events", ()) or ()):
            if not isinstance(raw, dict):
                if str(getattr(raw, "event_id", "") or "") == str(event_id):
                    return raw.to_dict() if hasattr(raw, "to_dict") else raw
                continue
            ev = raw
            if isinstance(ev, dict) and str(
                    ev.get("event_id") or "") == str(event_id):
                return ev
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        if journal is not None and callable(getattr(journal, "get_event", None)):
            from deeparche.core.event_window import EventNotFoundError
            try:
                return journal.get_event(str(event_id))
            except EventNotFoundError:
                return None
        return None

    def _find_turn_meta_event(self, event_id: str) -> dict | None:
        context = getattr(self, "context", None)
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        if journal is not None and callable(
                getattr(journal, "iter_events_by_kinds", None)):
            for ev in journal.iter_events_by_kinds(("sys_turn_meta",)):
                payload = ev.get("payload") or {}
                if str(payload.get("target_event_id") or "") == str(event_id):
                    return ev
        for raw in (getattr(context, "events", ()) or ()):
            if not isinstance(raw, dict):
                if str(getattr(raw, "kind", "") or "") != "sys_turn_meta":
                    continue
                payload = getattr(raw, "payload", None)
                if hasattr(payload, "get") and str(
                        payload.get("target_event_id") or "") == str(event_id):
                    return raw.to_dict() if hasattr(raw, "to_dict") else raw
                continue
            ev = raw
            if not isinstance(ev, dict) or ev.get("kind") != "sys_turn_meta":
                continue
            payload = ev.get("payload") or {}
            if str(payload.get("target_event_id") or "") == str(event_id):
                return ev
        return None

    def _has_later_assistant_usage_before_user(self, seq: int) -> bool:
        context = getattr(self, "context", None)
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        latest = 0
        if journal is not None and callable(getattr(journal, "page_after", None)):
            latest = int(journal.latest_seq() or 0)
            cursor = int(seq)
            while cursor < latest:
                page = journal.page_after(cursor, 128)
                events = list(getattr(page, "events", ()) or ())
                if not events:
                    break
                for ev in events:
                    if ev.get("kind") != "turn":
                        continue
                    role = self._cost_event_role(ev)
                    if role == "user":
                        return False
                    if role == "assistant" and self._cost_event_has_usage(ev):
                        return True
                last_seq = int(events[-1].get("seq") or 0)
                if last_seq <= cursor:
                    break
                cursor = last_seq
                if not getattr(page, "has_after", True):
                    break
        tail: list[tuple[int, str, bool]] = []
        boundary = max(int(seq), latest)
        for raw in (getattr(context, "events", ()) or ()):
            if not isinstance(raw, dict):
                eseq = int(getattr(raw, "seq", 0) or 0)
                if eseq <= boundary:
                    continue
                kind = str(getattr(raw, "kind", "") or "")
                if kind != "turn":
                    continue
                payload = getattr(raw, "payload", None)
                if not hasattr(payload, "get"):
                    continue
                turn = payload.get("turn")
                role = str(turn.get("role") or "") if hasattr(turn, "get") else ""
                has_usage = role == "assistant" and hasattr(
                    payload.get("usage"), "get")
                tail.append((eseq, role, has_usage))
                continue
            ev = raw
            eseq = int(ev.get("seq") or 0)
            if eseq <= boundary or ev.get("kind") != "turn":
                continue
            tail.append((eseq, self._cost_event_role(ev),
                         self._cost_event_has_usage(ev)))
        tail.sort(key=lambda row: row[0])
        for _eseq, role, has_usage in tail:
            if role == "user":
                return False
            if role == "assistant" and has_usage:
                return True
        return False

    def _collect_cost_turn_events_back_to_user(self, *, before_seq: int
                                               ) -> list[dict]:
        collected: list[dict] = []
        user_seq: int | None = None
        for batch in self._iter_cost_event_batches_backward(
                before_seq=before_seq):
            collected.extend(batch)
            for ev in batch:
                if ev.get("kind") == "turn" and \
                        self._cost_event_role(ev) == "user":
                    user_seq = int(ev.get("seq") or 0)
            if user_seq is not None:
                break
        if user_seq is not None:
            collected = [ev for ev in collected
                         if int(ev.get("seq") or 0) >= user_seq]
        return collected

    def _collect_latest_cost_turn_events(self) -> list[dict]:
        collected: list[dict] = []
        user_seq: int | None = None
        for batch in self._iter_cost_event_batches_backward():
            collected.extend(batch)
            for ev in batch:
                if ev.get("kind") == "turn" and \
                        self._cost_event_role(ev) == "user":
                    user_seq = int(ev.get("seq") or 0)
            if user_seq is not None:
                break
        if user_seq is not None:
            collected = [ev for ev in collected
                         if int(ev.get("seq") or 0) >= user_seq]
        return collected

    @staticmethod
    def _dedupe_sort_events(events: list[dict]) -> list[dict]:
        seen: dict[str, dict] = {}
        for ev in events:
            key = str(ev.get("event_id") or ev.get("seq") or id(ev))
            seen[key] = ev
        return sorted(seen.values(), key=lambda e: int(e.get("seq") or 0))

    def _paged_step_view(self, *, limit: int, turn_id: str | None,
                         before_step_id: str | None, owner: str,
                         session_id: str):
        from deeparche.product.orch.cost_view import build_step_cost_view

        if turn_id is not None:
            latest = self._collect_latest_cost_turn_events()
            window: list[dict] = list(latest)
            target_id = str(turn_id)
            target_ev = self._lookup_cost_event(target_id)
            if target_ev is not None and self._cost_event_has_usage(target_ev):
                target_seq = int(target_ev.get("seq") or 0)
                if not self._has_later_assistant_usage_before_user(target_seq):
                    window.extend(self._collect_cost_turn_events_back_to_user(
                        before_seq=target_seq + 1))
                    window.append(target_ev)
                    meta = self._find_turn_meta_event(target_id)
                    if meta is not None:
                        window.append(meta)
            return build_step_cost_view(
                self._dedupe_sort_events(window), session_id=session_id,
                owner=owner, limit=limit, turn_id=turn_id,
                before_step_id=before_step_id)

        if before_step_id is None:
            collected: list[dict] = []
            view = None
            seen_user = False
            exhausted = True
            for batch in self._iter_cost_event_batches_backward():
                exhausted = False
                collected.extend(batch)
                for ev in batch:
                    if ev.get("kind") == "turn" and \
                            self._cost_event_role(ev) == "user":
                        seen_user = True
                view = build_step_cost_view(
                    self._dedupe_sort_events(collected),
                    session_id=session_id, owner=owner, limit=limit)
                if view.has_more and (view.partial is None or seen_user):
                    exhausted = False
                    break
            if view is None or exhausted:
                view = build_step_cost_view(
                    self._dedupe_sort_events(collected),
                    session_id=session_id, owner=owner, limit=limit)
            return view

        latest = self._collect_latest_cost_turn_events()
        cursor_text = str(before_step_id)
        cursor_event_id = ""
        if ":" in cursor_text:
            head, _, tail = cursor_text.rpartition(":")
            if head and tail.isdigit():
                cursor_event_id = head
        cursor_ev = (self._lookup_cost_event(cursor_event_id)
                     if cursor_event_id else None)
        if cursor_ev is None or cursor_ev.get("kind") != "turn" or \
                self._cost_event_role(cursor_ev) != "assistant" or \
                not self._cost_event_has_usage(cursor_ev):
            return build_step_cost_view(
                self._dedupe_sort_events(list(latest)),
                session_id=session_id, owner=owner, limit=limit,
                before_step_id=before_step_id)
        cursor_seq = int(cursor_ev.get("seq") or 0)
        if self._has_later_assistant_usage_before_user(cursor_seq):
            return build_step_cost_view(
                self._dedupe_sort_events(list(latest)),
                session_id=session_id, owner=owner, limit=limit,
                before_step_id=before_step_id)
        cursor_events = self._collect_cost_turn_events_back_to_user(
            before_seq=cursor_seq + 1)
        cursor_events.append(cursor_ev)
        meta = self._find_turn_meta_event(cursor_event_id)
        if meta is not None:
            cursor_events.append(meta)
        cursor_turn_user_seq = 0
        for ev in cursor_events:
            if ev.get("kind") == "turn" and \
                    self._cost_event_role(ev) == "user":
                cursor_turn_user_seq = int(ev.get("seq") or 0)
                break
        collected = list(cursor_events)
        view = None
        exhausted = True
        for batch in self._iter_cost_event_batches_backward(
                before_seq=cursor_turn_user_seq or cursor_seq):
            exhausted = False
            collected.extend(batch)
            window = self._dedupe_sort_events(
                list(collected) + list(latest))
            view = build_step_cost_view(
                window, session_id=session_id, owner=owner, limit=limit,
                before_step_id=before_step_id)
            if view.has_more:
                exhausted = False
                break
        if view is None or exhausted:
            window = self._dedupe_sort_events(
                list(collected) + list(latest))
            view = build_step_cost_view(
                window, session_id=session_id, owner=owner, limit=limit,
                before_step_id=before_step_id)
        return view

    def cost_steps(self, limit: int = 50, turn_id: str | None = None,
                   before_step_id: str | None = None,
                   owner: str = "main", event_id: str | None = None,
                   step_id: str | None = None,
                   ) -> PageResult[TurnCostInfo, CostPageMeta]:
        """只读 step 成本投影（`PageResult` entity 页；不写盘/不改账本）。"""
        from deeparche.product.api import cost_dto
        from deeparche.product.orch.cost_view import build_step_cost_view
        from deeparche.product.orch.cost_view import build_hot_step_cost_view

        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError(f"非法 step limit={limit!r}")
        session_id = str(getattr(self, "session_id", "") or "")
        owner = str(owner or "main")

        step_index: int | None = None
        if step_id is not None:
            if not isinstance(step_id, str) or ":" not in step_id:
                raise ValueError(
                    f"非法 step_id={step_id!r}（应为 event_id:step_index）")
            parsed_event, _, index_raw = step_id.rpartition(":")
            if not parsed_event or not index_raw.isdigit():
                raise ValueError(
                    f"非法 step_id={step_id!r}（应为 event_id:step_index）")
            if event_id is not None and str(event_id) != parsed_event:
                raise ValueError(
                    "step_id 与 event_id 指向不同事件——拒绝歧义查询")
            event_id = parsed_event
            step_index = int(index_raw)
        elif event_id is not None and (
                not isinstance(event_id, str) or not event_id):
            raise ValueError(f"非法 event_id={event_id!r}")

        if event_id is not None:
            if turn_id is not None or before_step_id is not None:
                raise ValueError(
                    "event_id/step_id 查询不接受 turn_id/before_step_id")
            context = getattr(self, "context", None)
            events = (tuple(getattr(context, "events", ()) or ())
                      if context is not None else ())
            view = build_hot_step_cost_view(
                events, event_id=event_id, step_index=step_index,
                session_id=session_id, owner=owner)
            return cost_dto.steps_page_from_view(view)

        context = getattr(self, "context", None)
        journal = (getattr(context, "event_journal", None)
                   if context is not None else None)
        if journal is None:
            events = (tuple(getattr(context, "events", ()) or ())
                      if context is not None else ())
            view = build_step_cost_view(
                events, session_id=session_id, owner=owner, limit=limit,
                turn_id=turn_id, before_step_id=before_step_id)
        else:
            view = self._paged_step_view(
                limit=limit, turn_id=turn_id,
                before_step_id=before_step_id, owner=owner,
                session_id=session_id)
        return cost_dto.steps_page_from_view(view)

    @property
    def model_calls(self):
        """通道 C 服务（**装配期单例**——title/summarize 成本行同源）。

        S3 2026-09-24：优先复用装配结果的服务实例（摘要器持有同一引用）；
        仅在装配结果缺该字段（旧路径/测试桩）时惰性自建——`title` 未显式
        配置 provider 时回退**主会话供应商**（S0：默认开可用性）；其余
        Spec 仍要求显式 provider（fail-visible——错误含键路径）。
        """
        if getattr(self, "_model_calls", None) is None:
            shared = getattr(getattr(self, "assembly", None), "model_calls", None)
            if shared is not None:
                self._model_calls = shared
                return self._model_calls
            from deeparche.product.orch.model_calls import SystemModelCallService
            overrides = None
            try:
                from deeparche.product.orch.config import load_config
                cfg = ((load_config(self.work_dir).get("model_calls") or {})
                       .get("title") or {})
                if not str(cfg.get("provider") or "").strip():
                    main_provider = str(getattr(self, "_provider", "") or "")
                    if main_provider:
                        overrides = {"title": {"provider": main_provider}}
            except Exception:  # noqa: BLE001 —— 回退失败：仍按配置解析（可见）
                overrides = None
            self._model_calls = SystemModelCallService(
                str(self.work_dir), overrides=overrides,
                session_id=lambda: self.session_id)
        return self._model_calls


class SessionLifecycle:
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

    @property
    def messages_log(self) -> list[dict]:
        return self._messages

    @property
    def session_id(self) -> str:
        """当前会话 id（run/stream 后自动落盘——可交给下次构造续接）。"""
        return self._session_id_override or self.session.session_id

    def resume(self, session_id: str) -> None:
        """续接既有会话（单源恢复——SessionRuntime.open）。"""
        old_sid = self.session_id
        # 会话切换：旧会话未提交的 revert plan/fence 不可跨会话复活。
        self._abort_pending_branch_plans()
        # 切 session 前先失效旧 attachment；generation 递增使旧 ref 不可复活。
        self.detach_all()
        self._generation += 1
        self._live_feed_rotate("stale_generation")
        from deeparche.orch.runtime import SessionRuntime
        from deeparche.product.orch.revert import (
            finalize as revert_finalize,
        )
        from deeparche.product.orch.revert import (
            snapshot_begin,
            snapshot_recorder,
        )
        # G-02：恢复计划/重启保护在 open 前就需要确定 session id；此前在 open
        # 之后才写 override，on_loaded 读到空 id ⇒ guard 用错会话。
        self._session_id_override = session_id
        rt = SessionRuntime.open(
            self.components, self.session_mgr, session_id,
            args=self.args,
            snapshot=snapshot_recorder(self.components),
            snapshot_begin=snapshot_begin(self.components),
            revert_finalize=revert_finalize,
            # 2026-09-14 修复：补子代理管理器接线（与 CLI 同源；此前不传 →
            # 续接会话的回合收口空操作——取消/错误不终止子代理）
            subagent_mgr=self._subagent_mgr,
            # M1.2d：resume 后由产品层重绑新 approval port
            approval_rebind=self._rebind_resume_approval,
            # PLAN-000500 G3：resume/open 先恢复/标记 revert_journal 与
            # 未完成 turn 快照；产品语义恢复（可选）随后应用。
            on_loaded=self._on_loaded_session_restore,
            owner_id=self._writer_owner())
        self._runtime = rt
        self._messages = rt.messages_log
        # 2026-12-05：resume 重建 loop/context/journal 后同步 assembly 桥接源
        # ——后续 command_context() 从 durable Context 派生 pending=False。
        self.assembly.current_session_id = session_id
        self.assembly.loop = rt.components.loop
        self.assembly.context = rt.components.context
        self.assembly.session = rt.session
        if getattr(rt.components, "tools", None) is not None:
            self.assembly.tools = rt.components.tools
        # RES-089：目标租约由 SessionRuntime.open acquire；旧会话 journal
        # 已在其 rebuild 中收口 ⇒ 释放旧 writable 租约。
        if old_sid and old_sid != session_id:
            release_old = getattr(self.session_mgr, "release_writer", None)
            if callable(release_old):
                release_old(old_sid, self._writer_owner())
        # 0.46：旧会话 saved system 无身份段 → 当前 agent 身份补写 system
        # （与 CLI resume 同一 transition；不再写 user persistent）。
        if self._restore_product_state:
            _plan0 = getattr(self, "_pending_restore_plan", None)
            if (_plan0 is not None and _plan0.prompt_text
                    and "<!-- agent-prompt" not in
                    (rt.session.system_message or "")):
                from deeparche.product.orch.agents import (
                    apply_identity_transition,
                )
                apply_identity_transition(
                    rt.components.loop, rt.components.context,
                    rt.session, None, _plan0.prompt_text)
        # Phase B：恢复缓存 = transcript 派生 messages（不读 load messages）。
        _plan = getattr(self, "_pending_restore_plan", None)
        if _plan is not None:
            self._messages[:] = _plan.messages
        if self._restore_product_state:
            # 倾向重放（与 rebuild_context_for_resume 同规则——见方法注释）
            self._pending_restore_plan = None
        # G-02：重启 guard 不依赖 restore_product_state。restore=True 时
        # on_loaded 已用正确 session id 执行一次；此处幂等补执行，覆盖
        # restore=False 的 API 路径。pack off 时不改历史、不投影。
        from deeparche.product.orch.goal_lifecycle import restart_guard
        from deeparche.product.tools.registry import goal_pack_enabled
        _goal_cfg = self._toml_config.get("tools")
        _goal_enabled = goal_pack_enabled(
            registry=getattr(self, "master_tools", None),
            tools_config=_goal_cfg)
        if _goal_enabled:
            try:
                _hint = restart_guard(
                    work_dir=self.work_dir, session_id=session_id,
                    tools_config=_goal_cfg, enabled=True)
                if _hint:
                    warnings.warn(f"[runtime] {_hint}", RuntimeWarning,
                                  stacklevel=2)
            except Exception as exc:                     # noqa: BLE001
                warnings.warn(f"[runtime] goal 重启保护失败: {exc}",
                              RuntimeWarning, stacklevel=2)
        try:
            from deeparche.product.orch.goal_projection import reconcile_session
            reconcile_session(
                work_dir=self.work_dir, session_id=session_id,
                context=rt.components.context, tools_config=_goal_cfg,
                enabled=_goal_enabled,
                inject_messages=getattr(rt.components, "inject_messages", None))
        except Exception as exc:                         # noqa: BLE001
            warnings.warn(f"[runtime] goal 投影恢复失败: {exc}", RuntimeWarning)
        # P1-3（REFACTOR-001）：resume 重建了 loop/context（产品语义恢复会按
        # 预设重设视图）——渠道工具必须重新并入当前视图与 schema。
        if getattr(self, "_channel_tools", None):
            self._rebuild_tool_view_from_master()
        # PLAN-000417 T1：resume 改变会话坐标（构造期尚无队列——guard 内跳过）。
        self._sync_input_queue_owner()
        # PLAN-000500 G3：恢复结果（清 journal/补栈/补偿文件）必须落盘，
        # 否则下一次 open 会重复处理（或覆盖未决状态）。
        _recovery = getattr(self, "_journal_recovery", None)
        self._journal_recovery = None
        if isinstance(_recovery, dict) and _recovery.get("needs_save"):
            from types import SimpleNamespace
            from deeparche.product.orch.actions.base import save_session
            # SessionLifecycle 不是 CommandContext：用当前恢复结果构造最小
            # 落盘上下文（字段与 save_session 读取面同源）。
            _save_ctx = SimpleNamespace(
                pending_session=False,
                current_session_id=session_id,
                session=self.session,
                context=self.context,
                session_mgr=self.session_mgr,
                messages_log=self.messages_log,
                cost_tracker=self.cost_tracker,
                writer_owner=self._writer_owner())
            try:
                save_session(_save_ctx)
            except Exception as exc:                # noqa: BLE001
                raise RuntimeError(
                    f"回退日志恢复结果持久化失败：{exc}") from exc

    def _on_loaded_session_restore(self, loaded: dict) -> None:
        """SessionRuntime.open 的 on_loaded 钩子（PLAN-000500 G3 单源）。

        先恢复/标记回退事务与未完成 turn 快照，再按开关执行产品语义恢复。
        恢复失败（journal 无法补偿）⇒ 抛异常中止打开（fail-visible）。
        """
        from deeparche.product.orch.revert import (
            recover_session_revert_state,
        )
        cp = loaded.get("checkpoint")
        self._journal_recovery = None
        if isinstance(cp, dict):
            # G3：pending + journal 同源恢复（pending 封口 gap / journal
            # 补偿清理）——任一有变更都必须 needs_save，由 resume 后落盘。
            result = recover_session_revert_state(
                cp, self.components, loaded.get("events") or ())
            self._journal_recovery = result
            if result.get("error"):
                raise RuntimeError(
                    f"回退事务恢复失败：{result['error']}"
                    "（recovery required）")
        if self._restore_product_state:
            self._on_loaded_product_restore(loaded)

    def _on_loaded_product_restore(self, loaded: dict) -> None:
        """SessionRuntime.open 的 on_loaded 钩子（restore_product_state=True）。

        在平台恢复配方（rebuild_core）执行前，经恢复计划应用产品语义：
        - LLM 设置（provider/model/thinking——重建 llm 后由 rebuild_core
          继承）；
        - 预设身份视图（activate_agent_capabilities——统一主代理路径；
          0.50.0 Phase 4：无子代理类型专项视图）。
        与 CLI /sessions resume、--task 共用 product/orch/restore 单入口。
        """
        from deeparche.product.orch.restore import (
            apply_agent_identity,
            apply_goal_guard,
            apply_llm_settings,
            build_restore_plan,
        )
        plan = build_restore_plan(
            loaded, session_id=self._session_id_override or "",
            presets=self.presets,
            default_preset=getattr(self.assembly, "default_preset", None),
            prompts_cfg=(self._toml_config.get("prompts") or {}),
            current_prompt_text=getattr(self.assembly, "agent_prompt_text", ""),
            # W12b 2026-09-24：同一合并入口（水位已由 SessionRuntime.open
            # 更新——此处通常 0 单元，防重复）
            session_mgr=self.session_mgr)
        self._pending_restore_plan = plan
        # 2026-10-19：不再强塞 `thinking=True` 当 `cli` 覆盖——`--thinking` 已从
        # argparse 移除（`getattr(args, "thinking", True)` 恒 True）⇒ 会把
        # `[models.<保存模型>] thinking = false` 的模型强行打开思考。
        # 思考开关与档位由 `restore_llm_settings` 按**保存的模型**重解析
        # （用户显式选过的档位从 `checkpoint["thinking_effort"]` 恢复）。
        _st = apply_llm_settings(
            plan, components=self.components, providers=self._providers,
            toml_config=self._toml_config, cost_presets=self._cost_presets,
            provider=self._provider, model=self._model,
            media_exts=self._media_exts,
            # H8（OUT-000826）：子代理供应商基准跟随 checkpoint 模型——
            # 显式传本 runtime 的 manager（components 不持有统一字段）。
            subagent_mgr=self._subagent_mgr)
        self._provider = _st.provider or self._provider
        self._model = _st.model
        # T2（PLAN-000418）：resume 后 active 三源同步——startup/capabilities/
        # command_context/cost pricing 都从这三个字段派生（components 已由
        # apply_llm_settings → apply_to_components 指向目标模型）。
        self._active_provider = self._provider
        self._active_model = self._model
        self.args.thinking = bool(_st.thinking)
        if _st.effort:
            self.args.thinking_effort = _st.effort
        if _st.spec is not None:
            from deeparche.orch.providers import resolve_pricing
            self._pricing_source = resolve_pricing(
                _st.spec, _st.model, self._cost_presets)[1]
        tools_view, _prompt, _activated = apply_agent_identity(
            plan, loop=self.components.loop, components=self.components,
            master_tools=getattr(self.components, "definition_pool", None) or self.tools, presets=self.presets,
            default_preset=getattr(self.assembly, "default_preset", None),
            work_dir=self.work_dir,
            tools_config=self._toml_config.get("tools"))
        if _activated is not None:
            self._active_agent = str(
                getattr(_activated, "name", "") or self._active_agent)
            # command_context 的 start_preset 来自 assembly——不跟随会让
            # resume 后的命令面/后续 sync 用回启动预设。
            self.assembly.start_preset = _activated
        if _prompt:
            self.assembly.agent_prompt_text = _prompt
        if tools_view is not None:
            self.components.tools = tools_view
            self.components.loop.tools = tools_view
        # T3（PLAN-000418）：resume 恢复结果只读快照（harness session.restore_info）。
        _saved_provider = str(plan.checkpoint.get("provider") or "")
        _saved_model = str(plan.checkpoint.get("model") or "")
        if _st.restored:
            _source = "checkpoint"
        elif _saved_provider or _saved_model:
            _source = "fallback"
        else:
            _source = "none"
        self._restore_info = {
            "session_id": str(self._session_id_override or ""),
            "saved_provider": _saved_provider,
            "saved_model": _saved_model,
            "saved_agent": str(plan.checkpoint.get("agent") or ""),
            "saved_effort": str(plan.checkpoint.get("thinking_effort") or ""),
            "active_provider": str(self._provider or ""),
            "active_model": str(self._model or ""),
            "active_agent": str(self._active_agent or ""),
            "active_effort": str(
                getattr(self.args, "thinking_effort", "") or ""),
            "restored": bool(_st.restored),
            "fallback_reason": str(_st.fallback_reason or ""),
            "source": _source,
        }
        if _st.fallback_reason:
            warnings.warn(
                f"[runtime] 会话配置快照恢复失败：{_st.fallback_reason}"
                "（按启动配置继续）", RuntimeWarning, stacklevel=2)
        # 目标重启保护（2026-10-13）：与 CLI /sessions resume、--task 同一 apply 单源
        # （服务面恢复既有会话时，被上个进程留在 active 的会话级目标按
        # `[tools.goal].on_restart` 自动暂停——防恢复后立即自动续跑烧预算）
        # F1：apply_* 只返回提示；服务面经 warnings 可见（此前传 None ⇒ 提示被丢弃）
        from deeparche.product.tools.registry import goal_pack_enabled
        _goal_cfg = self._toml_config.get("tools")
        _goal_hint = apply_goal_guard(
            plan, work_dir=self.work_dir,
            tools_config=_goal_cfg,
            enabled=goal_pack_enabled(registry=self.tools,
                                      tools_config=_goal_cfg))
        if _goal_hint:
            warnings.warn(f"[runtime] {_goal_hint}", RuntimeWarning, stacklevel=2)

    def sessions(self) -> list:
        """列出全部会话（SessionStore 协议）。"""
        return self.session_mgr.list_sessions()

    def close(self) -> None:
        """收尾：等待 active/retiring 回合 settle → 子代理收口 + 停 MCP + 落盘。

        幂等（可多次调用）。teardown 路径先请求取消并等待后台 worker 真正
        settle（不带着在途 finalize 关闭 runtime/释放 writer）。
        """
        if self._closed:
            return
        if self._turn_lifecycle_state() is not None:
            try:
                self.cancel()
            except Exception:                      # noqa: BLE001
                pass
            self._wait_turn_lifecycle_settled()
        self._closed = True
        self._live_feed_close()
        # PLAN-000455 T3：关闭前放弃未提交的 revert plan（释放 fence）。
        try:
            self._abort_pending_branch_plans()
        except BaseException:        # 退出路径不冒泡
            pass
        # 子代理收口（2026-09-14 修复——与 CLI 退出清理同语义：拒绝未决
        # 审批 + 级联取消 + 后台软取消；此前服务面退出子代理空悬）
        mgr = self._subagent_mgr
        if mgr is not None:
            try:
                mgr.cancel_all_subagents()
                mgr.cancel_all_background()
            except BaseException:        # 含 KeyboardInterrupt——退出路径不冒泡
                pass
        mcp = getattr(self.components, "mcp_manager", None)
        if mcp is not None:
            try:
                mcp.stop_all()
            except BaseException:        # 同上（2026-10-13：与 CLI 退出路径同语义）
                pass
        # 2026-10-21（Phase 2）：常驻进程随 workspace 运行时收口
        try:
            from deeparche.core.process import stop_all_processes
            stop_all_processes(self.work_dir, owner=getattr(self, "process_owner", None))
        except BaseException:            # 退出路径不冒泡（与 MCP 同语义）
            pass
        # 2026-10-21（TTL-002）：停止会话级缓存保活 timer
        try:
            keeper = getattr(self.components, "cache_keeper", None)
            if keeper is not None:
                keeper.stop()
        except BaseException:            # 退出路径不冒泡
            pass
        # P1-2（REFACTOR-001）：停止当前热重载（旧 manager 不得跨关闭存活）
        _stop_hot_reload(self.components)
        # P1-2：会话所有权边界收口（approval_pending/background_runner/
        # subagent_mgr/model_calls 等经 scope 单点释放；子代理已在上面取消）。
        try:
            scope = getattr(self.assembly, "scope", None)
            if scope is not None:
                scope.close()
        except BaseException:            # 退出路径不冒泡
            pass
        # R1（2026-12-20）：兜底收口当前 Context 的可写 journal——平台
        # `ensure_session_journal` 可在装配 scope 之外为 pending 首轮挂载
        # journal。scope.close 已关闭装配/resume 登记过的 writer journal；
        # 此处 detach + close 覆盖其余路径（close 幂等）。顺序保持在
        # display journal / session_mgr.close 之前：写租约仍有效，flush
        # 不会被 SessionLeaseLost 打断。
        _close_writer_journal(
            getattr(self, "components", None), where="关闭会话：")
        # RES-089：释放本 runtime 持有的全部 writable 会话租约（正常 release
        # 递增 writer_epoch；进程退出由 OS 兜底）。
        try:
            display_journal = getattr(self, "_display_journal_obj", None)
            if display_journal is not None:
                display_journal.close()
                self._display_journal_obj = None
        except BaseException:            # 退出路径不冒泡
            pass
        try:
            mgr_store = getattr(self, "session_mgr", None)
            if mgr_store is not None:
                mgr_store.close()
        except BaseException:            # 退出路径不冒泡
            pass
        # P4 2026-10-22：manifest 退出保存已删除——每轮 run_turn 已写
        # events.jsonl + session.json（内容真源，无需退出兜底）。

    def __enter__(self) -> ProductRuntime:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _RuntimeLiveFeedSink:
    """子代理 live feed 注册 sink（orch 注入点；动态查找当前绑定 Host）。

    契约（鸭子类型，orch 不 import product）：

    - `register(feed, *, work_dir, owner="subagent") -> bool`
    - `unregister(feed) -> bool`

    runtime 未绑定共享 HarnessHost（独立构造/未通过 host 打开）时安全 no-op；
    绑定后转发到 Host 私有 registry 钩子（`_register_live_feed` /
    `_unregister_live_feed`）。不新增全局单例/第二公共类型。
    """

    def __init__(self, runtime: "ProductRuntime") -> None:
        self._runtime = runtime

    def register(self, feed: Any, *, work_dir: str,
                 owner: str = "subagent") -> bool:
        runtime = self._runtime
        host = runtime._live_feed_host_ref()
        if host is None:
            return False
        register = getattr(host, "_register_live_feed", None)
        if not callable(register):
            return False
        try:
            return bool(register(
                feed, work_dir=work_dir, owner=owner, runtime=runtime))
        except Exception:                              # noqa: BLE001
            return False

    def unregister(self, feed: Any) -> bool:
        runtime = self._runtime
        host = runtime._live_feed_host_ref()
        if host is None:
            return False
        unregister = getattr(host, "_unregister_live_feed", None)
        if not callable(unregister):
            return False
        try:
            return bool(unregister(feed))
        except Exception:                              # noqa: BLE001
            return False


class ProductRuntime:
    """产品运行时（构造即装配；run/stream 即完整回合；命令/会话/成本齐备）。

    Args:
        provider: 供应商 id（None = 配置默认 provider 或注册表首个）
        model: 模型名（None = 供应商默认；支持 "provider/model" 双段）
        api_key: 显式凭证（None = 读 provider 的 api_key 环境变量）
        work_dir: 工作目录（None = 当前目录；配置/会话/快照均以此锚定）
        agent: 初始智能体预设名（None = 装配默认；未知预设 ValueError）
        extra_dirs: 产品工具源额外目录（传给装配；不是完整装配工厂）
        session_id: 续接既有会话（None = 新建）
        hooks: AgentHook 列表（观测/注入——可选）
        register_tools: 工具注册回调 (registry) -> None（None = 内置工具全集）
        on_approval: 默认审批回调 `ApprovalInfo -> "approve" | "deny" |
            "remember"`（None = 拒绝——安全默认；run/stream 可逐次覆盖）
        sandbox_mode: 沙箱模式（"auto"/"subprocess"/"passthrough"/"docker"/
            "capability_guard"；None = 读 `[sandbox].mode`，缺省 "auto"
            ——与 CLI 同源。Docker 不可用的降级由 create_sandbox 显式告警
            （服务可见）；非法模式直接报错（fail fast——不静默直连）
        llm: 高级覆盖——注入 LLMClient 替身（测试/自定义协议用）
        load_env: 是否加载来源层 .env（默认 True——与 CLI 同源；False 关闭）
        trust_policy: 初始工作目录的信任档（`"explicit"` 默认 / `"enforce"`）。
            `explicit` = 构造参数即**显式授权**（等价 CLI `--allow-workdir`）：
            未登记目录**放行**并补一条同源审计行；`enforce` = 未登记目录
            **拒绝构造**（`WorkspaceNotTrusted`——与 CLI 非交互档同语义）。
            默认档保证第三方嵌入**零行为变化**（2026-10-13 A1）。
        auto_continue: 是否让**服务面**在回合结束后自动起「回合间续跑」回合
            （goal 等来源经 `continuation` 请求）。**默认 False**（保守）：
            `[tools.goal].auto_continue` 默认 true ⇒ 若默认开启，部署即会持续消耗
            模型预算（"部署即自燃"）。开启后 `run()`/`stream()` 的队列消费
            语义变为**队空才停**（与 CLI REPL `process_all()` 同语义）——
            续跑回合真正执行，受来源自身预算闸门约束（2026-10-13 A4）。
    """


    def __init__(self, *, provider: str | None = None, model: str | None = None,
                 api_key: str | None = None, work_dir: str | None = None,
                 session_id: str | None = None, hooks: list | None = None,
                 register_tools: Callable[[Any], None] | None = None,
                 on_approval: Callable[[ApprovalInfo], str] | None = None,
                 sandbox_mode: str | None = None,
                 session_overrides: SessionOverrides | None = None,
                 llm: Any = None,
                 load_env: bool = True,
                 restore_product_state: bool = False,
                 trust_policy: str = "explicit",
                 auto_continue: bool = False,
                 agent: str | None = None,
                 extra_dirs: Iterable[str] | None = None) -> None:
        """初始化（参数说明见类 docstring）。

        restore_product_state（2026-09-14——"产品级单入口"）：True = 续接
        （session_id）时经恢复计划应用产品语义（LLM 设置/预设身份视图/
        倾向重放）——与 CLI /sessions resume 同源（product/orch/restore 单入口）；
        默认 False 保持"调用方显式控制运行时（provider/model 由构造参数
        决定）"的服务面语义。
        """
        # 组合化服务（Phase 5——显式依赖注入，零继承；先于任何委托调用创建）
        self._workspace = WorkspaceAssembler(self)
        self._session_rt = SessionRuntime(self)
        self._command_rt = CommandRuntime(self)
        self._cost_rt = CostRuntime(self)
        self._lifecycle = SessionLifecycle(self)
        self._services = (self._workspace, self._session_rt,
                          self._command_rt, self._cost_rt, self._lifecycle)
        # 渠道作用域工具账本（channel_name -> {names, root, refs}）。
        self._channel_tools: dict[str, dict[str, Any]] = {}
        # 已卸载渠道的名字/命令（视图重建时必须继续排除，防止陈旧残留）。
        self._retired_channel_names: set[str] = set()
        self._retired_channel_commands: set[str] = set()

        self.work_dir = str(Path(work_dir or os.getcwd()).resolve())
        self.trust_policy = str(trust_policy or "explicit")
        self.auto_continue = bool(auto_continue)
        # **初始工作目录信任档**（2026-10-13 A1——与 CLI 对齐）：
        # CLI 启动走 `require_trusted`（未登记 + 非交互 ⇒ **显式拒绝**）；服务面
        # 此前**零门禁**（`rg require_trusted|is_trusted_workspace` 在
        # `product/api/**` 零命中）。判据**单源**仍是 `require_trusted`
        # （`product/orch/workspaces.py`），服务面只选档：
        #   `explicit`（默认）：构造参数即**显式动作**（等价 `--allow-workdir`）
        #     ⇒ 放行；未登记时补一条与 CLI **同源**的审计行（"谁授权了哪个目录"
        #     可追溯）。**不改放行语义** ⇒ 第三方嵌入零行为变化。
        #   `enforce`：未登记 ⇒ **拒绝构造**（与 CLI 非交互档同语义；多租户/
        #     外部渠道驱动等需强约束的部署显式开）。
        # 运行期切换仍由 `/cd` 的 `is_trusted_workspace` 把关（两面共享）。
        # 构造参数留档（**工作区重载**复用——见 `_assemble_workspace`）：
        # 重装配走同一段代码，只是把 work_dir 换成目标工作区。
        self._ctor = {
            "provider": provider, "model": model, "api_key": api_key,
            "hooks": hooks, "register_tools": register_tools,
            "on_approval": on_approval, "sandbox_mode": sandbox_mode,
            "session_overrides": session_overrides, "llm": llm,
            "load_env": load_env, "agent": agent,
            "extra_dirs": list(extra_dirs or []),
        }
        self.agent = agent
        self.extra_dirs = list(extra_dirs or [])
        # P0-1（REFACTOR-001）：构造默认审批回调单独留档；`on_approval`
        # 本身是**展示/宿主的活绑定**（Display.start 注入）——重装配不得重置。
        self._default_on_approval = on_approval
        self.on_approval = on_approval
        self._restore_product_state = restore_product_state
        # 常驻进程归属（B2 2026-10-21）：同一进程可有多个 ProductRuntime；
        # owner 让 close/status/stop 不跨 runtime 误伤（work_dir 仍可共享）。
        self.process_owner = f"runtime:{uuid.uuid4().hex}"
        # 活根运行实例 root owner（会话写租约归属；同实例跨命令/首轮/重装配
        # 保持同一枚；新 ProductRuntime 实例独立新枚）。
        self._root_owner = f"root-{uuid.uuid4().hex}"
        # 展示面：attachment registry / controller lease 的唯一位置。
        self._generation = 1
        self._attachment_lock = threading.RLock()
        self._attachments: dict[str, Attachment] = {}
        self._controller_attachment_id: str | None = None
        self._stale_attachments: dict[str, SessionRef] = {}
        # PLAN-000523 R1：根 runtime 持有 live feed（每会话/generation 一枚；
        # 惰性创建、generation/session 切换时旧 feed 以 stale_generation 关闭；
        # durable 事件经 ContextManager 提交观察者发布，ephemeral 在回合事件
        # 源（_run_turn/queue/cancel）直接发布；不暴露为公共成员）。
        self._live_feed_lock = threading.RLock()
        self._live_feed = None
        self._live_feed_listener = None
        # P1 R2：共享 Host 绑定（HarnessHost.open/adopt/rekey 注入）；未绑定
        # 时 runtime 本地 feed 照常工作，不向外注册（不新增全局单例）。
        self._live_feed_host = None
        self._live_feed_sink = _RuntimeLiveFeedSink(self)
        # 回退 plan 注册表（plan_id → BranchPlan；commit 后消费）。
        self._branch_plans: dict[str, Any] = {}
        # R5b（2026-12-09）：子代理运行状态提示的展示通道——CLI 在回合
        # `notice` 回调注入（回合内即时可见；回合间边界 tick 复用同一
        # 通道）；服务面未接线 ⇒ 静默（不在 service 层 print）。
        # `_status_at` = 上次提示时刻（10s 节流）。
        self._status_notice: Callable[..., None] | None = None
        self._status_at = 0.0
        # PLAN-000454 T5：自动压缩 actual attempt → sys_internal 的唯一产品
        # 映射点；回合开始时接到当前 loop（resume 重建 loop 后自动重接）。
        self._compaction_notice: Any = None
        self._turn_event_sink: Callable[[Any], None] | None = None
        # 工作区装配（**单源**——构造期与运行期重载同一段代码）。业务命令
        # 注册在 `_assemble_workspace` 末尾完成（每次装配成功后重放一次）。
        # 2026-12-05（统一延迟会话物化）：初始装配只创建内存 pending 会话，
        # 不落盘；resume 自己 attach 目标会话的可写 journal（rebuild_core）。
        self._assemble_workspace(
            self.work_dir, bind_new_session_journal=False)

        if session_id:
            self.resume(session_id)

        # ---- 输入队列（批4 2026-09-22——唯一业务输入入口）----------------
        # run/stream 的业务输入经队列（单会话串行——FIFO）；confirm/cancel
        # 为控制消息（即时派发——进行中回合的延续）；handlers 全部指向本类
        # **既有路径**（零第二套业务）。
        # PLAN-000417 T1：队列属于**当前会话**；owner 变更后经
        # `_sync_input_queue_owner` 关闭旧队列并换新空队列（不迁移 pending）。
        self.input_queue = self._new_input_queue()
        self._input_queue_owner_key = self._input_queue_owner()
        self._last_command_cancelled = False
        # ---- 回合生命周期投影（retiring/settling；T3 快速取消）-------------
        # 单源跟踪当前正在执行（或已请求取消/等待 settle）的回合 handler：
        # - cancel 置 retiring + 唤醒等待方；
        # - worker/handler finally settle 后通知 Condition；
        # - ProductRuntime.close() teardown 等待所有活跃/retiring 回合 settle；
        # - stream/run 的按回合取消旗标挂在 payload（取消先于启动也能拦截）。
        self._turn_lifecycle_lock = threading.Lock()
        self._turn_lifecycle_cond = threading.Condition(self._turn_lifecycle_lock)
        self._active_turns: dict[int, dict[str, Any]] = {}
        self._turn_entry_seq = 0
        self._turn_cancel_waiters: set[Callable[[], None]] = set()

    def __getattr__(self, name):
        """组合委托：未命中自身属性时，按服务顺序查找（原始描述符，无递归）。"""
        if name.startswith("__"):
            raise AttributeError(name)
        for svc in object.__getattribute__(self, "__dict__").get("_services", ()):
            cls = type(svc)
            for base in cls.__mro__:
                if name in base.__dict__:
                    return base.__dict__[name].__get__(svc, cls)
        raise AttributeError(name)

    # ---- 回合生命周期跟踪（T3：retiring/settling 可见 + teardown 等待） -----

    def _begin_turn_work(self) -> int:
        return _begin_turn_work_for(self)

    def _finish_turn_work(self, entry_id: int) -> None:
        _finish_turn_work_for(self, entry_id)

    def _turn_lifecycle_state(self) -> str | None:
        return _turn_lifecycle_state_for(self)

    def _mark_turns_retiring(self) -> list[Callable[[], None]]:
        return _mark_turns_retiring_for(self)

    def _register_turn_cancel_waiter(self, callback: Callable[[], None]) -> None:
        _register_turn_cancel_waiter_for(self, callback)

    def _unregister_turn_cancel_waiter(
            self, callback: Callable[[], None]) -> None:
        _unregister_turn_cancel_waiter_for(self, callback)

    def _wait_turn_lifecycle_settled(self, timeout: float | None = None) -> bool:
        return _wait_turn_lifecycle_settled_for(self, timeout)

    def _ensure_turn_lifecycle_idle(self) -> None:
        if _turn_lifecycle_state_for(self) is not None:
            from deeparche.orch.session_lock import SessionBusy
            raise SessionBusy(str(self.session_id), None)

    @staticmethod
    def _payload_cancel_requested(payload: Any) -> bool:
        return _payload_cancel_requested(payload)

    @staticmethod
    def _pre_cancelled_result() -> Any:
        return _pre_cancelled_result()

    # ---- live feed（PLAN-000523 R1；私有实现，不进入公共 API） -----------

    def _live_feed_guard(self) -> threading.RLock:
        try:
            lock = object.__getattribute__(self, "_live_feed_lock")
        except AttributeError:
            lock = threading.RLock()
            object.__setattr__(self, "_live_feed_lock", lock)
            object.__setattr__(self, "_live_feed", None)
            object.__setattr__(self, "_live_feed_listener", None)
            object.__setattr__(self, "_live_feed_host", None)
        return lock

    def _live_feed_host_ref(self) -> Any:
        try:
            return object.__getattribute__(self, "_live_feed_host")
        except AttributeError:
            return None

    def _register_live_feed_with_host(self, feed: Any) -> None:
        host = self._live_feed_host_ref()
        if host is None or feed is None or getattr(feed, "closed", True):
            return
        register = getattr(host, "_register_live_feed", None)
        if not callable(register):
            return
        try:
            ref = self.session_ref
            work_dir = self.work_dir
            sid = str(ref.session_id or "")
            gen = int(ref.generation or 0)
        except Exception:                              # noqa: BLE001
            return
        if (not sid or str(feed.session_id) != sid
                or int(feed.generation) != gen):
            return
        try:
            register(feed, work_dir=work_dir, owner="runtime", runtime=self)
        except Exception:                              # noqa: BLE001
            pass

    def _unregister_live_feed_with_host(self, feed: Any) -> None:
        host = self._live_feed_host_ref()
        if host is None or feed is None:
            return
        unregister = getattr(host, "_unregister_live_feed", None)
        if callable(unregister):
            try:
                unregister(feed)
            except Exception:                          # noqa: BLE001
                pass

    def _live_context(self) -> Any:
        components = getattr(self, "components", None)
        return getattr(components, "context", None) if components is not None else None

    def _detach_live_listener_locked(self) -> None:
        entry = getattr(self, "_live_feed_listener", None)
        self._live_feed_listener = None
        if not entry:
            return
        ctx, listener = entry
        remove = getattr(ctx, "_remove_event_listener", None)
        if callable(remove):
            try:
                remove(listener)
            except Exception:                      # noqa: BLE001 —— 隔离
                pass

    def _attach_live_listener_locked(self, feed: Any) -> None:
        ctx = self._live_context()
        if ctx is None:
            return
        add = getattr(ctx, "_add_event_listener", None)
        if not callable(add):
            return

        def _listener(ev: Any, _feed: Any = feed) -> None:
            self._publish_durable_event_to_feed(_feed, ev)

        try:
            add(_listener)
        except Exception:                          # noqa: BLE001 —— 隔离
            return
        self._live_feed_listener = (ctx, _listener)

    def _ensure_live_feed(self) -> Any:
        """当前 runtime session_ref 对应的 live feed（惰性创建/轮换）。"""
        from deeparche.orch.service.live_feed import LiveSessionFeed

        lock = self._live_feed_guard()
        with lock:
            ref = self.session_ref
            sid = str(ref.session_id or "")
            generation = int(ref.generation or 0)
            feed = getattr(self, "_live_feed", None)
            ctx = self._live_context()
            if (feed is not None and not feed.closed
                    and feed.session_id == sid
                    and int(feed.generation) == generation):
                entry = getattr(self, "_live_feed_listener", None)
                if entry is not None and entry[0] is ctx:
                    self._register_live_feed_with_host(feed)
                    return feed
                self._detach_live_listener_locked()
                self._attach_live_listener_locked(feed)
                self._register_live_feed_with_host(feed)
                return feed
            if feed is not None:
                self._detach_live_listener_locked()
                self._unregister_live_feed_with_host(feed)
                if not feed.closed:
                    try:
                        feed.close(reason="stale_generation")
                    except Exception:              # noqa: BLE001 —— 隔离
                        pass
            feed = LiveSessionFeed(session_id=sid, generation=generation)
            self._live_feed = feed
            self._attach_live_listener_locked(feed)
            self._register_live_feed_with_host(feed)
            return feed

    def _live_feed_current(self) -> Any:
        return self._ensure_live_feed()

    def _live_feed_rotate(self, reason: str = "stale_generation") -> None:
        lock = self._live_feed_guard()
        with lock:
            self._detach_live_listener_locked()
            feed = getattr(self, "_live_feed", None)
            self._live_feed = None
            if feed is not None:
                self._unregister_live_feed_with_host(feed)
                if not feed.closed:
                    try:
                        feed.close(reason=reason)
                    except Exception:              # noqa: BLE001 —— 隔离
                        pass

    def _live_feed_close(self) -> None:
        lock = self._live_feed_guard()
        with lock:
            self._detach_live_listener_locked()
            feed = getattr(self, "_live_feed", None)
            self._live_feed = None
            if feed is not None:
                self._unregister_live_feed_with_host(feed)
                if not feed.closed:
                    try:
                        feed.close(reason="closed")
                    except Exception:              # noqa: BLE001 —— 隔离
                        pass

    def _publish_live_ephemeral(self, kind: str,
                                payload: dict | None = None) -> None:
        try:
            feed = self._ensure_live_feed()
            if feed is not None:
                feed.publish_ephemeral(kind, payload)
        except Exception:                          # noqa: BLE001 —— 隔离
            pass

    def _publish_display_event(self, ev: Any) -> None:
        try:
            from deeparche.orch.service.events import ephemeral_from_event
            mapped = ephemeral_from_event(ev)
            if mapped is not None:
                self._publish_live_ephemeral(mapped[0], mapped[1])
        except Exception:                          # noqa: BLE001 —— 隔离
            pass

    def _publish_durable_event_to_feed(self, feed: Any, ev: Any) -> None:
        try:
            if feed is None or getattr(feed, "closed", True):
                return
            data = ev.to_dict() if hasattr(ev, "to_dict") else {}
            if not isinstance(data, dict):
                return
            seq = data.get("seq", getattr(ev, "seq", None))
            kind = str(data.get("kind", getattr(ev, "kind", "")) or "")
            payload = data.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            feed.publish_durable(
                seq=seq, kind=kind, payload=payload,
                event_id=str(data.get("event_id") or ""),
                ts=str(data.get("ts") or ""))
        except Exception:                          # noqa: BLE001 —— 隔离
            pass

    def _on_queue_event(self, event: str, payload: dict) -> None:
        try:
            data: dict[str, Any] = {"event": str(event or "")}
            for key in ("kind", "source", "item_id", "depth",
                        "reason", "error", "ts"):
                value = (payload or {}).get(key)
                if value is None:
                    continue
                if isinstance(value, (str, int, float, bool)):
                    data[key] = value
            self._publish_live_ephemeral("queue_state", data)
        except Exception:                          # noqa: BLE001 —— 隔离
            pass

    def _tracked_user_text(self, payload: dict) -> Any:
        entry_id = _begin_turn_work_for(self)
        outcome: dict[str, Any] = {"ok": False, "cancelled": False}
        self._publish_live_ephemeral(
            "turn_status",
            {"state": "running",
             "source": str(payload.get("source") or "")})
        try:
            if _payload_cancel_requested(payload):
                self.last_content = ""
                outcome = {"ok": False, "cancelled": True}
                return _pre_cancelled_result()
            try:
                result = self._queue_user_text(payload)
            except BaseException as exc:               # noqa: BLE001
                outcome = {"ok": False, "cancelled": False,
                           "error": type(exc).__name__}
                raise
            outcome = {"ok": True,
                       "cancelled": bool(getattr(result, "cancelled", False))}
            return result
        finally:
            self._publish_live_ephemeral(
                "turn_status", {"state": "settled", **outcome})
            _finish_turn_work_for(self, entry_id)

    def _writer_owner(self) -> str:
        """活根运行实例 root owner（缺失时本次实例初始化一枚并持有）。"""
        owner = str(getattr(self, "_root_owner", "") or "").strip()
        if not owner:
            owner = f"root-{uuid.uuid4().hex}"
            self._root_owner = owner
        return owner

    # ---- 输入队列所有权（PLAN-000417 T1：queue = 当前会话的输入） -------

    def _new_input_queue(self) -> InputQueue:
        """当前运行时的唯一 InputQueue（handlers 指向既有路径）。"""
        return InputQueue(InputHandlers(
            user_text=self._tracked_user_text,
            command=self._queue_command,
            confirm=self._queue_confirm,
            cancel=self._queue_cancel,
        ), on_event=self._on_queue_event)

    def _input_queue_owner(self) -> tuple[str, str, int]:
        """queue 所属会话坐标（work_dir/session/generation 单源）。"""
        return (str(self.work_dir or ""), str(self.session_id or ""),
                int(getattr(self, "_generation", 1) or 1))

    def _sync_input_queue_owner(self) -> bool:
        """会话坐标变化后切换队列（失败/取消路径不调用）。

        成功切换语义：旧队列 close（只丢 pending；in_flight 由执行层完成、
        不取消），新会话得到新的空队列。幂等：坐标不变 = False。
        """
        queue_obj = getattr(self, "input_queue", None)
        if queue_obj is None:
            return False
        owner = self._input_queue_owner()
        if getattr(self, "_input_queue_owner_key", None) == owner:
            return False
        queue_obj.close(drop_pending=True)
        self.input_queue = self._new_input_queue()
        self._input_queue_owner_key = owner
        return True

    # ---- 引用面（展示层/测试读取——与既有门面兼容） ---------------------














    # ---- 回合面（前端主入口） -------------------------------------------



    # ---- 输入队列 handlers（批4——全部指向既有路径，零第二套业务） -------







    # ---- 命令面（业务命令——api 注册表） --------------------------------







    # ---- 会话/成本面 -----------------------------------------------------







    # ---- 生命周期 --------------------------------------------------------




    # ---- 内部 ------------------------------------------------------------









def _record_workdir_trust(work_dir: str, *, policy: str = "explicit",
                          reason: str = "服务面构造显式指定未登记工作目录") -> None:
    """工作目录信任档**单源**（构造期与运行期切换共用——2026-10-13 A1）。

    `policy="explicit"`（默认）：把"服务面指定工作目录"记为**显式授权**——
    判据与 CLI **同源**（`require_trusted(..., allow_flag=True)`）：命中登记
    ⇒ `trusted`（**不写审计**，与 CLI 同判据）；未登记 ⇒ `allow-flag`（写一条
    `workspace-trust` 审计行，让"谁授权了哪个目录"可追溯）。**只记不拒**：
    服务面是**程序化嵌入**——`work_dir` 由嵌入方给出 ⇒ 等价 `--allow-workdir`
    （**显式动作**），真正缺的只是可见性（CLI 会写审计，服务面不写）。

    `policy="enforce"`：未登记 ⇒ **拒绝**（抛 `RuntimeError`，消息带 CLI 同款
    修复指引）——给多租户/外部渠道驱动等需强约束的部署（与 CLI 非交互档
    **同语义**）；拒绝同样**落审计**（可追溯"谁尝试了哪个未登记目录"）。

    为什么 `reload_workspace` 也调它（A1-c）：运行期切换经序列门禁
    （`is_trusted_workspace`）后，仍按**构造期同源**的信任档记录
    门禁，但**直接调 API** 的嵌入方没有 ⇒ 同一能力（切工作目录）出现
    "有门禁 / 无门禁"两条路径（**违反路径单一**）。本函数把判据与审计收成
    **一处**：经 `/cd` 时目标已登记 ⇒ 不写审计（无重复）；直接调 API ⇒ 补审计。
    """
    try:
        from deeparche.product.orch.workspaces import require_trusted

        if str(policy or "explicit") == "enforce":
            decision = require_trusted(work_dir, interactive=False)
            if decision.mode != "trusted":
                _audit_workdir_trust(work_dir, "deny",
                                     f"{reason}——未登记目录拒绝（enforce 档）")
                raise RuntimeError(
                    f"工作目录未被信任（trust_policy=\"enforce\"）：{work_dir}"
                    + (f"\n{decision.fix_hint}" if decision.fix_hint else ""))
            return
        decision = require_trusted(work_dir, interactive=False, allow_flag=True)
        if decision.mode != "allow-flag":
            return                      # 已登记/其它 ⇒ 与 CLI 同判据：无需审计
        _audit_workdir_trust(work_dir, "allow-flag", reason)
    except RuntimeError:
        raise                           # 拒绝档是**决策**，不是故障（不吞）
    except Exception as exc:                                     # noqa: BLE001
        warnings.warn(f"[workspace-trust] 审计写入失败（不阻断构造）: "
                      f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=2)


def _audit_workdir_trust(work_dir: str, decision: str, summary: str) -> None:
    """写一条 `workspace-trust` 审计行（CLI 与两面**同一落点**——U3 单点）。"""
    from deeparche.product.orch.approval import audited_decision

    audited_decision(work_dir, "workspace-trust", decision,
                     summary=f"{summary}：{work_dir}")


def default_tool_registrars(work_dir: str, tools_cfg: dict, media_exts: Any,
                            sandbox: Any,
                            context_getter: Any = None,
                            session_id_getter: Any = None,
                            process_owner: str | None = None,
                            strict: bool = False,
                            effective_policy: Any = None,
                            ) -> tuple[Callable[[Any], None], Callable[..., None]]:
    """服务面的产品工具面**注册器对**（2026-10-13 F3——与 CLI 的工厂同构）。

    返回 `(register_tools, assemble_child_tools)`：
    - `register_tools(registry)`：主实例注册（原 `default_register_tools` 语义）；
    - `assemble_child_tools(registry, *, session_id, context)`：**子实例**装配
      （`SubAgentDeps.child_tools_assembler`）——同一 `register_product_tools`
      路径 + 子实例绑定（会话 id / 上下文）⇒ 子代理的会话级工具状态归**自己的会话**；
      平台已把父视图全量克隆进来（MCP/skills/用户工具都在），本回调只覆盖产品那套
      （先移除同名——`ToolRegistry` 同名再注册会打印重复告警）。

    两者共用**同一个**工具名集合（首次注册时采集）⇒ 无法只拿一个而丢掉一致性。
    """
    names: set[str] = set()
    from deeparche.product.orch.approval import build_rules as _build_permission_rules
    _permission_cfg = _build_permission_rules(work_dir)
    _permission_rules = _permission_cfg["rules"]

    def _register(registry: Any) -> None:
        from deeparche.product.tools.registry import register_product_tools
        names.update(register_product_tools(
            registry, work_dir=work_dir, policy=effective_policy,
            tools_config=tools_cfg,
            media_exts=media_exts, sandbox_runner=sandbox,
            persistent_context_getter=context_getter,
            session_id_getter=session_id_getter,
            process_owner=process_owner,
            permission_rules=_permission_rules,
            strict=strict))

    def _assemble_child(registry: Any, *, session_id: str, context: Any) -> None:
        for name in names:
            registry.unregister(name)
        from deeparche.product.tools.registry import register_product_tools
        register_product_tools(
            registry, work_dir=work_dir, tools_config=tools_cfg,
            media_exts=media_exts, sandbox_runner=sandbox,
            persistent_context_getter=lambda: context,
            session_id_getter=lambda: session_id,
            process_owner=session_id,
            permission_rules=_permission_rules,
)

    return _register, _assemble_child


def default_register_tools(work_dir: str, tools_cfg: dict, media_exts: Any,
                           sandbox: Any,
                           context_getter: Any = None,
                           session_id_getter: Any = None,
                           process_owner: str | None = None,
                           effective_policy: Any = None) -> Callable[[Any], None]:
    """默认工具集：产品工具面（沙箱由调用方创建注入——单注册语义）。

    0.8.0 审计 B3：沙箱创建收敛到 ProductRuntime 构造期（与 CLI 同源
    解析 + fail fast + 降级可见）；本函数只做注册，不再吞异常回退直连。
    2026-09-16（U2）：persistent 工具族收归 `register_product_tools` 单源
    ——context_getter 延迟绑定（装配后填充；None = 测试/裁剪面不注册）。
    2026-10-13（会话级工具状态接线）：新增 `session_id_getter`——服务面此前
    **完全没接线** ⇒ todo/goal 在服务面永不落盘（与 CLI 同源修复）。
    2026-10-13（F3）：本函数是 `default_tool_registrars` 的**单注册器投影**
    （需要子实例装配时用后者——两者共用同一工具名集合）。
    """
    return default_tool_registrars(
        work_dir, tools_cfg, media_exts, sandbox,
        context_getter=context_getter, session_id_getter=session_id_getter,
        process_owner=process_owner,
        effective_policy=effective_policy)[0]

# ============================================================================
# 组合委托的**公开面投影**（Phase 5 收尾）：Service 的公开方法/property 以同一
# 函数对象挂到 ProductRuntime 类上——`RuntimePort` 契约（dir/签名）保持不变，
# 私有状态与私有方法仍经 `__getattr__` 委托到 Service（零继承）。
# ============================================================================

def _delegate_public_surface(cls, services) -> None:
    for svc in services:
        for base in reversed(svc.__mro__):
            for name, obj in vars(base).items():
                if name.startswith("_") or name in vars(cls):
                    continue
                setattr(cls, name, obj)


_delegate_public_surface(ProductRuntime, (
    WorkspaceAssembler, SessionRuntime, CommandRuntime, CostRuntime,
    SessionLifecycle,
))
