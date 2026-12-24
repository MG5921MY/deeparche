"""goal —— **会话级目标状态机**（P3，产品层）。

定位（与相邻模块的边界）
------------------------
- **不是**"任务清单"：那是 `builtin/todo_tool.py`（细粒度步骤分解）。本模块管的是
  **带预算与治理闸门的目标态**——"这一轮该不该继续推进、还能花多少"这件事的
  **状态与预算**依据。
- **会话级（2026-10-12 R4 用户裁定）**：目标态**属于会话**——随 `/sessions resume` 恢复、
  随 `/fork` 复制、`/new` 开新会话即无目标。此前是**工作区级**（`<work_dir>/.deeparche/
  goal.json`）——那个落点**已废弃**（不做旧版本兼容），因为它让"另一个会话的目标"
  污染当前会话，且 `/new` 后仍可见（语义混淆）。
- **不进 messages**（与审批旁路同纪律）：目标态是**落盘状态**，不进 system 前缀
  ⇒ 缓存字节零变化。
- **不做唤醒**：唤醒由用户/命令面驱动（`/goal resume`）。本模块只负责"能不能继续"
  （硬闸门判定）——**零自动成本风险**。

数据模型（落点 `<sessions_dir>/<session_id>/.state/goal.json`——由 `product/orch/
session_store.py` 的旁路产物名册按目录整体携带；本模块只给 key `goal.json`）
------------------------------------------------------------------------------------
    {
      "id": "goal-20261010-213000-ab12cd",
      "text": "把 X 做完",                      # 模型/用户写入的目标正文
      "state": "active" | "paused" | "done",
      "budget": {"max_rounds": 0, "max_cost": 200.0, "max_no_progress": 20},
      "rounds_used": 3, "cost_used": 0.42,      # 累计（由 record_round 单入口累加）
      "no_progress_streak": 1,                  # 连续无进展轮数（硬闸门判据）
      "last_progress_at": 1791...,
      "pause_reason": "" | "manual" | "rounds" | "cost" | "no_progress",
      "wake_log": [{"at": ..., "by": "user", "note": "..."}],
      "created_at": ..., "updated_at": ...
    }

三条**硬闸门**（不是建议——越界即自动暂停，无需调用方自觉）
--------------------------------------------------------
**上限为 0 = 不限**（2026-10-19 用户裁定）——该键不参与判定。
1. 轮次上限：`budget.max_rounds > 0` 且 `rounds_used >= budget.max_rounds` ⇒ `paused("rounds")`
2. 成本上限：`budget.max_cost > 0` 且 `cost_used >= budget.max_cost`     ⇒ `paused("cost")`
3. 连续无进展：`budget.max_no_progress > 0` 且 `no_progress_streak >= budget.max_no_progress` ⇒ `paused("no_progress")`

同一时刻**仅 1 个活跃目标**：存在未完成目标（active/paused）时 `set_goal` **可见拒绝**
（必须先 `done` 结项，或继续推进/唤醒它——防止"多目标并行"把预算闸门摊薄）。

`resume` **不重置预算**：因轮次/成本越界而暂停的，必须**显式加预算**才能继续
（`/goal resume --rounds +5 --cost +2`）——否则"唤醒"就成了绕过成本闸门的后门；
`manual` / `no_progress` 暂停则直接解（后者顺带清零 streak，视为一次新的推进机会）。

计数口径（**调用方提供**，本模块不自己去读运行时）
--------------------------------------------------
`record_round(rounds=…, cost_delta=…, progressed=…)` 是**唯一计数入口**；驱动器从
`CostTracker.total_cost` / `turn_count` 取差值传入（口径单源在 `llm/pricing.py`），
"是否有进展"由调用方按既有客观信号判定（git 快照 diff 变更文件数 / todo 完成状态）。
`progressed=None` = 无法判定 ⇒ **不计 streak**（不猜测）。
"""

from __future__ import annotations

import json
import os
import time
import uuid
import warnings
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from deeparche.core.inject_texts import inject_text
from deeparche.core.state import InMemoryStateStore, StateStore

#: 状态 key（本工具在会话状态目录里的文件名 `goal.json`）
GOAL_STATE_KEY = "goal"

#: 默认内存 store 的**进程内共享表**（按 work_dir 键）。
#: 为什么必须共享：`GoalStore` 是**无状态薄壳**（每次操作新建实例——工具/命令/续跑各建一次）；
#: 若每个实例各建一个 `InMemoryStateStore`，则"写一个、读另一个"⇒ 默认内存下**状态根本不通**。
_MEM_STORES: dict[str, InMemoryStateStore] = {}


def _shared_memory_state(work_dir: str) -> InMemoryStateStore:
    """取（或建）该工作目录的**共享**内存 store（未注入落盘实现时的默认）。"""
    store = _MEM_STORES.get(work_dir)
    if store is None:
        store = InMemoryStateStore()
        _MEM_STORES[work_dir] = store
    return store


#: 本进程的**运行标记**（"每次 harness 启动生成"的**唯一落点**——F2 2026-10-13）。
#:
#: 为什么需要它：`run_mark` 此前**只由 `mark_runtime` 写** ⇒ 在
#: "上个进程建立 `active` 目标 → 退出 → 新进程恢复"这一**主场景**里，
#: 文件里的 `run_mark` 是**空串**，而 `mark_runtime` 的判据是
#: "非空且 ≠ 本次" ⇒ **短路不暂停** ⇒ 重启保护**从不触发**（而
#: `[tools.goal].auto_continue` 曾默认 true ⇒ 恢复后回合边界立即自动续跑烧预算；
#: 2026-10-19 用户裁定已改为默认 **false**）。
#: 现由 `GoalStore.save()` **每次落盘盖章** ⇒ `run_mark` 恒为"最后写它的进程"，
#: 判据恢复本意。（单测此前靠手工预写 `run_mark="run-old"` **自造前置**，
#: 掩盖了"生产路径不会建立该前置"——现改为直接跑真实路径。）
_RUN_MARK = f"run-{os.getpid()}-{int(time.time())}"


def current_run_mark() -> str:
    """本进程的运行标记（同进程恒定；`mark_runtime` 与 `GoalStore.save` 共用）。

    做成函数（而非直接读常量）是为了**可测**：单测模拟"另一个进程"时替换本函数
    即可，无需伪造文件内容。
    """
    return _RUN_MARK

# ---- 状态与暂停原因（单一来源；判定与展示共用）----
ACTIVE = "active"
PAUSED = "paused"
DONE = "done"
STATES = (ACTIVE, PAUSED, DONE)

PAUSE_MANUAL = "manual"
PAUSE_ROUNDS = "rounds"
PAUSE_COST = "cost"
PAUSE_NO_PROGRESS = "no_progress"
#: 重启保护（2026-10-11）：启动时发现"上次会话留下的 active" ⇒ 自动暂停（避免重启后失控续跑）
PAUSE_RESTART = "restart"
#: 模型请求结项但目标被锁定 ⇒ **降级为暂停**（把决定权交回用户；不消耗、不越权）
PAUSE_LOCKED_DONE = "locked_done_request"
PAUSE_REASONS = (PAUSE_MANUAL, PAUSE_ROUNDS, PAUSE_COST, PAUSE_NO_PROGRESS,
                 PAUSE_RESTART, PAUSE_LOCKED_DONE)

#: 预算缺省（**保守**——目标是"要花钱让 harness 自己接着跑"的能力，默认值必须小）。
#: 2026-10-11（用户裁定 C）：**值单源在 `config.DEFAULTS["goal"]`**（声明配置）——
#: 此处只是它的镜像（供"旧 goal.json 缺字段"的兜底）；用户可在 toml `[tools.goal]` 覆盖。
try:
    from deeparche.product.orch.config import DEFAULTS as _CFG_DEFAULTS
    _DEFAULT_GOAL_CFG: dict = dict(_CFG_DEFAULTS.get("goal") or {})
except Exception:                                            # noqa: BLE001
    _DEFAULT_GOAL_CFG = {}

# 2026-10-19（用户裁定）：取"更宽"档——max_rounds 0 = 不限；成本 200；无进展 20
DEFAULT_MAX_ROUNDS = int(_DEFAULT_GOAL_CFG.get("max_rounds", 0))
DEFAULT_MAX_COST = float(_DEFAULT_GOAL_CFG.get("max_cost", 200.0))
DEFAULT_MAX_NO_PROGRESS = int(_DEFAULT_GOAL_CFG.get("max_no_progress", 20))

#: `[tools.goal]` 的键与取值域（读取校验单源；未知键忽略——与 DEFAULTS 基线一致）
GOAL_CFG_KEYS = ("max_rounds", "max_cost", "max_no_progress", "on_restart", "inject",
                 "auto_continue", "continue_interval_s", "inject_text_max")
ON_RESTART_VALUES = ("pause", "keep")


def resolve_goal_config(tools_config: dict | None = None) -> dict:
    """`[tools.goal]` 配置（**读取单源**：toml 节覆盖 + `config.DEFAULTS["goal"]` 代码基线）。

    为什么要有：默认预算此前硬编码在本模块 ⇒ 用户无法声明自己的默认值；现在默认值走
    **声明配置**，而**模型经工具传的值只能收紧**（见 `set_goal` 的 `by` 校验）。
    """
    out = dict(_DEFAULT_GOAL_CFG) or {
        "max_rounds": DEFAULT_MAX_ROUNDS, "max_cost": DEFAULT_MAX_COST,
        "max_no_progress": DEFAULT_MAX_NO_PROGRESS,
        "on_restart": "pause", "inject": True, "auto_continue": False}
    raw = (tools_config or {}).get("goal")
    if isinstance(raw, dict):
        for key in GOAL_CFG_KEYS:
            val = raw.get(key)
            if val is None:
                continue
            try:
                if key in ("max_rounds", "max_no_progress", "continue_interval_s",
                           "inject_text_max"):
                    out[key] = int(val)
                elif key == "max_cost":
                    out[key] = float(val)
                elif key in ("inject", "auto_continue"):
                    out[key] = bool(val)
                elif key == "on_restart" and str(val) in ON_RESTART_VALUES:
                    out[key] = str(val)
            except (TypeError, ValueError):
                continue          # 非法值 ⇒ 保持基线（不炸；配置面守卫另有覆盖）
    if not bool(out.get("inject", True)) and bool(out.get("auto_continue", False)):
        # G-09：不注入却自动续跑 = 模型看不到目标却持续烧预算；拒绝组合。
        warnings.warn(
            "[tools.goal] inject=false 与 auto_continue=true 互斥——已关闭自动续跑",
            RuntimeWarning, stacklevel=2)
        out["auto_continue"] = False
    return out

#: 唤醒记录上限（有界——防无限增长）
WAKE_LOG_MAX = 50


class GoalError(Exception):
    """目标操作被拒（**可见**原因——调用方直接展示给用户/模型，不静默）。"""


def validate_budget(**values: Any) -> None:
    """预算/增量统一校验：负数**拒绝**（不 clamp、不静默）。"""
    for key, value in values.items():
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise GoalError(f"{key} 取值非法：{value!r}") from exc
        if number < 0:
            raise GoalError(f"{key} 不能为负数：{value!r}")


@dataclass
class Goal:
    """会话级目标（可变——状态机就地更新；序列化格式即契约）。"""

    id: str
    text: str
    state: str = ACTIVE
    budget: dict = field(default_factory=lambda: {
        "max_rounds": DEFAULT_MAX_ROUNDS,
        "max_cost": DEFAULT_MAX_COST,
        "max_no_progress": DEFAULT_MAX_NO_PROGRESS})
    rounds_used: int = 0
    cost_used: float = 0.0
    #: 上次记账时的**会话累计成本**快照（`record_round(cost_total=…)` 用它算增量——
    #: 成本口径单源在 `CostTracker.total_cost`，本模块只记差值，不自己读运行时）。
    cost_mark: float = 0.0
    no_progress_streak: int = 0
    last_progress_at: float | None = None
    pause_reason: str = ""
    wake_log: list = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    # ---- 锁定（2026-10-11 用户裁定）：锁定后**只有用户**能修改/变更/关闭目标
    # （**暂停与继续推进不受限**）。缺省 = 未锁定（旧文件兼容——安全默认：不锁）。
    locked: bool = False
    locked_at: float | None = None
    locked_by: str = ""
    #: 上次写入时的**运行标记** = **最后写这个文件的进程**（`GoalStore.save` 每次
    #: 盖章，来源 `current_run_mark()`）——"重启保护"依据：恢复时若 `active` 且
    #: `run_mark` ≠ 本进程标记 ⇒ 自动暂停（见 `mark_runtime`）。
    run_mark: str = ""

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise GoalError(f"非法状态 {self.state!r}——应为 {STATES}")
        if self.pause_reason and self.pause_reason not in PAUSE_REASONS:
            raise GoalError(f"非法暂停原因 {self.pause_reason!r}——应为 {PAUSE_REASONS}")

    # ---- 预算读取（缺省兜底——旧文件/手写文件缺字段不炸）----
    def budget_of(self, key: str, default: Any) -> Any:
        raw = self.budget.get(key)
        try:
            return type(default)(raw) if raw is not None else default
        except (TypeError, ValueError):
            return default

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str | bytes) -> "Goal":
        data = json.loads(raw)
        known = {f for f in cls.__dataclass_fields__}            # noqa: SLF001
        return cls(**{k: v for k, v in data.items() if k in known})

    @staticmethod
    def new_id() -> str:
        return f"goal-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


# ---- 硬闸门（判定单源：工具/命令/记录三处共用同一函数）----

def gate_reason(goal: Goal | None) -> str | None:
    """越界判定（`None` = 未越界）。**只判 active**——paused/done 本就不再推进。

    **上限为 0 = 不限**（2026-10-19 用户裁定）——该键不参与判定：否则
    `rounds_used >= 0` 恒真 ⇒ 目标一建立就立刻暂停。
    """
    if goal is None or goal.state != ACTIVE:
        return None
    _rounds = goal.budget_of("max_rounds", DEFAULT_MAX_ROUNDS)
    if _rounds > 0 and goal.rounds_used >= _rounds:
        return PAUSE_ROUNDS
    _cost = goal.budget_of("max_cost", DEFAULT_MAX_COST)
    if _cost > 0 and goal.cost_used >= _cost:
        return PAUSE_COST
    _streak = goal.budget_of("max_no_progress", DEFAULT_MAX_NO_PROGRESS)
    if _streak > 0 and goal.no_progress_streak >= _streak:
        return PAUSE_NO_PROGRESS
    return None


# ---- 落盘（原子写 + 只读容错）----

class GoalStore:
    """目标态存储 + **配置读取**（`[tools.goal]` 节）。

    **状态经 `core.state.StateStore` 读写**（2026-10-12 会话化）：
    - 注入的 `state` = 会话级策略（`product/tools/_state.py` 的 `ToolStateStore`，
      落点 `<sessions_dir>/<sid>/.state/goal.json`）——由装配期注入、运行期取（延迟绑定）；
    - **未注入 ⇒ 内存**（`InMemoryStateStore`）＝底座**默认不落盘**的语义；
    - 旧工作区级落点 `<work_dir>/.deeparche/goal.json` **已废弃**（用户裁定：不做旧版本兼容，
      直接切到最新设计）。

    **未接线时的语义边界**（F10 2026-10-13——写清楚，不是缺陷）：内存兜底按
    `work_dir` 共享（`_shared_memory_state`——`GoalStore` 是无状态薄壳，每个操作新建
    实例，不共享则"写一个读另一个"根本不通）。该模式**没有"会话"概念** ⇒
    同进程内 `/new` 仍看得到上一个会话的目标（仅进程内、进程退出即失）。
    产品的真实面（CLI / 服务面）**总是**注入会话级 state（`register_product_tools`
    的 `session_id_getter` 接线）⇒ 走不到这条兜底。
    """

    def __init__(self, work_dir: str | os.PathLike[str], *,
                 tools_config: dict | None = None,
                 state: "StateStore | None" = None) -> None:
        self.work_dir = str(work_dir)
        self._tools_config = tools_config
        self._state = state if state is not None else _shared_memory_state(self.work_dir)
        self._cfg: dict | None = None

    @property
    def path(self) -> Path | None:
        """状态落点（仅用于展示；内存实现 ⇒ `None`——**默认不落盘**）。"""
        path_for = getattr(self._state, "path_for", None)
        return path_for(GOAL_STATE_KEY) if callable(path_for) else None

    @property
    def goal_cfg(self) -> dict:
        """`[tools.goal]` 配置（惰性解析一次；不读 TOML）。"""
        if self._cfg is None:
            self._cfg = resolve_goal_config(self._tools_config)
        return self._cfg

    def load(self) -> Goal | None:
        """读目标；**无状态 ⇒ None**；内容损坏 ⇒ `GoalError`（可见——不装作没目标）。"""
        try:
            data = self._state.read(GOAL_STATE_KEY)
        except Exception as exc:                                     # noqa: BLE001
            raise GoalError(f"目标状态无法读取（{exc}）") from exc
        if data is None:
            return None
        try:
            return Goal.from_json(json.dumps(data, ensure_ascii=False))
        except GoalError:
            raise
        except Exception as exc:                                     # noqa: BLE001
            raise GoalError(f"目标状态文件无法解析（{exc}）") from exc

    def save(self, goal: Goal) -> Path | None:
        """写目标（经注入的 `StateStore`；内存实现 ⇒ 进程内，**不落盘**）。

        **盖章**（F2 2026-10-13）：落盘前把 `run_mark` 写成本进程的运行标记
        （`current_run_mark()`）——"上次写入时的运行标记"因此恒为**最后写它的进程**
        ⇒ 重启保护（`mark_runtime`）的判据恢复本意（详见 `current_run_mark` 说明）。
        """
        goal.updated_at = time.time()
        goal.run_mark = current_run_mark()
        try:
            self._state.write(GOAL_STATE_KEY, asdict(goal))
        except Exception as exc:                                     # noqa: BLE001
            raise GoalError(f"目标状态无法保存（{exc}）") from exc
        return self.path


# ---- 状态机操作（每个都返回 Goal；被拒则 raise GoalError）----

def set_goal(store: GoalStore, text: str, *, by: str = "user",
             max_rounds: int | None = None,
             max_cost: float | None = None,
             max_no_progress: int | None = None,
             cost_total: float | None = None) -> Goal:
    """建立新目标。**已有未完成目标 ⇒ 拒绝**（同一时刻仅 1 个活跃目标）。

    `by`：调用方身份（`"user"` = 命令面 / `"agent"` = 工具面）——**锁定的**未完成
    目标不允许被替换（用户裁定"锁定后模型不得变更"）。
    """
    body = str(text or "").strip()
    if not body:
        raise GoalError("目标正文不能为空")
    validate_budget(max_rounds=max_rounds, max_cost=max_cost,
                    max_no_progress=max_no_progress, cost_total=cost_total)
    cur = store.load()
    if cur is not None and cur.state != DONE:
        if cur.locked:
            _guard_locked(cur, actor=by, action="替换目标（建立新目标）")
        raise GoalError(f"已有未完成目标 {cur.id} （state={cur.state}）——"
                        f"请先 `/goal complete` 结束，或继续推进/唤醒它")
    cfg = store.goal_cfg
    limit = {"max_rounds": int(cfg["max_rounds"]), "max_cost": float(cfg["max_cost"]),
             "max_no_progress": int(cfg["max_no_progress"])}
    validate_budget(max_rounds=limit["max_rounds"], max_cost=limit["max_cost"],
                    max_no_progress=limit["max_no_progress"])
    want = {"max_rounds": max_rounds, "max_cost": max_cost,
            "max_no_progress": max_no_progress}
    if str(by) != "user":
        # **模型（工具面）只能收紧**（2026-10-11 用户裁定 C）——放宽预算仍需用户命令面。
        # 上限为 0 = 不限（2026-10-19 用户裁定）：无上限可言 ⇒ 该键跳过校验
        # （否则 `val > 0` 恒被拒，工具连"不限"都传不了）。
        for key, val in want.items():
            _cap = float(limit[key])
            if _cap <= 0:
                continue
            if val is not None and float(val) > _cap:
                raise GoalError(
                    f"{key}={val} 超过配置上限 {limit[key]}——**模型只能收紧预算**"
                    f"（放宽请由用户：`/goal set` 带 `--{key.replace('max_', '')}"
                    f"{'-' if key == 'max_no_progress' else ''} N`）")
    goal = Goal(id=Goal.new_id(), text=body,
                budget={"max_rounds": int(want["max_rounds"] if want["max_rounds"]
                                          is not None else limit["max_rounds"]),
                        "max_cost": float(want["max_cost"] if want["max_cost"]
                                          is not None else limit["max_cost"]),
                        "max_no_progress": int(want["max_no_progress"]
                                               if want["max_no_progress"] is not None
                                               else limit["max_no_progress"])})
    if cost_total is not None:
        goal.cost_mark = float(cost_total)
    store.save(goal)
    _wake(goal, by=by, note="建立目标")
    store.save(goal)
    return goal


def pause(store: GoalStore, *, reason: str = PAUSE_MANUAL, note: str = "",
          by: str = "") -> Goal:
    """暂停（手动或闸门触发；`done` 状态不可暂停）。

    **不受锁定限制**（用户裁定"暂停应当允许"）。`by` 空 = 按来源推断
    （闸门自动暂停 ⇒ `harness`；手动 ⇒ `user`）；工具面显式传 `"agent"` 以记准身份。
    """
    goal = _require(store)
    if goal.state == DONE:
        raise GoalError(f"目标 {goal.id} 已结项——不可暂停")
    if reason not in PAUSE_REASONS:
        raise GoalError(f"非法暂停原因 {reason!r}——应为 {PAUSE_REASONS}")
    goal.state = PAUSED
    goal.pause_reason = reason
    _wake(goal, by=by or ("harness" if reason != PAUSE_MANUAL else "user"),
          note=note or f"暂停（{reason}）")
    store.save(goal)
    return goal


def resume(store: GoalStore, *, by: str = "user", add_rounds: int = 0,
           add_cost: float = 0.0, note: str = "",
           cost_total: float | None = None) -> Goal:
    """唤醒继续。**不重置预算**——因轮次/成本越界而暂停者必须显式加预算。"""
    validate_budget(add_rounds=add_rounds, add_cost=add_cost,
                    cost_total=cost_total)
    goal = _require(store)
    if goal.state == DONE:
        raise GoalError(f"目标 {goal.id} 已结项——要新目标请用 `goal_set`")
    if goal.state == ACTIVE:
        raise GoalError(f"目标 {goal.id} 已是 active——无需唤醒")
    if add_rounds:
        goal.budget["max_rounds"] = goal.budget_of("max_rounds",
                                                  DEFAULT_MAX_ROUNDS) + int(add_rounds)
    if add_cost:
        goal.budget["max_cost"] = goal.budget_of("max_cost", DEFAULT_MAX_COST) + float(add_cost)
    if goal.pause_reason in (PAUSE_ROUNDS, PAUSE_COST) and not (add_rounds or add_cost):
        raise GoalError(f"目标因「{goal.pause_reason}」越界暂停——唤醒需显式加预算："
                        f"`/goal resume --rounds +N` / `--cost +M`（防绕过成本闸门）")
    was = goal.pause_reason
    goal.state = ACTIVE
    goal.pause_reason = ""
    if was == PAUSE_NO_PROGRESS:
        goal.no_progress_streak = 0          # 显式唤醒 = 一次新的推进机会
    if cost_total is not None:
        goal.cost_mark = float(cost_total)   # 暂停期成本不计入下一次目标预算
    _wake(goal, by=by, note=note or "唤醒继续")
    store.save(goal)
    return goal


def finish(store: GoalStore, *, by: str = "user", note: str = "") -> Goal:
    """结项（`done`）——此后不再有"待唤醒"语义。

    **受锁定守卫**（用户裁定"锁定后模型不得关闭"）：锁定目标仅用户可结项。
    `done` 是终态：自动清空 lock 元数据（`done` 后不再需要锁定）；
    重复 complete 幂等，不追加 wake_log。
    """
    goal = _require(store)
    _guard_locked(goal, actor=by, action="结项（关闭目标）")
    if goal.state == DONE:
        if goal.locked or goal.locked_at or goal.locked_by:
            goal.locked = False
            goal.locked_at = None
            goal.locked_by = ""
            store.save(goal)
        return goal
    goal.state = DONE
    goal.pause_reason = ""
    goal.locked = False
    goal.locked_at = None
    goal.locked_by = ""
    _wake(goal, by=by, note=note or "标记完成")
    store.save(goal)
    return goal


def lock(store: GoalStore, *, by: str = "user", note: str = "") -> Goal:
    """**锁定目标**（2026-10-11 用户裁定：防 agent 幻觉改动长期目标）。

    锁定后模型**不得**修改正文 / 替换目标 / 关闭目标；**暂停与继续推进不受限**。
    本操作**只在命令面暴露**（工具面不提供 lock/unlock）⇒ 模型天然无法解锁。
    """
    goal = _require(store)
    if goal.state == DONE:
        raise GoalError(f"目标 {goal.id} 已结项——锁定无意义")
    if goal.locked:
        raise GoalError(f"目标 {goal.id} 已被锁定（{goal.locked_by or 'user'}）")
    goal.locked = True
    goal.locked_at = time.time()
    goal.locked_by = str(by or "user")
    _wake(goal, by=by, note=note or "锁定目标（模型不得修改/变更/关闭）")
    store.save(goal)
    return goal


def unlock(store: GoalStore, *, by: str = "user", note: str = "") -> Goal:
    """解除锁定（用户操作——工具面不提供）。"""
    goal = _require(store)
    if not goal.locked:
        raise GoalError(f"目标 {goal.id} 当前未锁定——无需解锁")
    goal.locked = False
    goal.locked_at = None
    goal.locked_by = ""
    _wake(goal, by=by, note=note or "解除锁定")
    store.save(goal)
    return goal


def update_text(store: GoalStore, text: str, *, by: str = "user",
                note: str = "") -> Goal:
    """修改目标**正文**（实现过程微调；模型侧经 `goal_update` 工具，用户侧经 `/goal update`）。

    - **受锁定守卫**（用户裁定"锁定后模型不得修改"）；
    - **只能改正文**——预算仍属用户（工具面不提供预算参数，命令面 `--rounds/--cost` 只在 set/resume）；
    - 已结项 ⇒ 拒绝；空正文 ⇒ 拒绝。
    """
    goal = _require(store)
    _guard_locked(goal, actor=by, action="修改目标正文")
    if goal.state == DONE:
        raise GoalError(f"目标 {goal.id} 已结项——不可修改（要新目标请用 `goal_set`）")
    body = str(text or "").strip()
    if not body:
        raise GoalError("目标正文不能为空")
    if body == goal.text:
        raise GoalError("新正文与当前一致——无需修改")
    old = goal.text
    goal.text = body
    _wake(goal, by=by,
          note=note or f"修改目标正文（原：{old[:40]}{'…' if len(old) > 40 else ''}）")
    store.save(goal)
    return goal


def record_round(store: GoalStore, *, rounds: int = 1,
                 cost_delta: float | None = None,
                 cost_total: float | None = None,
                 progressed: bool | None = None) -> Goal:
    """回合收口计数（**唯一入口**）+ **无条件**应用硬闸门。

    `progressed`：`True` = 本轮有客观进展（清零 streak）；`False` = 无进展（+1）；
    `None` = 无法判定（**不计**，不猜测）。

    成本两种传法（口径单源都在调用方）：
    - `cost_total`：**会话累计成本**（`CostTracker.total_cost`）——本模块用
      `cost_mark` 算增量并更新快照，调用方不必自己记基线（推荐）；
    - `cost_delta`：直接给增量（测试/嵌入方用）。
    """
    validate_budget(rounds=rounds, cost_delta=cost_delta, cost_total=cost_total)
    goal = _require(store)
    if goal.state != ACTIVE:
        raise GoalError(f"目标 {goal.id} 当前状态={goal.state}"
                        + (f"（暂停原因={goal.pause_reason}）" if goal.pause_reason else "")
                        + "——只有 active 才记回合（继续请先 `/goal resume`）")
    goal.rounds_used += int(rounds)
    if cost_total is not None:
        total = float(cost_total)
        delta = total - float(goal.cost_mark or 0.0)
        if delta < 0:
            raise GoalError(
                f"cost_total={total} 小于目标成本基线 {goal.cost_mark}——"
                "成本源不可回退（不猜测/不 clamp）")
        goal.cost_used += delta
        goal.cost_mark = total
    elif cost_delta is not None:
        goal.cost_used += float(cost_delta)
    if progressed is True:
        goal.no_progress_streak = 0
        goal.last_progress_at = time.time()
    elif progressed is False:
        goal.no_progress_streak += 1
    reason = gate_reason(goal)
    if reason is not None:                    # 硬闸门：越界即暂停（调用方不必自觉）
        goal.state = PAUSED
        goal.pause_reason = reason
        _wake(goal, by="harness", note=f"闸门自动暂停（{reason}）")
    store.save(goal)
    return goal


#: 注入段标记（**每轮替换不堆叠**的唯一判据——`remove_persistent` 按它匹配）
INJECT_MARK_START = "<!-- goal-start -->"
INJECT_MARK_END = "<!-- goal-end -->"

#: `goal_inject` 的**内置默认模板**（键集单源 `core.inject_texts.INJECT_MESSAGE_KEYS`）。
#:
#: 为什么是**多行单键**（而不是每行一个键）：注入段在语义上是**一段**
#: （`INJECT_MARK_START/END` 之间整段替换），拆键会逼覆盖方在 4 个键里各写半句、
#: 且任缺一个就"半截生效"（段内风格/口径立刻不一致）；单键含换行 ⇒ 覆盖方一眼
#: 看到整段、可整段重排。可读性由这里的内置默认承担（逐字等于改造前的输出）。
#:
#: 占位符（**动态值必须保留**，否则该信息对模型消失——覆盖是"改写"不是"删信息"）：
#:
#:     {id} {state} {pause} {rounds} {max_rounds} {max_rounds_text}
#:     {cost} {max_cost} {max_cost_text} {streak} {max_streak}
#:     {max_streak_text} {body}
#:
#: `{pause}` 是**条件片段**：有暂停原因时为 `（暂停原因=…）`、否则为空串——
#: 由 `render_inject` 渲染好再填入，覆盖方只需把它摆回原位置，**不必自己写条件**
#: （默认输出因此逐字节不变）。`{cost}` 的 `:.4f` 是默认输出口径，可改精度。
#: 字面花括号须写成 `{{` `}}`（`str.format` 语义——与 `[prompts]` 其它模板同约定）。
#: 标记 `INJECT_MARK_START/END` 是**协议**（每轮靠它替换同段）⇒ 不进模板、不可配。
GOAL_INJECT_TEMPLATE = (
    "[目标] id={id} 状态={state}{pause}\n"
    "预算：轮次 {rounds}/{max_rounds_text}｜成本 {cost:.4f}/{max_cost_text}"
    "｜连续无进展 {streak}/{max_streak_text}\n"
    "目标：{body}\n"
    "继续规则：推进该目标；每轮结束按**实际进展**记账（有/无进展）；"
    "预算越界会自动暂停；用户可 `/goal pause` 停止"
)

#: paused 是**终止块**（不是普通状态行）：模型必须明确知道不要继续推进。
#: done 是终态，但**不投影**：complete 后移除目标段，避免“已结束”持续占用上下文。
GOAL_PAUSED_TEMPLATE = (
    "[目标] id={id} 状态=paused{pause}\n"
    "预算：轮次 {rounds}/{max_rounds_text}｜成本 {cost:.4f}/{max_cost_text}"
    "｜连续无进展 {streak}/{max_streak_text}\n"
    "目标：{body}\n"
    "已暂停：**不得继续推进该目标**；普通消息不会恢复目标；"
    "恢复用 `/goal resume`"
)


def _limit_text(value: Any) -> str:
    """预算上限显示：0/负数 = 不限（不显示 0/0）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "不限"
    return "不限" if number <= 0 else str(value)


def _budget_label(value: Any) -> str:
    """describe 的上限标签（正数保留 ≤N；0 = 不限）。"""
    text = _limit_text(value)
    return "不限" if text == "不限" else f"≤{text}"


def _inject_values(goal: Goal, *, text_max: int | None = None,
                   cfg: dict | None = None) -> dict:
    """active/paused 投影的公共占位符值（**单源**；done 不投影）。"""
    limit = int(text_max if text_max is not None
                else (cfg or {}).get("inject_text_max", 400))
    body = goal.text if limit <= 0 or len(goal.text) <= limit else goal.text[:limit] + "…"
    max_rounds = goal.budget_of("max_rounds", DEFAULT_MAX_ROUNDS)
    max_cost = goal.budget_of("max_cost", DEFAULT_MAX_COST)
    max_streak = goal.budget_of("max_no_progress", DEFAULT_MAX_NO_PROGRESS)
    return {
        "id": goal.id,
        "state": goal.state,
        "pause": (f"（暂停原因={goal.pause_reason}）" if goal.pause_reason else ""),
        "rounds": goal.rounds_used,
        "max_rounds": max_rounds,
        "max_rounds_text": _limit_text(max_rounds),
        "cost": goal.cost_used,
        "max_cost": max_cost,
        "max_cost_text": _limit_text(max_cost),
        "streak": goal.no_progress_streak,
        "max_streak": max_streak,
        "max_streak_text": _limit_text(max_streak),
        "body": body,
    }


def _with_markers(segment: str) -> str:
    return "\n".join([INJECT_MARK_START, segment, INJECT_MARK_END])


def render_inject(goal: Goal, *, text_max: int | None = None,
                  cfg: dict | None = None,
                  inject_messages: dict | None = None) -> str:
    """active 目标的注入段（**与 `describe` 同源渲染**——不写第二份文案）。

    用途：`goal_projection.reconcile` 在 active 状态写 user 前缀；
    经 `ContextManager.inject_persistent(level="user")` 注入 ⇒ system 零触碰，
    且每轮**替换**同一标记段（不堆叠）。

    `text_max`：目标正文最大**字数**（缺省取 `[tools.goal].inject_text_max`）。**可配**——
    避免固定值限制工具能力；同时每轮注入都进 user 前缀，过大将持续占用 token。

    `inject_messages`：`[prompts].inject_messages` 解析结果（None = 未配置 ⇒
    `GOAL_INJECT_TEMPLATE` 内置默认）。**由调用方显式传入**——本模块不自己读配置
    （读取入口单一）。整段文案经 `core.inject_texts.inject_text` 取（**唯一入口**）；
    标记与占位符契约见 `GOAL_INJECT_TEMPLATE`。
    """
    segment = inject_text(inject_messages, "goal_inject",
                          GOAL_INJECT_TEMPLATE).format(
        **_inject_values(goal, text_max=text_max, cfg=cfg))
    return _with_markers(segment)


def render_paused(goal: Goal, *, text_max: int | None = None,
                  cfg: dict | None = None,
                  inject_messages: dict | None = None) -> str:
    """paused 的**终止块**（不得继续推进；普通消息不恢复）。"""
    segment = inject_text(inject_messages, "goal_pause",
                          GOAL_PAUSED_TEMPLATE).format(
        **_inject_values(goal, text_max=text_max, cfg=cfg))
    return _with_markers(segment)


def render_block(goal: Goal | None, *, text_max: int | None = None,
                 cfg: dict | None = None,
                 inject_messages: dict | None = None) -> str | None:
    """按状态选择唯一投影文本；`None` = 无块（调用方移除旧块）。

    `done` 与 `none` 一样返回 `None`：终态不再持续注入；状态仍由
    `goal.json` + `/goal status` 可查。`paused` 保留终止块。
    """
    if goal is None or goal.state == DONE:
        return None
    if goal.state == ACTIVE:
        return render_inject(goal, text_max=text_max, cfg=cfg,
                             inject_messages=inject_messages)
    if goal.state == PAUSED:
        return render_paused(goal, text_max=text_max, cfg=cfg,
                             inject_messages=inject_messages)
    raise GoalError(f"非法目标状态 {goal.state!r}")


def mark_runtime(store: GoalStore,
                 cost_total: float | None = None) -> tuple[Goal | None, str]:
    """**运行标记 + 重启保护**（2026-10-11 用户裁定；F2 2026-10-13 修判据）。

    `active` 且 `run_mark` 非空且 ≠ 本进程标记 ⇒ 说明"上次会话未收口"⇒ 按
    `[tools.goal].on_restart` 自动 `pause(reason=restart)`（默认）并返回可见提示；
    `keep` ⇒ 只更新标记。其余状态（paused/done/无目标）⇒ 只更新标记。

    标记来源 = `current_run_mark()`（**本进程**），不再由调用方传入：判据必须与
    `GoalStore.save()` 的盖章同源，否则两边各造一个标记就永远比不中（原缺陷）。

    Returns:
        `(goal | None, 可见提示)`——提示为空串表示无需展示。
    """
    validate_budget(cost_total=cost_total)
    mark = current_run_mark()
    goal = store.load()
    if goal is None:
        return None, ""
    on_restart = str(store.goal_cfg.get("on_restart", "pause"))
    if goal.state == ACTIVE and goal.run_mark and goal.run_mark != mark \
            and on_restart == "pause":
        pause(store, reason=PAUSE_RESTART, by="harness",
              note="上次会话未结束（重启保护）")
        current = store.load()
        if cost_total is not None and current is not None:
            current.cost_mark = float(cost_total)
            store.save(current)
        return current, ("检测到上次会话未收口的目标——已自动暂停（重启保护）；"
                         "`/goal resume` 继续")
    if cost_total is not None:
        goal.cost_mark = float(cost_total)
        store.save(goal)
    elif goal.run_mark != mark:
        store.save(goal)              # 盖章（`save` 写本进程标记）
    return goal, ""


def request_finish(store: GoalStore, *, by: str = "user", note: str = "") -> Goal:
    """**请求结项**：锁定态下由**非用户**发起 ⇒ **降级为暂停**（2026-10-11 用户裁定）。

    为什么：锁定后模型不得关闭目标，但"可见拒绝 + 反复重试"没有意义；降级为暂停 =
    "模型想收尾 ⇒ 先停住，把决定权交回用户"（暂停本就是**允许**动作 ⇒ 不越权、零消耗）。
    用户侧（`by="user"`）不受限 ⇒ 直接结项。
    """
    goal = _require(store)
    if goal.locked and str(by) != "user":
        return pause(store, reason=PAUSE_LOCKED_DONE, by=by,
                     note=note or "模型请求结项（目标已被用户锁定）——交回用户决定")
    return finish(store, by=by, note=note)


def describe(goal: Goal | None, *, cfg: dict) -> str:
    """人类可读多行摘要（命令面与工具面共用同一渲染——展示单源）。

    `cfg`：**必填**的 `[tools.goal]` 生效配置（`store.goal_cfg`）；
    不提供模块默认值，禁止用缺省伪造 manual。
    """
    if goal is None:
        return "（无目标）"
    if goal.state == DONE:
        # B9：done 是终态，status 只展示终态（不再带 paused/lock/预算活状态）。
        return f"id={goal.id}  状态=done\n目标：{goal.text}"
    policy = "auto" if bool(cfg.get("auto_continue", False)) else "manual"
    lines = [f"id={goal.id}  状态={goal.state}"
             + (f"（暂停原因={goal.pause_reason}）" if goal.pause_reason else ""),
             f"续跑策略：{policy}（"
             + ("auto_continue=true：回合结束后可自动起下一回合"
                if policy == "auto" else
                "auto_continue=false：回合结束等待用户输入")
             + "）",
             ("锁定：是（用户"
              + (f" @{_ts(goal.locked_at)}" if goal.locked_at else "")
              + "）——模型不得修改/变更/关闭（暂停与推进不受限）")
             if goal.locked else "锁定：否",
             f"目标：{goal.text}",
             f"预算：轮次 {_budget_label(goal.budget_of('max_rounds', DEFAULT_MAX_ROUNDS))}"
             f"（已用 {goal.rounds_used}）、"
             f"成本 {_budget_label(goal.budget_of('max_cost', DEFAULT_MAX_COST))}"
             f"（已用 {goal.cost_used:.4f}）、连续无进展 "
             f"{_budget_label(goal.budget_of('max_no_progress', DEFAULT_MAX_NO_PROGRESS))}"
             f"（当前 {goal.no_progress_streak}）"]
    reason = gate_reason(goal)
    if reason:
        lines.append(f"⚠ 已越界（{reason}）——本状态机已暂停；继续需 `/goal resume`"
                     + ("（并显式加预算）" if reason in (PAUSE_ROUNDS, PAUSE_COST) else ""))
    elif goal.state == PAUSED:
        # 已暂停：把"怎么继续"直接写出来（尤其是闸门自动暂停的两种——需显式加预算）
        lines.append("继续需 `/goal resume`" + (
            "（因轮次/成本越界自动暂停——须显式加预算：`--rounds +N` / `--cost +M`）"
            if goal.pause_reason in (PAUSE_ROUNDS, PAUSE_COST) else ""))
    if goal.wake_log:
        last = goal.wake_log[-1]
        lines.append(f"最近唤醒：{last.get('by')} @{_ts(last.get('at'))}  {last.get('note','')}")
    return "\n".join(lines)


# ---- 内部 ----

def _require(store: GoalStore) -> Goal:
    goal = store.load()
    if goal is None:
        raise GoalError("当前没有目标——先用 `goal_set` 建立")
    return goal


def _guard_locked(goal: Goal, *, actor: str, action: str) -> None:
    """**锁定守卫**（权限判定单源，2026-10-11 用户裁定）。

    锁定后**只有用户**能**修改 / 变更 / 关闭**目标（防 agent 幻觉改动长期目标）；
    **暂停与继续推进不受限**（用户明确要求暂停必须可用；锁定不是"冻结执行"）。

    `actor`：`"user"`（命令面）/ `"agent"`（工具面）——由调用方显式传入，
    工具面**不得**省略（省略即按 user 记 ⇒ 锁定会被绕过——这正是本次修掉的缺陷）。
    """
    if goal.locked and str(actor) != "user":
        raise GoalError(
            f"目标 {goal.id} 已被用户锁定（{goal.locked_by or 'user'}）——{action}被禁止"
            "（模型不得修改/变更/关闭锁定目标；**暂停与继续推进不受限**；"
            "解除锁定请由用户执行 `/goal unlock`）")


def _wake(goal: Goal, *, by: str, note: str) -> None:
    goal.wake_log.append({"at": time.time(), "by": str(by), "note": str(note)})
    del goal.wake_log[:-WAKE_LOG_MAX]          # 有界


def _ts(at: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(at)))
    except (TypeError, ValueError):
        return "?"


__all__ = [
    "ACTIVE", "PAUSED", "DONE", "STATES",
    "PAUSE_MANUAL", "PAUSE_ROUNDS", "PAUSE_COST", "PAUSE_NO_PROGRESS",
    "PAUSE_REASONS", "DEFAULT_MAX_ROUNDS", "DEFAULT_MAX_COST",
    "DEFAULT_MAX_NO_PROGRESS", "Goal", "GoalError", "GoalStore",
    "gate_reason", "set_goal", "pause", "resume", "finish", "record_round",
    "lock", "unlock", "update_text", "resolve_goal_config", "GOAL_CFG_KEYS",
    "mark_runtime", "request_finish", "render_inject",
    "render_paused", "render_block",
    "INJECT_MARK_START", "INJECT_MARK_END", "GOAL_INJECT_TEMPLATE",
    "GOAL_PAUSED_TEMPLATE",
    "PAUSE_RESTART", "PAUSE_LOCKED_DONE",
    "describe", "validate_budget",
]
