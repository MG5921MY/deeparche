"""approval_api —— 审批的**统一契约 / 注册点 / 跨进程总线**（T3-P1，产品层）。

定位（分层，职责分离）
----------------------
- `core/permission.py`：**纯函数**（Resource / Rule / evaluate）——内核零知识；
- `core/loop.py`：`safety_checker → "ask"` ⇒ `yield confirm_request`（生成器挂起）
  ——**只有工具审批**在内核；命令确认是产品层的**同步回调**（`CommandContext.confirm`），
  内核对它零知识；
- **本模块（产品层）**：**"怎么问人 / 谁来回话 / 怎么答"的唯一契约与注册点**。
  展示实现（CLI 弹窗 / 飞书卡片 / reviewer / 命令式）各自实现 `ApprovalPresenter`，
  **不再各造一套 request/decision/审计**。
- **两类请求共用一个契约与一条总线**（`kind` 判别位，2026-10-17）：
  `KIND_TOOL` = 工具审批（内核 ask 上浮；申请方是**模型**；支持 `remember`）；
  `KIND_COMMAND` = 命令确认（`CommandContext.confirm`；申请方是**用户/驱动者**；
  无 `remember`）。⇒ `/pending` + `/decide` 的职责是"**任何挂起等待主体决策的
  请求**的跨进程作答面"，而不是"工具审批专用"——这是"路径单一"的要求
  （不为第二类请求再造一条总线）。
- 与内核的边界：本模块**不进 messages**（审批是旁路，与 `error_code` 同纪律）
  ⇒ system 前缀字节零变化（缓存稳定）。

三件套
------
1. `ApprovalRequest` / `ApprovalDecision`：**frozen dataclass**，`to_json/from_json`
   —— **契约即序列化格式**（文件载荷与内存对象同字段，语义一致）。
2. `ApprovalPresenter`（Protocol）：`name` + `present(req) -> ApprovalDecision | None`
   （返回 `None` = "本次不接"，交由下一个 presenter）；`ApprovalRegistry` 按优先级链式。
3. `FileApprovalBus`：**跨进程总线**（实测选型见 `.tasks/PLAN/R2-T3-…` §九）
   ```
   <work_dir>/.deeparche/approvals/
     requests/<request_id>.json    子进程原子发布（tmp + os.replace）
     decisions/<request_id>.json   **任何主体**作答：O_EXCL 独占创建 ⇒ **首答生效**
     audit/<request_id>.jsonl      请求/决策/超时（审计单源）
   ```
   为什么是文件而非 socket/管道（实测三候选对比）：只有它能被**第三方进程**
   （用户 CLI / 主代理 / 其他 agent）发现并作答；延迟 51ms→自适应轮询即无感。

不变式（实现里强制）
--------------------
- **首答生效**：`decisions/<id>.json` 以 `O_CREAT|O_EXCL` 创建——后写者 `False` 返回（可见），
  **绝不覆盖**（探针实测：`os.replace` 覆盖 ⇒ 末答生效，是错的语义）。
- **超时可见**：超时落一条 `timeout` 决策到 audit（**枚举内**，消除既有漂移），
  且不写 decisions（保持"未决"与"已决"分离）。
- **默认无限等**（T3-P2 用户裁定 2026-10-10）：审批**永不超时**是设计默认
  （`timeout_s=None`；渠道矩阵：CLI 渠道"无超时语义"）。超时语义只存在于
  **显式配置的渠道**（飞书异步渠道 300s / webui toml），且走**同一条路**：
  同一 `timeout_s` 字段 → 同一 `TIMEOUT` 枚举 → 同一审计映射（`system`）。
- **GC**：已决/超时的请求归档进 `audit/` 后从 `requests/`、`decisions/` 清除
  ⇒ 目录只保留"进行中"。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from deeparche.core.atomic import replace_with_retry

# ---- 决策枚举（单一来源；含 timeout——此前子代理侧返回 "timeout" 但不在枚举内）----
APPROVE = "approve"


DENY = "deny"
REMEMBER = "remember"
TIMEOUT = "timeout"
CANCELLED = "cancelled"
DECISIONS = (APPROVE, DENY, REMEMBER, TIMEOUT, CANCELLED)

# ---- 请求类别（**必填判别位**——两类原语共用一个契约与一条总线）----
#: 工具审批：内核 `safety_checker → "ask"` 上浮。申请方是**模型**，载荷是工具调用，
#: 支持 `remember`（内核把决策落到**会话级同类放行缓存**）。
KIND_TOOL = "tool"
#: 命令确认：`CommandContext.confirm`（`/revert`、`/sessions delete`、`/new`、
#: `/agent*` 等显式动作）。申请方是**用户/驱动者**，载荷是一句问句，
#: **无** `remember` 语义（每次敲命令都要重新确认，不存在"下次不再问"的规则）。
KIND_COMMAND = "command"
KINDS = (KIND_TOOL, KIND_COMMAND)

#: 决策方身份前缀（`cli` / `feishu` / `reviewer` / `agent:<id>` / `command` / …）
DECIDER_HOST = "host"

#: 主体身份的 agent 形态前缀：`requester` 用 `agent:<name>`（会话内 agent）或
#: `subagent:<id>`（子代理）；`decider` 用 `agent:<id>`。
AGENT_PREFIX = "agent:"
SUBAGENT_PREFIX = "subagent:"

#: **主代理（会话主体）的机器身份**（2026-10-11 用户裁定 B：与子代理**对称**——
#: 主代理不得自批自己的 ask）。为什么需要这条：CLI 侧此前把展示用标识
#: `"主代理"` 直接当 `requester`（`cli/approval_ui._bus_approve`）⇒ 判据层没有可
#: 解析的身份 ⇒ `same_source_forbidden` 对 `decider="agent:main"` **不拦** ⇒
#: "自审被同源禁止挡住"这条保证**只对子代理成立**。
MAIN_IDENTITY = "main"

#: 历史词表 → 契约枚举（**只做落审归一**，方向单一：reviewer 的 `allow`）。
#: 为什么需要：reviewer 的 checker 契约词表是 `allow/deny/ask`
#: （`reviewer.decide` 的返回值不可改），而契约枚举是
#: `{approve,deny,remember,timeout}` —— 不归一则 audit.log 里同一件事有两种写法，
#: 下游按 decision 过滤会撞两套词表。
LEGACY_DECISION_ALIASES = {"allow": APPROVE}

#: 总线默认位置（相对工作目录；与既有 `.deeparche` 数据目录同层——路径单一）
APPROVALS_DIR = (".deeparche", "approvals")

APPROVAL_LIST_DEFAULT_LIMIT = 50
APPROVAL_LIST_MAX_LIMIT = 500


def validate_approval_list_limit(limit: Any) -> int:
    """审批待决列表 limit 校验（正整数 + 硬上限；limit<=0/非法类型拒绝）。"""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit 必须是正整数：{limit!r}")
    if limit > APPROVAL_LIST_MAX_LIMIT:
        raise ValueError(
            f"limit 不能超过 {APPROVAL_LIST_MAX_LIMIT}：{limit}")
    return int(limit)


def normalize_decision(word: str) -> str:
    """把历史/携带词表归一到契约枚举（未知名**原样返回**——不编造）。"""
    return LEGACY_DECISION_ALIASES.get(str(word or "").strip().lower(), word)


#: 主体串里"身份"与"人读标签"的分隔符（**合并格式**的解析集，判据单源）：
#: 身份在前、标签在后 ⇒ 取 id 到首个分隔符为止。agent/subagent id 都是
#: `[A-Za-z0-9_-]`，不含空格与括号。
IDENTITY_LABEL_SEPARATORS = ("（", "(", "[", "|", "\t", " ")


def compose_requester(identity: str, label: str = "") -> str:
    """把**机器身份**与**人读标签**合并成一个主体串（缺一即原样返回）。

    为什么是合并而不是二选一：`requester` 有**两类**消费者，谁都不能丢——
    - 判据（`same_source_forbidden` / `agent_identity`）：要可解析的身份；
    - 展示与审计（审批面板"申请方"、`/pending` 的"请求方"、audit.log）：
      要"第几个子代理、什么类型"这种人读来源。
    格式固定 `<身份>（<标签>）`：身份在**前**（可解析），标签在**后**（可见）；
    解析只在 `agent_identity()` 一处（避免每个消费者各写一套字符串处理）。
    """
    ident = str(identity or "").strip()
    lab = str(label or "").strip()
    if not ident:
        return lab
    if not lab:
        return ident
    return f"{ident}（{lab}）"


def agent_identity(who: str) -> str | None:
    """取出"agent 身份"（id）；非 agent 主体 ⇒ None。

    `requester` 的 agent 形态是 `agent:<name>` / `subagent:<id>`，`decider` 用
    `agent:<id>`——同一个 agent 只会有一种写法，故此处**只归一前缀、比较 id**。
    主体串可以是**合并格式**（`subagent:<id>（第 N 个 agent: 类型）`、
    `main（主代理）`，见 `compose_requester`）⇒ 只取 id（到首个分隔符为止）。
    **主代理**同样是 agent 主体（`MAIN_IDENTITY`——2026-10-11 用户裁定 B）。
    """
    s = str(who or "").strip()
    for prefix in (SUBAGENT_PREFIX, AGENT_PREFIX):
        if s.startswith(prefix):
            rest = s[len(prefix):]
            for sep in IDENTITY_LABEL_SEPARATORS:
                rest = rest.split(sep, 1)[0]
            return rest or None
    core = s
    for sep in IDENTITY_LABEL_SEPARATORS:
        core = core.split(sep, 1)[0]
    return MAIN_IDENTITY if core == MAIN_IDENTITY else None


def same_source_forbidden(requester: str, decider: str) -> bool:
    """**同源禁止**：同一个 agent 不得审自己的 ask（T3-P1 护栏）。

    判据（用户裁定 2026-10-10）：**仅当** `decider` 与 `requester` 指向同一
    agent 身份时拒绝。人 / 渠道 / 命令面 / 服务面（`user`/`cli`/`feishu`/
    `command`/`api`/`policy`/`system`/`host`）**不受限**——跨主体审批恰恰是
    允许的（T3-c 的目的就是让用户 / 主代理 / 其他 agent 能接住上浮的 ask）。

    **主代理也属受限的一侧**（2026-10-11 用户裁定 B：与子代理对称）——`main` 是
    agent 主体身份，主代理批**自己的** ask 一样被拒；但它批**子代理**的 ask
    照旧允许（身份不同——这正是 T3-c 要的跨主体审批）。
    """
    r = agent_identity(requester)
    return r is not None and r == agent_identity(decider)


def allows_remember(req: ApprovalRequest) -> bool:
    """该请求是否支持 `remember`（**判据单源**——作答入口与展示面共用一份）。

    只有**工具审批**有"记住并允许"语义：内核把 `remember` 落到**会话级同类
    放行缓存**（`core/loop.py` 的 `_remember_cache`），后续同类调用直接放行。
    **命令确认**是一次性的（用户每次敲命令都要重新确认）⇒ 接受 `remember`
    会写出"记住了但**没有任何规则被记住**"的误导性审计。

    为什么是函数而不是各处自己比 `kind`：判据必须单源（与 `same_source_forbidden`
    同纪律）——作答入口（`/decide`、`decide_as_agent`）与未来的展示面共用它，
    新增一条作答路径时不会漏判。
    """
    return req.kind == KIND_TOOL


def normalize_requester(source: str) -> str:
    """把**展示用来源标识**归一到契约 `requester`（身份 + 可选人读标签）。

    - 已带身份（`agent:` / `subagent:` / 裸 `main`）⇒ **原样返回**（子代理侧由
      `orch/subagent_approval.py` 产出合并格式）；
    - 纯人读标签（CLI 历史标识 `"主代理"`）⇒ 补 `main` 身份 ⇒ `main（主代理）`。

    为什么必须补（2026-10-11 用户裁定 B）：主代理与子代理**对称**。此前 CLI 把
    `"主代理"` 直接当 `requester` 用 ⇒ 判据层没有可解析身份 ⇒ 同源禁止对主代理
    失效（"自审"绕过监督），展示与审计也拿不到机器身份。
    """
    raw = str(source or "").strip()
    if agent_identity(raw) is not None:
        return raw
    return compose_requester(MAIN_IDENTITY, raw)

#: 自适应轮询（ms）：起手快（人/agent 交互无感），无果则退避，减少空转
_POLL_FAST_S = 0.005
_POLL_SLOW_S = 0.2
_POLL_BACKOFF = 1.6


@dataclass(frozen=True)
class ApprovalRequest:
    """一次待批请求（**不可变**；序列化格式 = 契约本身）。

    `kind` 是**必填**的类别判别位（**不给默认**）：契约层必须能如实区分
    "工具审批"与"命令确认"，否则 `/pending` 与审计面无法如实呈现，且
    `remember` 的可用性无从判定（见 `allows_remember`）。开发期**无兼容负担**
    （ROADMAP §零 3）⇒ 不带 `kind` 的旧请求文件**不再被接受**——读侧既有的
    容错（`list_pending`/`get` 的 `except` 分支）会跳过它们。
    """

    request_id: str
    kind: str
    tool_name: str
    created_at: float
    #: 展示用参数串（调用方负责脱敏）与原文（供审计；模型可见性由调用方决定）
    args_display: str = ""
    args_raw: str = ""
    risk: str = ""
    #: 系统判定原因（为何 ask）与模型简述（≤80 字，产品约定）
    system_reason: str = ""
    model_reason: str = ""
    #: 谁在请求：`main` | `subagent:<id>` | `agent:<name>`（跨主体审批的判据）
    requester: str = "main"
    session_id: str = ""
    #: M1.2b：与 CallGrant/sys_approval 对齐的调用身份（可空——命令确认）
    call_id: str = ""
    args_hash: str = ""
    work_dir: str = ""
    #: 等待上限（**缺省 None = 无限等**——与渠道能力矩阵单源：CLI 渠道
    #: "无限等（进程内——无超时语义）"；超时语义只存在于**显式配置的渠道**
    #: （飞书异步渠道：构造参数默认 300s；webui：toml 显式）。超时时刻取
    #: `default_on_timeout`（安全默认 deny——只在超时确实被配置时才用得上）。
    timeout_s: float | None = None
    default_on_timeout: str = DENY

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"非法请求类别 {self.kind!r}——应为 {KINDS}")

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str | bytes) -> "ApprovalRequest":
        data = json.loads(raw)
        known = {f for f in cls.__dataclass_fields__}          # noqa: SLF001
        return cls(**{k: v for k, v in data.items() if k in known})

    @staticmethod
    def new_id() -> str:
        return f"apr-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


@dataclass(frozen=True)
class ApprovalDecision:
    """一次决策（**不可变**；`decision` 取值见本模块枚举）。"""

    request_id: str
    decision: str
    decider: str = DECIDER_HOST
    note: str = ""
    decided_at: float = field(default_factory=time.time)
    #: M1.2：与 ApprovalRequest.session_id 对齐（审计 join）
    session_id: str = ""

    def __post_init__(self) -> None:
        if self.decision not in DECISIONS:
            raise ValueError(f"非法决策 {self.decision!r}——应为 {DECISIONS}")

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str | bytes) -> "ApprovalDecision":
        data = json.loads(raw)
        known = {f for f in cls.__dataclass_fields__}          # noqa: SLF001
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True)
class ApprovalView:
    """待批列表的展示 DTO（local/bus 合并后的同一形状）。"""

    request_id: str
    kind: str
    tool_name: str = ""
    args_display: str = ""
    args_raw: str = ""
    args_hash: str = ""
    risk: str = ""
    system_reason: str = ""
    model_reason: str = ""
    requester: str = ""
    session_id: str = ""
    call_id: str = ""
    created_at: float = 0.0
    timeout_s: float | None = None
    default_on_timeout: str = DENY
    presenter: str = "local"
    effective_presenter: str = "local"
    approval_source: str = "local"
    can_decide: bool = True
    status: str = "pending"

    def to_dict(self) -> dict:
        return asdict(self)


@runtime_checkable
class ApprovalPresenter(Protocol):
    """审批呈现方契约：把请求**呈现给人/主体**并取回决策。

    `present()` 返回 `None` = "本次不接"（例如 CLI 在非 TTY 下、渠道无目标），
    由 `ApprovalRegistry.resolve()` 继续尝试下一个 presenter——**这使"新增一种
    审批展示方式"变成注册一个实现，而不必改产品代码**（T3-b 的注册点）。
    """

    name: str

    def present(self, req: ApprovalRequest) -> ApprovalDecision | None:
        ...


class ApprovalRegistry:
    """呈现方注册表（按 `priority` 降序链式尝试——路径单一：审批只有一个入口）。

    - `register(name, presenter, *, priority)`：同名重复注册 → 覆盖（幂等，便于热更新）；
    - `resolve(req)`：依次 `present()`，取**第一个非 None** 的决策；
      全部不接 ⇒ 返回 `default_on_timeout`（安全默认 `deny`——**绝不静默放行**）。
    """

    def __init__(self) -> None:
        self._items: dict[str, tuple[int, ApprovalPresenter]] = {}

    def register(self, name: str, presenter: ApprovalPresenter, *,
                 priority: int = 0) -> None:
        self._items[name] = (int(priority), presenter)

    def unregister(self, name: str) -> bool:
        return self._items.pop(name, None) is not None

    def list(self) -> list[tuple[str, int]]:
        return sorted(((n, p) for n, (p, _) in self._items.items()),
                      key=lambda x: (-x[1], x[0]))

    def resolve(self, req: ApprovalRequest) -> ApprovalDecision:
        for _name, (_prio, presenter) in sorted(
                self._items.items(), key=lambda kv: (-kv[1][0], kv[0])):
            try:
                got = presenter.present(req)
            except Exception:                                  # noqa: BLE001
                continue          # 单个呈现方故障不得让审批链崩（下一个继续）
            if got is not None:
                # 同源禁止（T3-P1）：该呈现方以**同一 agent 身份**作答自己的
                # ask ⇒ 视为"本次不接"，继续链式尝试（全不接 ⇒ 安全默认 deny）。
                # 判据单源（`same_source_forbidden`）——护栏不是各处自己实现的。
                if same_source_forbidden(req.requester, got.decider):
                    continue
                return got
        return ApprovalDecision(request_id=req.request_id,
                               decision=req.default_on_timeout,
                               decider="none",
                               note="无呈现方接手（安全默认）")


class FileApprovalBus:
    """跨进程审批总线（**任何主体**可作答；实测选型见方案 §九）。

    用法（子进程侧）::

        bus = FileApprovalBus(work_dir)
        req = ApprovalRequest(request_id=..., kind=KIND_TOOL, tool_name=...,
                              created_at=..., ...)
        bus.publish(req)
        dec = bus.wait(req)              # 自适应轮询；超时 → TIMEOUT 决策（写 audit）

    用法（用户 / 主代理 / 其他 agent / 渠道侧）::

        bus.decide(request_id, APPROVE, decider="command")   # 首答生效
        for r in bus.list_pending(): ...                     # 命令式展示
    """

    def __init__(self, work_dir: str | os.PathLike[str], *,
                 poll_fast_s: float = _POLL_FAST_S,
                 poll_slow_s: float = _POLL_SLOW_S) -> None:
        self.root = Path(work_dir).expanduser() / Path(*APPROVALS_DIR)
        self.poll_fast_s = float(poll_fast_s)
        self.poll_slow_s = float(poll_slow_s)

    # ---- 路径（单一落点）----
    @property
    def requests_dir(self) -> Path:
        return self.root / "requests"

    @property
    def decisions_dir(self) -> Path:
        return self.root / "decisions"

    @property
    def audit_dir(self) -> Path:
        return self.root / "audit"

    @property
    def outbox_dir(self) -> Path:
        return self.root / "outbox"

    def _ensure(self) -> None:
        for d in (self.requests_dir, self.decisions_dir, self.audit_dir,
                  self.outbox_dir):
            d.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        """原子写（tmp + 有界重试的 replace）——读者永不见到半文件。

        `[事实]` 本处是全量闸门里 **`os.replace` 瞬时占用 flake 的实际发生点**
        （2026-10-18/19 三次：`test_approval_relay` / `test_approval_command_confirm`
        / `test_approval_cli_bus`——`WinError 5`，单跑恒绿）。⇒ 走
        `core.atomic.replace_with_retry`（**单源**，占用类错误才重试）。
        """
        tmp = path.with_name("." + path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        replace_with_retry(tmp, path)

    # ---- 代（子进程）----
    def publish(self, req: ApprovalRequest) -> Path:
        """原子发布请求（覆盖同 id）。"""
        self._ensure()
        path = self.requests_dir / f"{req.request_id}.json"
        self._atomic_write(path, req.to_json())
        return path

    def wait(self, req: ApprovalRequest) -> ApprovalDecision:
        """等到决策（自适应轮询）；超时 → `TIMEOUT` 决策并写审计（不写 decisions）。"""
        self._ensure()
        deadline = None if req.timeout_s is None else time.time() + req.timeout_s
        delay = self.poll_fast_s
        target = self.decisions_dir / f"{req.request_id}.json"
        while True:
            if target.is_file():
                try:
                    dec = ApprovalDecision.from_json(target.read_bytes())
                except Exception:                              # noqa: BLE001
                    time.sleep(delay)
                    continue                                   # 半文件/坏 JSON：再等
                self._audit(req, dec)
                return dec
            if deadline is not None and time.time() >= deadline:
                dec = ApprovalDecision(request_id=req.request_id, decision=TIMEOUT,
                                       decider="none", note=f"等待 {req.timeout_s}s 超时",
                                       session_id=req.session_id)
                self._audit(req, dec)
                return dec
            time.sleep(delay)
            delay = min(self.poll_slow_s, delay * _POLL_BACKOFF)

    # ---- 决策方（用户 / 主代理 / 其他 agent / 渠道）----
    def decide(self, request_id: str, decision: str, *,
               decider: str = DECIDER_HOST, note: str = "") -> bool:
        """投递决策：**首答生效**（O_EXCL 独占创建）；已有人答过 → `False`（可见）。

        绝不覆盖——探针实测"覆盖"会造成末答生效（错语义）。

        **同源禁止**（T3-P1）：`decider` 与请求的 `requester` 若指向同一 agent
        身份（判据单源 `same_source_forbidden`），一律拒绝并返回 `False`——
        以 `agent:<id>` 前缀识别主体，人/渠道/命令面不受限。
        """
        self._ensure()
        # 同源禁止（T3-P1）：同一 agent 不得审自己的 ask——兜底拦在总线层
        # （判据单源 `same_source_forbidden`）；调用方若要给出**可见**原因，
        # 应在调用前用同一判据自查（命令面即如此）。
        req = self.get(request_id)
        if req is not None and same_source_forbidden(req.requester, decider):
            return False
        dec = ApprovalDecision(request_id=request_id, decision=decision,
                               decider=decider, note=note,
                               session_id=(req.session_id if req else ""))
        path = self.decisions_dir / f"{request_id}.json"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(dec.to_json())
        return True

    def list_pending(self, *, session_id: str | None = None,
                     ensure: bool = True) -> list[ApprovalRequest]:
        """**当前待批**（供命令式展示：`/pending`）。

        **只返回未决项**：已有决策（`decisions/<id>.json`）或已落审计
        （`audit/<id>.jsonl`——含超时终态）的请求**不算待批**。
        为什么必须过滤（2026-10-10 实测）：此前只返回 requests/ 里的文件，
        而归档只在**发布新 ask 时**顺带 `gc()` ⇒ 已批过的 ask 会**长期停留在
        待批列表**（用户实测："已受理"之后 `/pending` 仍显示同一条，且此后
        永不消失——看起来像"要重启才能刷新"）。读侧过滤保证**每次读都反映
        当前状态**（`/pending` 本就每读读盘 ⇒ 天然热更新，不涉及重启）。
        """
        if ensure:
            self._ensure()
        elif not self.root.is_dir():
            return []
        out: list[ApprovalRequest] = []
        for p in sorted(self.requests_dir.glob("*.json")):
            if self.is_settled(p.stem):
                continue                       # 已决/已超时 ⇒ 不是待批
            try:
                _req = ApprovalRequest.from_json(p.read_bytes())
                if session_id is not None and _req.session_id != session_id:
                    continue
                out.append(_req)
            except Exception:                                  # noqa: BLE001
                continue
        return out

    def is_settled(self, request_id: str) -> bool:
        """该请求是否已有**终态**（已决 或 已落审计——含超时）。

        判据与 `gc()` 的归档条件**同源**（decision 文件 或 audit 文件存在）。
        """
        return ((self.decisions_dir / f"{request_id}.json").is_file()
                or (self.audit_dir / f"{request_id}.jsonl").is_file())

    def get(self, request_id: str) -> ApprovalRequest | None:
        p = self.requests_dir / f"{request_id}.json"
        if not p.is_file():
            return None
        try:
            return ApprovalRequest.from_json(p.read_bytes())
        except Exception:                                      # noqa: BLE001
            return None

    def get_decision(self, request_id: str) -> ApprovalDecision | None:
        """只读取已落 decisions 的首答；无 = None。"""
        p = self.decisions_dir / f"{request_id}.json"
        if not p.is_file():
            return None
        try:
            return ApprovalDecision.from_json(p.read_bytes())
        except Exception:                                      # noqa: BLE001
            return None

    # ---- 审计与 GC ----
    def _audit(self, req: ApprovalRequest, dec: ApprovalDecision) -> None:
        self._ensure()
        line = json.dumps({"request": json.loads(req.to_json()),
                           "decision": json.loads(dec.to_json())},
                          ensure_ascii=False, sort_keys=True)
        with (self.audit_dir / f"{req.request_id}.jsonl").open("a",
                                                              encoding="utf-8") as fh:
            fh.write(line + "\n")
        # M1.2b：无 loop 时决策事实进入显式 outbox（transport；后续幂等 drain
        # 成 sys_approval）。有 loop 时 drain 会按 request_id/status 去重。
        _sid = "".join(c if (c.isalnum() or c in "-_") else "_"
                       for c in (req.session_id or "_nosession"))
        _out = self.outbox_dir / f"{_sid}.jsonl"
        with _out.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def gc(self, *, keep_audit: bool = True) -> int:
        """归档**等待方已处理完**的请求（目录只留"进行中"）；返回清理条数。

        **判据（2026-10-17 收窄）：`audit/<id>.jsonl` 存在**——它是"等待方已读到
        决策并落审"的唯一标志（`wait` 的 `_audit` 是**唯一写者**）。

        为什么**不能**用"`decisions/` 文件存在"当判据（此前如此）：那是"**别的
        进程刚答完、等待方还没轮询到**"的窗口——此时归档会**删掉等待方还没读到
        的决策** ⇒ 等待方一直等不到 ⇒ 走到 `deadline` ⇒ **误判为拒绝**。
        实测竞态（`test_approval_cli_bus` 偶发 deny）：作答线程先写 `decisions/`，
        随后 `resolve_decision` 调 `gc()` 把它删掉，`wait` 再也找不到它。

        与 `is_settled` 的分工（两者**目的不同**，故意用不同判据）：
        - `list_pending` 的"待批"过滤用 `is_settled`（decisions **或** audit）——
          读侧要**如实反映当前状态**（已答的立刻不算待批，无需等落审）；
        - `gc` 用 **audit**——删除时机必须等到"确实没有等待方还要读它"。

        审计原文留在 `audit/<id>.jsonl`（`keep_audit=False` 才一并清）。
        """
        self._ensure()
        n = 0
        for p in list(self.requests_dir.glob("*.json")):
            rid = p.stem
            if (self.audit_dir / f"{rid}.jsonl").is_file():
                p.unlink(missing_ok=True)
                (self.decisions_dir / f"{rid}.json").unlink(missing_ok=True)
                n += 1
        if not keep_audit:
            for p in self.audit_dir.glob("*.jsonl"):
                p.unlink(missing_ok=True)
        return n


#: 进程内默认注册表（CLI / 渠道 / 命令式实现各自 register；**单一入口**）
REGISTRY = ApprovalRegistry()


def register_presenter(name: str, presenter: ApprovalPresenter, *,
                       priority: int = 0) -> None:
    """便捷入口（等价 `REGISTRY.register`）——插件/渠道的注册点。"""
    REGISTRY.register(name, presenter, priority=priority)


def resolve(req: ApprovalRequest) -> ApprovalDecision:
    """便捷入口（等价 `REGISTRY.resolve`）。"""
    return REGISTRY.resolve(req)


__all__ = [
    "APPROVAL_LIST_DEFAULT_LIMIT", "APPROVAL_LIST_MAX_LIMIT",
    "validate_approval_list_limit",
    "APPROVE", "DENY", "REMEMBER", "TIMEOUT", "CANCELLED", "DECISIONS",
    # 请求类别（必填判别位——两类原语共用一个契约与一条总线）
    "KIND_TOOL", "KIND_COMMAND", "KINDS",
    "ApprovalView",
    "ApprovalRequest", "ApprovalDecision", "ApprovalPresenter",
    "ApprovalRegistry", "FileApprovalBus", "REGISTRY",
    "register_presenter", "resolve",
    # T3-P1 护栏与词表归一（判据单源）
    "agent_identity", "same_source_forbidden", "normalize_decision",
    "LEGACY_DECISION_ALIASES",
    # 2026-10-17：命令确认接入总线——remember 可用性判据单源
    "allows_remember",
    # T3-P2：身份与人读标签的**合并**（判据与展示共用一份格式）
    "compose_requester", "IDENTITY_LABEL_SEPARATORS",
    # 2026-10-11 裁定 B：主代理的机器身份 + 来源归一（判据面与子代理对称）
    "MAIN_IDENTITY", "normalize_requester",
]
