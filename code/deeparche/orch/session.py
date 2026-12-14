"""
会话管理模块，支持缓存友好设计

本模块提供会话管理功能，采用缓存友好设计。

设计原理：
- P0 缓存友好设计
- Session 类：环境快照 + 日期锚点 + 系统消息快照
- EnvironmentSnapshot：环境信息持久化，防止探测结果抖动
- SessionStore：会话存储协议（后端接口契约——调用方只依赖此协议）
- FileSessionStore：JSON 文件后端（唯一实现——目录由调用方显式提供；

核心原则（参考 Reasonix + Kilo + MiMo-Code）：
- 系统消息在启动时组装一次，会话内字节级相同
- 环境信息持久化，防止临时故障导致缓存失效
- 日期锚定到会话创建时间，跨午夜不变

使用场景：
- 会话持久化
- 环境信息缓存
- 系统消息快照
- 事件日志记录

注意事项：
- 环境快照有 24 小时 TTL
- 日期锚定到会话创建时间
- 系统消息在会话内不可变
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import threading
import time
import warnings
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence
from uuid import uuid4

from deeparche.core.atomic import replace_with_retry
from deeparche.core.environment import detect_shell_name
from deeparche.core.types import Turn


# ============================================================
# 环境快照——持久化，防止探测结果抖动
# ============================================================

class EnvironmentSnapshot:
    """环境信息快照——持久化到磁盘，会话内不变。

    设计来源：Reasonix environment/snapshot.go
    - 探测结果持久化到磁盘
    - 会话内复用同一快照，字节级相同
    - 临时故障保留之前的值

    使用场景：
    - 防止环境探测抖动
    - 提高缓存命中率
    - 避免临时故障导致缓存失效
    """

    def __init__(self, work_dir: str, cache_dir: Path | None = None) -> None:
        """初始化环境快照。

        参数：
            work_dir: 工作目录
            cache_dir: 持久缓存目录（None = 仅内存——平台零约定：由调用方
                （产品层）显式提供缓存目录，如本地级目录下的 env/）
        """
        self._cache_dir = Path(cache_dir) if cache_dir else None
        if self._cache_dir is not None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._snapshot = self._load_or_probe(work_dir)

    @property
    def os_name(self) -> str:
        """操作系统名称。"""
        return self._snapshot["os_name"]

    @property
    def shell(self) -> str:
        """Shell 类型。"""
        return self._snapshot["shell"]

    @property
    def python_version(self) -> str:
        """Python 版本。"""
        return self._snapshot["python_version"]

    @property
    def workspace_root(self) -> str:
        """工作空间根目录。"""
        return self._snapshot["workspace_root"]

    @property
    def has_rg(self) -> bool:
        """ripgrep 是否可用。"""
        return bool(self._snapshot.get("has_rg", False))

    @property
    def has_fd(self) -> bool:
        """fd 是否可用。"""
        return bool(self._snapshot.get("has_fd", False))

    @property
    def has_jq(self) -> bool:
        """jq 是否可用。"""
        return bool(self._snapshot.get("has_jq", False))

    @property
    def has_git(self) -> bool:
        """git 是否可用。"""
        return bool(self._snapshot.get("has_git", False))

    def shell_notes(self) -> str:
        """返回 shell 特定的使用说明（注入 system 消息用）。

        设计来源：legacy runtime/environment.py EnvironmentInfo.shell_notes
        """
        shell = self.shell.lower()
        if "pwsh" in shell or "powershell" in shell:
            return (
                "- Use PowerShell cmdlets: Get-ChildItem, Set-Content, Remove-Item\n"
                "- Use `&&` to chain commands, `;` for independent ones\n"
                "- Use `& \"path with spaces\\exe\"` for executables with spaces\n"
                "- Directory tree: use `Get-ChildItem -Recurse` (NOT `tree` — external GBK output)"
            )
        if "cmd" in shell:
            return (
                "- Use `cmd /c \"command\"` for complex commands\n"
                "- Use `&&` to chain commands"
            )
        return (
            "- Use standard Unix commands\n"
            "- Use `&&` to chain commands, `;` for independent ones"
        )

    def recommended_tools(self) -> str:
        """返回推荐工具命令（注入 system 消息用）。

        设计来源：legacy runtime/environment.py EnvironmentInfo.recommended_tools
        """
        lines = []
        if self.has_rg:
            lines.append("- Use `rg` (ripgrep) instead of `grep` for content search")
        if self.has_fd:
            lines.append("- Use `fd` instead of `find` for file discovery")
        if self.has_jq:
            lines.append("- Use `jq` for JSON processing")
        if self.has_git:
            lines.append("- Use `git` for version control operations")
        return "\n".join(lines) if lines else ""

    def to_dict(self) -> dict:
        """转换为字典。

        返回：
            快照字典
        """
        return dict(self._snapshot)

    def _load_or_probe(self, work_dir: str) -> dict:
        """加载缓存或重新探测。

        设计原理：
        - 尝试加载缓存
        - 检查是否过期（24 小时 TTL）
        - 过期或不存在时重新探测

        参数：
            work_dir: 工作目录

        返回：
            快照字典
        """
        if self._cache_dir is None:
            return self._probe(work_dir)  # 无持久缓存——仅内存（平台零约定）
        cache_key = hashlib.md5(work_dir.encode()).hexdigest()[:12]
        cache_path = self._cache_dir / f"{cache_key}.json"

        # 尝试加载缓存
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                # 检查是否过期（24 小时 TTL）
                if time.time() - cached.get("probed_at", 0) < 24 * 3600:
                    return cached
            except Exception:
                pass  # 有意静默：缓存损坏 → 重新探测（下方 _probe 兜底）

        # 探测环境
        snapshot = self._probe(work_dir)
        try:
            cache_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass  # 有意静默：缓存写入失败不阻断（下次重新探测——仅性能损失）
        return snapshot

    @staticmethod
    def _probe(work_dir: str) -> dict:
        """探测环境信息。

        设计原理：
        - 工具可用性（rg/fd/jq/git）一次性探测并随快照持久化（24h TTL），
          会话内字节不变（缓存安全）
        - 探测结果变化（如用户安装新工具）在 TTL 过期后生效，
          避免跨会话抖动破坏缓存

        参数：
            work_dir: 工作目录

        返回：
            环境信息字典
        """
        import shutil

        # 检测 Shell（共享函数——与 shell 工具描述同源，避免"描述与实际 shell 矛盾"）
        shell = detect_shell_name()

        return {
            "os_name": platform.system(),
            "shell": shell,
            "python_version": platform.python_version(),
            "workspace_root": work_dir,
            # 工具可用性探测（注入 system 消息辅助模型选择命令）
            "has_rg": shutil.which("rg") is not None,
            "has_fd": shutil.which("fd") is not None,
            "has_jq": shutil.which("jq") is not None,
            "has_git": shutil.which("git") is not None,
            "probed_at": time.time(),
        }


# ============================================================
# Session — 缓存友好的会话
# ============================================================

# 默认环境块模板（Session.create 可自定义 env_block 覆盖；
# 占位符：{os_name} {shell} {python_version} {workspace_root} {date}）
DEFAULT_ENV_BLOCK = """Environment:
- OS: {os_name}
- Shell: {shell}
- Python: {python_version}
- Workspace: {workspace_root}
- Date: {date}"""


@dataclass
class Session:
    """缓存友好的会话。

    核心原则（参考 Reasonix + MiMo-Code）：
    - 系统消息在启动时组装一次，会话内字节级相同
    - 日期锚定到会话创建时间（而非请求时间），跨午夜不变
    - 环境信息来自 EnvironmentSnapshot（持久化，不重新探测）

    使用示例：
        >>> session = Session.create("coder", work_dir="/path/to/project")
        >>> system_msg = session.system_message  # 字节级固定
        >>> # 后续请求直接复用 system_msg，不重新组装
    """

    session_id: str
    role: str
    created_at: float
    date_str: str
    env: EnvironmentSnapshot
    _system_message: str | None = None
    #: system prompt 规格（0.45.8 单 owner：ContextManager 持有权威；
    #: Session 只读投影——仅由装配/恢复路径写入，不提供公开写入口）。
    _spec: Any = None
    # 检查点状态（git 快照仓库，见 orch/checkpoint.py）：
    # {"baseline": <hash>, "points": [{"label", "hash", "message_count"}, ...]}
    checkpoint: dict = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        role: str,
        work_dir: str,
        *,
        framework_prompt: str = "",
        tools_description: str = "",
        identity: str = "",
        sections: dict | None = None,
        order: Sequence[str] | None = None,
        env_block: str | None = None,
        env_cache_dir: Path | None = None,
        shell_notes_override: str | None = None,
        recommended_tools_override: str | None = None,
    ) -> Session:
        """创建新会话——按固定 section/order 组装 system（一次性）。

        0.45.8：system 由 `SystemPromptSpec` 固定 section 渲染；
        `framework_prompt` 保留为 identity 的旧调用方后备。
        """
        from deeparche.core.context import SystemPromptSpec

        session_id = new_session_id()
        created_at = time.time()
        date_str = time.strftime("%Y-%m-%d", time.localtime(created_at))
        env = EnvironmentSnapshot(work_dir, cache_dir=env_cache_dir)

        # 环境信息（来自快照，字节级稳定；模板可自定义）
        env_text = (env_block or DEFAULT_ENV_BLOCK).format(
            os_name=env.os_name,
            shell=env.shell,
            python_version=env.python_version,
            workspace_root=env.workspace_root,
            date=date_str,
        )
        shell_notes = (shell_notes_override
                       if shell_notes_override
                       else env.shell_notes())
        recommended = (recommended_tools_override
                       if recommended_tools_override
                       else env.recommended_tools())

        data = dict(sections or {})
        data.setdefault("identity", identity or framework_prompt)
        data.setdefault("environment", env_text)
        data.setdefault("shell_notes", shell_notes)
        data.setdefault("recommended_tools", recommended)
        data.setdefault("tool_guidance", tools_description)
        spec = SystemPromptSpec.from_sections(data, order=order)
        if "identity" not in spec.order:
            # 0.46：身份永远在 system（不再有 prompt_mode=user 身份双态）。
            raise ValueError(
                "system 必须包含 identity 在 [prompts.system].order 中"
                "（当前 order 省略了 identity）")

        return cls(
            session_id=session_id,
            role=role,
            created_at=created_at,
            date_str=date_str,
            env=env,
            _system_message=spec.render(),
            _spec=spec,
        )

    @property
    def system_message(self) -> str:
        """系统消息（只读——缓存安全：会话内字节稳定）。"""
        return self._system_message or ""

    @property
    def system_spec(self):
        """system 规格只读投影（None = 旧/平台裸会话）。"""
        return self._spec

    def _bind_system_spec(self, spec) -> None:
        """同步只读投影（唯一调用方：ContextManager.apply_system_spec /
        resume 恢复路径；不是公开写入口）。"""
        self._spec = spec
        self._system_message = spec.render()


# ============================================================
# SessionStore 协议 + FileSessionStore 实现 —— 会话持久化
# ============================================================

# 会话目录常量已迁产品层（product/orch/paths.py——平台零约定：S3 2026-09-12）


class SessionIndexUnsupported(RuntimeError):
    """会话索引不支持（旧索引 / 缺 count_is_estimate）。

    零兼容策略：不读取默认 exact/estimate，不迁移、不双读；旧数据由用户
    删除或重建。
    """


@dataclass
class SessionMeta:
    """会话元数据。"""
    session_id: str
    role: str
    created_at: float
    last_active: float
    #: 对话 turn 数（A1 2026-11-30；命令/通知不计——与 list/show 同口径）。
    message_count: int
    name: str = ""
    #: True ⇒ 索引缺失/0，按事件 kind 估算（显示 `~N`）。
    count_is_estimate: bool = False
    #: True ⇒ 索引计数与事件派生可见数不一致（旧索引）。
    count_stale: bool = False
    # S1（2026-11-30）：会话身份只读标签（尾部默认值——既有构造不受影响）。
    #: "primary" | "subagent"——只作身份标签，恢复路径不按它分支（I1）。
    agent_kind: str = "primary"
    #: 直接父会话 id（主会话为空）。
    parent_session_id: str = ""
    #: 根会话 id（主会话为空；子会话取 checkpoint.root）。
    root_session_id: str = ""
    #: 会话树深度（主=0；子=lineage 长度，缺 lineage 时按 1）。
    depth: int = 0
    #: 智能体/预设名（checkpoint.agent）。
    agent: str = ""
    #: 对话分支来源（session.json `fork` 块；普通会话全空——不复用
    #: subagent 的 parent/root 身份字段）。
    fork_parent_session_id: str = ""
    fork_root_session_id: str = ""
    forked_from_event_id: str = ""
    forked_at_seq: int = 0
    fork_name: str = ""


def _session_fork_from_index(idx: Any) -> dict[str, Any]:
    """从 `session.json` 的 `fork` 块派生分支元数据（旧索引无块 = 普通会话）。"""
    fork = idx.get("fork") if isinstance(idx, dict) else None
    if not isinstance(fork, dict) or not fork:
        return {"fork_parent_session_id": "", "fork_root_session_id": "",
                "forked_from_event_id": "", "forked_at_seq": 0,
                "fork_name": ""}
    return {
        "fork_parent_session_id": str(fork.get("parent_session_id") or ""),
        "fork_root_session_id": str(fork.get("root_session_id") or ""),
        "forked_from_event_id": str(fork.get("from_event_id") or ""),
        "forked_at_seq": int(fork.get("from_seq") or 0),
        "fork_name": str(fork.get("name") or ""),
    }


def _session_identity_from_index(idx: Any) -> dict[str, Any]:
    """从 `session.json` 索引派生 SessionMeta 身份字段（不加载 events）。

    主会话（无 `agent_type=subagent`）：primary / 空 parent·root / depth=0；
    子会话：parent=checkpoint.parent、root=checkpoint.root（缺省回落
    parent）、depth=lineage 长度（缺 lineage 时按 1）、agent=checkpoint.agent。
    """
    cp = idx.get("checkpoint") if isinstance(idx, dict) else None
    if not isinstance(cp, dict):
        return {}
    agent_kind = ("subagent" if cp.get("agent_type") == "subagent"
                  else "primary")
    parent = str(cp.get("parent") or "")
    root = str(cp.get("root") or "")
    agent = str(cp.get("agent") or "")
    depth = 0
    if agent_kind == "subagent":
        if not root:
            root = parent
        lineage = cp.get("lineage")
        depth = (len(lineage) if isinstance(lineage, (list, tuple))
                 else (1 if parent else 0))
    return {
        "agent_kind": agent_kind,
        "parent_session_id": parent,
        "root_session_id": root,
        "depth": int(depth),
        "agent": agent,
    }


class SessionStore(Protocol):
    """会话存储协议（2026-09-10——存储层接口化）。

    调用方只依赖本协议；未来换后端（SQLite/远程等）实现同一组合即可，
    调用方零改动。配套合规测试见 `tests/test_session_events_store.py`
    （事件真源语义）——当前唯一实现：FileSessionStore。

    内容真源 = `<sid>/events.jsonl`；本协议只负责索引/发现/命名/占用
    （`session.json`）与生命周期，不承载消息内容。

    读取协议只有窗口/显式 UNBOUNDED：
    - `load_window`：有 durable `sys_branch` 且新于最后窗口 ⇒ 返回分支事件集
      （`branch` 字段；目标分支 + 分支后新事件）；有 window 读窗口 + tail；
      无 window 返回 `windowed=False` / `unbounded=True`（事件经
      `EventJournal.iter_events` 流式构建）；
    - `load_window_at`：按目标 seq 读回滚分支；
    - `recover_window`：唯一恢复入口（repair 流式扫描后走 `load_window`）。
    不存在公开全量 `load`/`recover`；旧存储缺接口必须 fail-visible。
    """
    sessions_dir: Path

    # 内容真源（events.jsonl）的 UI 索引写入：meta/system/cost/checkpoint。
    def save_index(self, session_id: str, *, name: str = "",
                   system_prompt: str = "", cost_data: dict | None = None,
                   checkpoint: dict | None = None,
                   system_spec: dict | None = None,
                   message_count: int = 0,
                   count_is_estimate: bool | None = None,
                   fork: dict | None = None,
                   created_at: float | None = None) -> None: ...
    def update_checkpoint(self, session_id: str,
                          checkpoint: dict) -> bool: ...
    def list_sessions(self) -> list[SessionMeta]: ...
    def load_window(self, session_id: str) -> dict | None: ...
    def load_window_at(self, session_id: str, target_seq: int) -> dict | None: ...
    def recover_window(self, session_id: str) -> dict | None: ...
    def acquire_writer(self, session_id: str) -> Any: ...
    def release_writer(self, session_id: str) -> None: ...
    def writer_lease(self, session_id: str) -> Any: ...
    def delete(self, session_id: str) -> bool: ...
    def reserve_sid(self, session_id: str) -> bool: ...
    def set_name(self, session_id: str, name: str) -> bool: ...
    def close(self) -> None: ...


# LS-1（2026-09-29）：分段存储常量（见 `.tasks/PLAN/超长会话加载存储压缩机制-20260929.md`）
SEGMENT_PREFIX = ".seg"                 # 与 WAL（`<sid>.jsonl`）前缀不冲突
SEGMENT_SUFFIX = ".jsonl"
SEGMENT_MAX_BYTES = 4 * 1024 * 1024     # 单段上限（超过则开新段）
SEGMENT_TAIL_WINDOW = 64 * 1024         # 末段尾部校验窗口（O(1)）


# ============================================================
# 会话产物条目 + 通用搬运原语（2026-10-13——"会话产物集合"的通用底座能力）
#
# 背景（为什么需要）：会话在 `sessions_dir` 下的产物**不止**平台自有格式
# （events.jsonl / session.json / WAL）——调用方（产品、工具、第三方）还会放自己的
# 会话级产物（如目录形态的 `<sid>.state/`）。此前"哪些文件属于一个会话"只有
# 平台自有格式一个答案，且**只认扁平文件** ⇒ ① 跨工作区复制漏掉目录产物；
# ② 删除只删一半（WAL 与声明产物成孤儿）；③ 每个生命周期动作各自枚举。
#
# 本段把"一个会话的产物"提升为**一等数据**：`SessionEntry`（相对路径 + 绝对路径），
# 由 `FileSessionStore.session_entries()` 合成（平台自有格式 + 调用方声明），
# 复制/移动/删除全部走**同一条**语义（`copy_session_entries`）。
#
# **平台零约定**（ROADMAP §零）：平台不解释、不校验、不猜测条目语义——`rel` 由
# 调用方给（构造参数 `extra_entries`）；非当前产品的调用方以自己的目录约定接入。
# ============================================================

@dataclass(frozen=True)
class SessionEntry:
    """会话产物条目（平台自有格式 + 调用方声明的额外产物——**同一形态**）。

    - `rel`：**相对 `sessions_dir` 的路径**（唯一形态）。扁平文件即文件名
      （`<sid>.json` / `<sid>.seg0001.jsonl`）；目录产物带层级
      （`<sid>.state/todo.json`）⇒ 跨目录搬运按 `rel` 重建层级，**不会**把子目录
      文件摊平到会话目录根（那会让不同会话的同名产物互撞）。
    - `path`：绝对路径（读写的真实落点）。
    """

    rel: str
    path: Path


def _cost_from_events(cost_data: dict, events: list[dict], *,
                      preserve_cache_on_empty: bool = True,
                      include_keepalive: bool = True) -> dict:
    """从 turn 事件重建 cost_data（schema=2；旧 schema 不加载）。

    事件是成本事实；cost_data 只是缓存。顶层不再有 `turn_costs`：展示行由
    `structured.turn_costs` 派生。terminal tool_call 回合（max_turns/abort）
    也会进入成本（B5）。

    `preserve_cache_on_empty=True`（默认）：无 terminal 事件时保留当前 schema
    的缓存（resume/取消回合的恢复语义）；fork 的 event 前缀必须传 False——
    空 prefix 不得携带父会话 total/per_turn/structured。
    `include_keepalive=True`（默认）：保留 keepalive/last_ctx_input 会话级
    状态；fork 的 event 前缀传 False——keepalive 无事件坐标，不能按
    boundary 裁切，不得伪造前缀内的 keepalive。
    """
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        CostTracker, ModelPricing, SessionCostReport,
        is_current_cost_schema, terminal_turn_events)

    old = dict(cost_data or {})
    cache_ok = is_current_cost_schema(old.get("schema"))
    base = (CostTracker.from_dict(old) if cache_ok
            else CostTracker(pricing=ModelPricing.unpriced()))
    pricing_cache = (old.get("pricing") if cache_ok
                     and old.get("pricing") is not None
                     else {
                         "input_price": base.pricing.input_price,
                         "output_price": base.pricing.output_price,
                         "reasoning_price": base.pricing.reasoning_price,
                         "cache_read_price": base.pricing.cache_read_price,
                         "cache_write_price": base.pricing.cache_write_price,
                         "symbol": base.pricing.symbol,
                         "unit": base.pricing.unit,
                         "priced": base.pricing.priced,
                     })
    terminals = terminal_turn_events(events)
    total = Usage()
    per_turn: list[dict] = []
    last_call = None
    for raw in terminals:
        payload = raw.get("payload") or {}
        steps = (payload.get("step_usages")
                 if isinstance(payload.get("step_usages"), list) else [])
        step_objs = [Usage.from_dict(s) for s in steps
                     if isinstance(s, dict)]
        if step_objs:
            usage = Usage()
            for step in step_objs:
                usage.add(step)
            last_call = step_objs[-1]
        else:
            usage = Usage.from_dict(payload.get("usage"))
        total.add(usage)
        per_turn.append(usage.to_dict())
    report = SessionCostReport.from_events(events, owner="main")
    empty_keepalive = {"usage": Usage().to_dict(), "cost": 0.0, "pings": 0}
    keepalive = (old.get("keepalive")
                 if cache_ok and include_keepalive else empty_keepalive)
    last_ctx_input = (int(old.get("last_ctx_input", 0) or 0)
                      if cache_ok and include_keepalive else 0)
    if not terminals:
        # 当前 schema 的索引若无 usage 事件（取消/手工 tracker）保留缓存；
        # 旧/未知 schema 仍不加载，只返回空 schema 2。
        # fork event 前缀显式关闭缓存保留：空 prefix 必须是空成本。
        if cache_ok and preserve_cache_on_empty:
            out = dict(old)
            out["schema"] = 2
            out.pop("turn_costs", None)
            out["keepalive"] = keepalive
            out["last_ctx_input"] = last_ctx_input
            out.setdefault("structured", report.to_dict())
            return out
        return {
            "schema": 2,
            "total": Usage().to_dict(),
            "per_turn": [],
            "keepalive": keepalive,
            "last_ctx_input": last_ctx_input,
            "last_call_usage": None,
            "pricing": pricing_cache,
            "structured": report.to_dict(),
            "partial": report.partial,
            "diagnostics": list(report.diagnostics),
        }
    out = {
        "schema": 2,
        "total": total.to_dict(),
        "per_turn": per_turn,
        "keepalive": keepalive,
        "last_ctx_input": last_ctx_input,
        "last_call_usage": (last_call.to_dict() if last_call is not None
                            else None),
        "pricing": pricing_cache,
        "structured": report.to_dict(),
        "partial": report.partial,
        "diagnostics": list(report.diagnostics),
    }
    return out


def _current_cost_data(cost_data: Any) -> dict:
    """恢复入口 schema gate：只接受 schema=2；旧/未知返回空。"""
    from deeparche.llm.pricing import is_current_cost_schema
    if not (isinstance(cost_data, dict)
            and is_current_cost_schema(cost_data.get("schema"))):
        return {}
    out = dict(cost_data)
    out.pop("turn_costs", None)  # schema=2 不允许顶层 legacy 双表示
    return out


def rebuild_cost_data(cost_data: dict, events: list[dict], *,
                      preserve_cache_on_empty: bool = True,
                      include_keepalive: bool = True) -> dict:
    """公开的事件投影缓存重建入口（供恢复/渠道查询；不读当前 pricing）。

    fork 的 event 前缀必须显式传
    `preserve_cache_on_empty=False, include_keepalive=False`：
    空/无 terminal 前缀返回空成本，且不复制父会话 keepalive。
    """
    return _cost_from_events(
        cost_data, events,
        preserve_cache_on_empty=preserve_cache_on_empty,
        include_keepalive=include_keepalive)


def _cost_from_archive(journal: Any, cost_data: dict | None, *,
                       events: list[dict] | None = None) -> dict:
    """旧会话缺 cost_data：从完整 EventArchive 重建（T5 2026-12-10）。

    - 只读事件真源（不按窗口 usage_ledger 推断历史）；
    - **完整会话会计**：revert/reset 只影响模型/展示视图，不抹除已经发生
      的真实 API 花费（与 CostTracker 口径一致）；
    - fork 是物理复制/前缀快照：新会话事件日志内的 prefix 事件属于当前
      会话，成本按**全部**现有事件重建；`fork.from_seq` 只是 lineage 坐标，
      不是成本归属边界（不得按它丢弃物理复制进来的 prefix）；
    - 投影/读取失败向上抛（fail-visible，不静默归零）。
    - `events` 已在内存时直接复用（避免 UNBOUNDED 恢复重复全量读取）。
    """
    raw = list(events) if events is not None else list(journal.iter_events())
    return _cost_from_events(cost_data or {}, raw)


def _sha256(path: Path) -> str:
    """文件内容哈希（复制校验用——分块读，避免大文件整读）。"""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _prune_empty_parents(root: Path, paths: "list[Path]") -> None:
    """删掉 `paths` 清理后**空掉**的父目录（只删空目录，且**止步于 `root`**）。

    用途：复制失败回滚 / 删除会话——不留空壳目录（"目标不留半套"）。
    结构上不可能删到有内容的目录（`rmdir` 对非空目录直接失败）。
    """
    root = Path(root)
    for path in paths:
        parent = Path(path).parent
        while parent != root and root in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break                       # 非空/被占用 ⇒ 到此为止（不报错）
            parent = parent.parent


def copy_session_entries(entries: "list[SessionEntry]",
                         dst_dir: str | os.PathLike[str], *,
                         move: bool = False) -> dict:
    """**通用搬运原语**：按 `rel` 把会话产物复制（或移动）到 `dst_dir`。

    契约（与 `/sessions copy` 既有验收逐条对应——**唯一复制语义**）：

    - **字节一致**：逐条 sha256 校验，源哈希 == 目标哈希才算成功；
    - **不覆盖**：目标任一 `rel` 已存在 ⇒ 拒绝（`reason="exists"`）且**零写入**；
    - **失败回滚**：任一条失败 ⇒ 删掉本次已复制的条目（含空掉的父目录）⇒
      目标不留半套（此前 IO 失败会留下半套——本原语一并收口）；
    - `move=True`：**全部校验通过后**才删源（校验失败保留源——不丢数据）。

    `dst_dir` 不存在时自建（含条目所需的父目录）。

    返回：`{"ok", "reason", "copied": [(rel, sha256)], "moved": bool}`
    """
    dst_dir = Path(dst_dir)
    entries = list(entries or [])
    if not entries:
        return {"ok": False, "reason": "missing", "copied": [], "moved": False}
    if any((dst_dir / e.rel).exists() for e in entries):
        return {"ok": False, "reason": "exists", "copied": [], "moved": False}

    copied: list[tuple[str, str]] = []
    written: list[Path] = []

    def _rollback() -> None:
        for path in written:
            try:
                path.unlink()
            except OSError:
                pass
        _prune_empty_parents(dst_dir, written)

    for entry in entries:
        dst = dst_dir / entry.rel
        try:
            digest = _sha256(entry.path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(entry.path, dst)
            written.append(dst)
            if _sha256(dst) != digest:
                _rollback()
                return {"ok": False, "reason": "hash-mismatch",
                        "copied": [], "moved": False}
        except OSError:
            _rollback()
            return {"ok": False, "reason": "io-error", "copied": [], "moved": False}
        copied.append((entry.rel, digest))

    moved = False
    if move:
        for entry in entries:
            entry.path.unlink(missing_ok=True)
        moved = True
    return {"ok": True, "reason": "", "copied": copied, "moved": moved}


def remove_session_entries(entries: "list[SessionEntry]",
                           root: str | os.PathLike[str]) -> int:
    """**通用清理原语**：删除会话产物条目（含随之空掉的父目录）——返回删掉的文件数。

    与 `copy_session_entries` 对称（复制 / 清理两半同源）。空目录清理**止步于 `root`**
    ⇒ 不会把会话目录本身或上层目录删掉。单个条目删除失败 ⇒ 跳过（清理语义优先，
    不阻断其余；调用方按返回值判断清理规模）。
    """
    root = Path(root)
    removed: list[Path] = []
    for entry in entries or []:
        try:
            entry.path.unlink()
            removed.append(entry.path)
        except OSError:
            pass
    _prune_empty_parents(root, removed)
    return len(removed)


class FileSessionStore:
    """会话存储——**events.jsonl 内容真源 + session.json UI 索引**（唯一实现）。

    设计原理（P4 2026-10-22：旧 manifest/分段已物理退役）：
    - 内容真源：`<sid>/events.jsonl`（append-only 领域事件；崩溃可重放）；
    - UI 索引：`<sid>/session.json`（meta/system_prompt/cost_data/checkpoint
      ——由 `save_index` 原子替换，不含消息内容）；
    - `load_window` 只读事件日志（有窗口读窗口 + tail；无窗口显式
      UNBOUNDED；无 events.jsonl ⇒ None，禁止 manifest 回退）；
    - 列表/命名/占用/删除/复制按"会话产物集合"（事件目录 + WAL + 声明产物）；
    - 路径安全：session_id 经 `_safe_id`（防路径遍历）；
    - close() 为协议生命周期位（文件后端 no-op——为未来后端保留）。
    """

    def __init__(self, sessions_dir: Path, *,
                 extra_entries: Callable[[Path, str],
                                         "list[tuple[str, Path]]"] | None = None) -> None:
        """初始化会话管理器。

        参数：
            sessions_dir: 会话目录（**必填**——平台零约定：默认目录属产品
                层约定（见 product/orch/paths.py）；库/产品调用方显式提供，
                避免隐式 cwd 相对路径在 chdir 后建错位置）
            extra_entries: **额外会话产物提供者**（可选——依赖倒置，平台零约定）：
                `(sessions_dir, session_id) -> [(rel, path), …]`。平台**不解释**
                这些条目是什么，只把它们纳入"该会话的产物集合"⇒ 随复制/移动/
                删除一起走（见 `session_entries`）。缺省 `None` ⇒ 行为与历史
                **逐字一致**（只有平台自有格式）。
        """
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._extra_entries = extra_entries
        # 会话 id 内存占用登记（2026-08-19 嵌套碰撞修复）：save 是"全量
        # 覆盖"且发生在子代理 _drive 之后——"已分配未落盘"的会话（嵌套
        # 子代理执行期间父会话尚未 save）load 检测不到——碰撞递增失效
        # ——子子代理与父共享 sid（真实测试暴露）。分配即登记——同进程
        # 内后续分配必然碰撞递增；跨进程由 load 落盘检查兜底
        self._reserved: set[str] = set()
        self._reserve_lock = threading.Lock()
        # 会话元数据缓存（2026-09-14）：{sid: (created_at, name, checkpoint)}
        # ——save 不再每轮为"保留创建时间/名字/检查点"做全量 load（O(n) 读
        # 消除）；文件损坏时不静默重置（可复用缓存值）；save/load/set_name/
        # delete 同步维护（单进程语义——外部手改文件以 load 为准）。
        self._meta_cache: dict[str, tuple[float, str, dict]] = {}
        self._meta_lock = threading.Lock()
        # 同一 session 索引的 read-modify-write 互斥（B1；auto_title 的
        # set_name 与回合 finalize 的 save_index 共享该锁）。
        self._index_locks: dict[str, threading.RLock] = {}
        self._index_locks_guard = threading.Lock()
        # LS-1（2026-09-29）：段缓存 {sid: (message_count, segments)}
        # ——append 快路径的前缀校验依据；**任何不匹配一律全量重写**
        # （跨进程写入 / revert 截断 / 压缩重写 → 缓存过期 → 安全退回）。
        # RES-089：本 store 进程内持有的 writable 租约（每 session 至多一个；
        # 跨进程互斥由 OS 锁保证；子代理会话与主会话可同时持有不同 sid）。
        self._writer_leases: dict[str, Any] = {}
        self._writer_leases_lock = threading.Lock()

    # ---- 写者租约（RES-089：acquire 后才 load） -----------------------
    def acquire_writer(self, session_id: str) -> Any:
        """获取（或复用）本 store 对 ``session_id`` 的 writable OS 租约。

        同 store 同 session 重入返回同一租约；其他进程已持有 ⇒
        ``SessionBusy``（fail-visible）。调用方必须先 acquire 再读取会话。
        """
        from deeparche.orch.session_lock import SessionLease
        sid = str(session_id or "")
        if not sid:
            raise ValueError("session_id 不能为空")
        with self._writer_leases_lock:
            existing = self._writer_leases.get(sid)
            if existing is not None and getattr(existing, "active", False):
                return existing
            lease = SessionLease.acquire(self.sessions_dir, sid)
            self._writer_leases[sid] = lease
            return lease

    def release_writer(self, session_id: str) -> None:
        """释放本 store 持有的租约（未持有时 no-op——幂等）。"""
        sid = str(session_id or "")
        with self._writer_leases_lock:
            lease = self._writer_leases.pop(sid, None)
        if lease is not None:
            lease.release()

    def writer_lease(self, session_id: str) -> Any:
        """本 store 当前持有的该 session 租约（None = 未持有）。"""
        with self._writer_leases_lock:
            lease = self._writer_leases.get(str(session_id or ""))
        if lease is not None and getattr(lease, "active", False):
            return lease
        return None

    def reserve_sid(self, session_id: str) -> bool:
        """原子登记会话 id 占用（分配即登记——嵌套会话碰撞修复）。

        语义：同进程内"已分配未落盘"的会话也计入占用——碰撞检测不再
        依赖落盘时序；登记后同进程内后续分配必然递增。会话落盘后占用
        保留（同进程内永久占用——序号空洞无害）；跨进程唯一性仍由
        load 落盘检查兜底（新进程 _reserved 为空）。

        Args:
            session_id: 候选会话 id

        Returns:
            True = 登记成功（未占用）；False = 已被登记/已落盘（碰撞）
        """
        with self._reserve_lock:
            if session_id in self._reserved or self._session_exists(session_id):
                return False
            self._reserved.add(session_id)
            return True

    def _index_lock_for(self, session_id: str) -> threading.RLock:
        """同一 session 的索引 RMW 锁（save_index/set_name 共用）。"""
        key = str(session_id)
        with self._index_locks_guard:
            lock = self._index_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._index_locks[key] = lock
            return lock

    def _read_current_index(self, session_id: str) -> dict | None:
        """读取当前索引；FileNotFound=新索引，其他格式/损坏 fail-visible。"""
        path = (self.sessions_dir / self._safe_id(session_id)
                / "session.json")
        if not path.is_file():
            return None
        try:
            idx = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SessionIndexUnsupported(
                f"会话索引不可读（unsupported）: {session_id}") from exc
        fmt = idx.get("format")
        if fmt != "session-index":
            raise SessionIndexUnsupported(
                f"会话索引格式不受支持: {fmt!r}（{session_id}）；"
                "当前格式为 'session-index'，请删除或重建该会话")
        meta = idx.get("meta") or {}
        if "count_is_estimate" not in meta:
            raise SessionIndexUnsupported(
                "会话索引不支持：缺少 count_is_estimate"
                f"（{session_id}）；请删除或重建该会话")
        return idx

    def save_index(self, session_id: str, *, name: str = "",
                   system_prompt: str = "", cost_data: dict | None = None,
                   checkpoint: dict | None = None,
                   system_spec: dict | None = None,
                   message_count: int = 0,
                   count_is_estimate: bool | None = None,
                   fork: dict | None = None,
                   created_at: float | None = None) -> None:
        """写 UI 索引；保存与 finalize 走同一 per-session RMW 锁。

        `count_is_estimate=None` 仅对**已存在当前索引**有效（保留旧 flag）；
        新建索引必须显式传 bool，未知计数不默认 False。
        `fork=None` = 保留索引既有 fork 块（普通会话/旧索引为空）。
        `created_at` 只对**新建索引**生效（fork 物理复制源 created_at；
        既有索引仍保留原值——创建时间不可改）。
        """
        with self._index_lock_for(session_id):
            self._save_index_locked(
                session_id, name=name, system_prompt=system_prompt,
                cost_data=cost_data, checkpoint=checkpoint,
                system_spec=system_spec, message_count=message_count,
                count_is_estimate=count_is_estimate, fork=fork,
                created_at=created_at)

    def _write_index_payload(self, session_id: str, payload: dict) -> None:
        """原子写 session.json（save_index / update_checkpoint 共用）。"""
        import uuid
        d = self.sessions_dir / self._safe_id(session_id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / "session.json"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        replace_with_retry(tmp, path)

    def update_checkpoint(self, session_id: str,
                          checkpoint: dict) -> bool:
        """只更新索引的 checkpoint（保留 meta/system/cost/spec；不存在返回 False）。

        用于 `/sessions resume --detach|--promote`：同一 session schema、
        同一索引写路径；不触碰事件日志/消息内容。
        """
        with self._index_lock_for(session_id):
            old = self._read_current_index(session_id)
            if old is None:
                return False
            payload = dict(old)
            payload["checkpoint"] = dict(checkpoint or {})
            meta = dict(payload.get("meta") or {})
            meta["last_active"] = time.time()
            payload["meta"] = meta
            self._write_index_payload(session_id, payload)
            return True

    def _save_index_locked(self, session_id: str, *, name: str,
                           system_prompt: str, cost_data: dict | None,
                           checkpoint: dict | None, system_spec: dict | None,
                           message_count: int,
                           count_is_estimate: bool | None,
                           fork: dict | None = None,
                           created_at: float | None = None) -> None:
        old = self._read_current_index(session_id)
        if old is None and count_is_estimate is None:
            raise SessionIndexUnsupported(
                f"新建会话索引必须显式 count_is_estimate: {session_id}")
        old_meta = (old or {}).get("meta") or {}
        if count_is_estimate is None:
            count_is_estimate = bool(old_meta["count_is_estimate"])
        now = time.time()
        created = float(old_meta.get("created_at")
                        or (created_at if created_at is not None else now))
        # 名称未显式传入 ⇒ 保留索引既有名（自动标题/手动 /name 不被逐轮
        # save_index 清空）。
        _name = name or str(old_meta.get("name") or "")
        # checkpoint=None ⇒ 保留既有（P4 复核：此前 `or {}` 会静默清空）
        _checkpoint = ((old or {}).get("checkpoint") or {}
                       if checkpoint is None else checkpoint)
        _spec = ((old or {}).get("system_spec")
                 if system_spec is None else system_spec)
        # fork=None ⇒ 保留既有分支元数据；{} = 明确普通会话。
        _fork = ((old or {}).get("fork") or {}
                 if fork is None else dict(fork or {}))
        payload = {
            "format": "session-index",
            "meta": {"session_id": session_id, "role": "default",
                     "created_at": created, "last_active": now,
                     "message_count": int(message_count),
                     "count_is_estimate": bool(count_is_estimate),
                     "name": _name},
            "system_prompt": system_prompt,
            "system_spec": _spec,
            "cost_data": cost_data or {},
            "checkpoint": _checkpoint,
        }
        if _fork:
            payload["fork"] = _fork
        self._write_index_payload(session_id, payload)

    def recover_window(self, session_id: str) -> dict | None:
        """显式恢复 + 窗口化加载（Phase 3b 生产 resume 路径）。

        - **先做只读 format/count gate**（B6）：旧/未知索引在 repair 前
          fail-visible，不产生 recovery/index 写入；
        - repair 单遍流式扫描（不先 `load_events` 全量）；
        - 当前段 torn tail 先规范化（`normalize_torn_tail`），再经同一
          journal 原子追加 recovery；返回 `half_lines`（读取时真实 torn）
          与 `torn_repaired`（本次修复行数）；
        - 有 durable `sys_branch` 且新于最后窗口 ⇒ 走 `load_window` 的
          durable 分支路径（同一入口，不是第二 loader）；
        - 有 compaction/window 的会话只读窗口 + tail（`load_window`）；
        - 旧/缺窗口 schema 以 `RuntimeError` fail-visible（与事件损坏同档，
          CLI/服务面按既有可读错误路径拒绝，不进入投影）。
        """
        from deeparche.core.event_window import ContextWindowError
        from deeparche.orch.event_journal import (
            EventJournal, EventLogCorrupt, events_path)
        ev_path = events_path(self.sessions_dir, session_id)
        if not ev_path.is_file():
            return None
        # B6：只读门禁必须先于 repair。旧/未知 format 或坏索引在此失败，
        # 不触碰 events.jsonl/recovery/index。
        self._assert_index_count_flag(session_id)
        try:
            journal = EventJournal(self.sessions_dir, session_id)
            try:
                # 先规范化当前段 torn tail，再经同一 journal 原子追写
                # recovery；追加后 index 已同步（1/2 个 recovery 均可读）。
                journal.repair_dangling()
                repair_report = dict(journal.last_tail_repair or {})
            finally:
                try:
                    journal.close()
                except Exception:                       # noqa: BLE001
                    pass        # 追写已 fsync；close 失败不掩盖原始损坏错误
        except EventLogCorrupt as exc:
            raise RuntimeError(
                f"拒绝自动修复：事件日志中间/归档段损坏（{exc}）；"
                f"请人工审计 {exc.path}") from exc
        try:
            loaded = self.load_window(session_id)
        except ContextWindowError as exc:
            raise RuntimeError(
                f"拒绝窗口化恢复：{exc}（旧/缺窗口 schema 不支持兼容双读；"
                "请人工审计 events.jsonl 或新建会话）") from exc
        if loaded is not None:
            loaded["torn_repaired"] = int(
                repair_report.get("tail_lines_removed") or 0)
            loaded["torn_repair"] = repair_report
        return loaded

    def _scan_window_events(self, session_id: str, *,
                            target_seq: int | None = None) -> dict | None:
        """窗口扫描单源（load_window / load_window_at）。

        - `target_seq=None`：resume 主路径（最后一条窗口 + through 之后 tail）；
        - `target_seq=N`：回滚目标分支（最近 `through<=N` 的窗口 + through..N）；
        - 只读 `EventJournal.iter_events`/`get_event`，不调用 `load_events`；
        - 旧/缺窗口 schema、无法确定分支边界 ⇒ `ContextWindowError` fail-visible。
        """
        from deeparche.core.context import (
            KIND_BRANCH, KIND_CLEANUP, KIND_CLEANUP_RESTORE, KIND_COMPACTION,
            KIND_CONTEXT_WINDOW, KIND_RECLAIM, KIND_RECOVERY, KIND_RESET,
            KIND_REVERT, KIND_TURN_END, KIND_TURN_META)
        from deeparche.core.event_window import (
            DEFAULT_PAGE_LIMIT, BranchMarker, ContextWindowCheckpoint,
            ContextWindowError)
        from deeparche.core.request_cleanup import active_plans_from_events
        from deeparche.orch.event_journal import EventJournal, events_path
        from deeparche.orch.transcript import (
            DisplayPageBase, DisplayProjector, is_page_boundary)

        ev_path = events_path(self.sessions_dir, session_id)
        if not ev_path.is_file():
            return None
        journal = EventJournal(self.sessions_dir, session_id, read_only=True)

        # Pass 1：窗口/压缩/epoch 元数据 + 全局 max seq（不保留 payload）；
        # 同一次流式扫描建立 event_id → seq 映射（只存坐标，不存事件内容），
        # 页 base 的目标解析直接复用，避免每个 turn_meta/reclaim/
        # text_revision 调 journal.get_event（P1-4 近似 O(N²) 根因）。
        window_candidates: list[tuple[int, dict, ContextWindowCheckpoint]] = []
        window_records: list[dict] = []
        last_window_ev: dict | None = None
        last_branch_ev: dict | None = None
        compaction_by_seq: dict[int, dict] = {}
        last_compaction_ev: dict | None = None
        epoch_records: list[dict] = []
        epoch_ev: dict | None = None
        seq_by_id: dict[str, int] = {}
        max_seq = 0
        torn = [0]
        for rec in journal.iter_events(torn=torn):
            seq = int(rec.get("seq") or 0)
            max_seq = max(max_seq, seq)
            eid = str(rec.get("event_id") or "")
            if eid:
                seq_by_id[eid] = seq
            kind = str(rec.get("kind") or "")
            if kind == KIND_REVERT:
                raise ContextWindowError(
                    "旧双事件分支不受支持（sys_revert + sys_branch，B3）："
                    f"event_id={eid!r}；请删除或重建该会话，"
                    "不做迁移/双读")
            if kind == KIND_CONTEXT_WINDOW:
                raise ContextWindowError(
                    "旧双事件上下文窗口不受支持（B5 单事件）："
                    f"event_id={eid!r}；请删除或重建该会话")
            if kind == KIND_COMPACTION:
                # B5：同一个 sys_compaction 同时是窗口边界。
                window_records.append(rec)
                ck = ContextWindowCheckpoint.from_dict(
                    rec.get("payload") or {})
                if target_seq is None:
                    last_window_ev = rec
                elif ck.through_seq <= int(target_seq):
                    window_candidates.append((ck.through_seq, rec, ck))
                if target_seq is None or seq <= int(target_seq):
                    compaction_by_seq[seq] = rec
                last_compaction_ev = rec
            elif kind == KIND_BRANCH:
                if target_seq is None:
                    last_branch_ev = rec
            elif kind == "epoch":
                if target_seq is None or seq <= int(target_seq):
                    epoch_records.append(rec)
        epoch_ev = epoch_records[-1] if epoch_records else None

        def _collect(checkpoint: ContextWindowCheckpoint, window_ev: dict,
                     target: int | None,
                     *, epoch_event: dict | None = None) -> dict:
            """按窗口边界收集事件（窗口 ids + through..target）。"""
            through = int(checkpoint.through_seq)
            window_ids = set(checkpoint.window_event_ids)
            boundary_window_id = str(window_ev.get("event_id") or "")
            collected: dict[str, dict] = {}
            found: set[str] = set()
            boundary_control: list[dict] = []
            reverts_in_range: list[dict] = []
            tail_segments: deque[list[dict]] = deque()
            current_segment: list[dict] = []
            buffered = 0
            current_user_id = ""

            def _resolve_seq(event_id: str) -> int | None:
                rec = collected.get(event_id)
                if rec is not None:
                    seq = rec.get("seq") if isinstance(rec, Mapping) else None
                    return int(seq) if isinstance(seq, int) else None
                # Pass 1 的坐标映射（不按目标重扫日志）；未命中留给投影层
                # fail-visible（不静默丢）。
                seq = seq_by_id.get(event_id)
                return int(seq) if isinstance(seq, int) else None

            def _scan():
                nonlocal current_segment, buffered, current_user_id
                for rec in journal.iter_events():
                    eid = str(rec.get("event_id") or "")
                    seq = int(rec.get("seq") or 0)
                    kind = str(rec.get("kind") or "")
                    if kind in ("turn", KIND_RECOVERY):
                        turn = (rec.get("payload") or {}).get("turn") or {}
                        if str(turn.get("role") or "") == "user":
                            current_user_id = eid
                    elif kind in (KIND_RESET, KIND_BRANCH):
                        current_user_id = ""
                    if seq <= through and kind in (
                            KIND_CLEANUP, KIND_CLEANUP_RESTORE,
                            KIND_RESET, KIND_BRANCH):
                        boundary_control.append(rec)
                    if target is None:
                        take = seq > through or eid in window_ids
                    else:
                        take = eid in window_ids or (
                            through < seq <= int(target))
                        if kind == KIND_COMPACTION:
                            # 目标分支只承接被选窗口边界；更晚的
                            # sys_compaction 窗口不属于该分支。
                            take = eid == boundary_window_id
                    if not take and seq <= through and kind in (
                            "text_revision", KIND_RECLAIM, KIND_TURN_META,
                            KIND_TURN_END):
                        payload = rec.get("payload") or {}
                        if kind == KIND_RECLAIM:
                            targets = payload.get("target_event_ids") or ()
                        elif kind == KIND_TURN_END:
                            targets = (payload.get("turn_event_id")
                                       or payload.get("target_event_id")
                                       or current_user_id,)
                        else:
                            targets = (payload.get("target_event_id"),)
                        take = any(str(t or "") in window_ids for t in targets)
                    if take:
                        collected[eid] = rec
                    if eid in window_ids:
                        found.add(eid)
                    if (target is not None and kind == KIND_BRANCH
                            and through < seq <= int(target)):
                        reverts_in_range.append(rec)
                    if target is None:
                        if is_page_boundary(rec) and current_segment:
                            tail_segments.append(current_segment)
                            buffered += len(current_segment)
                            current_segment = []
                            while (buffered > DEFAULT_PAGE_LIMIT * 2
                                   and tail_segments):
                                buffered -= len(tail_segments.popleft())
                        current_segment.append(rec)
                    yield rec

            if target is None:
                page_base = DisplayProjector.extend_page_base(
                    DisplayPageBase(), _scan(), resolve_seq=_resolve_seq,
                    seq_by_id=seq_by_id)
            else:
                page_base = None
                for _ in _scan():
                    pass

            # 窗口边界前的 cleanup/restore/reset/revert 只在内存中参与活动
            # plan 判定；返回事件集只加入仍在活动的 cleanup 事件。
            if boundary_control:
                resolved_control = {
                    str(ev.get("event_id") or ""): ev
                    for ev in boundary_control}
                for ev in boundary_control:
                    if str(ev.get("kind") or "") != KIND_BRANCH:
                        continue
                    target_id = str((ev.get("payload") or {}).get(
                        "target_event_id") or "")
                    if not target_id or target_id in resolved_control:
                        continue
                    try:
                        resolved_control[target_id] = journal.get_event(target_id)
                    except Exception as exc:  # noqa: BLE001
                        raise ContextWindowError(
                            f"无法解析 revert 目标 {target_id!r}：不能确定窗口"
                            "边界处的 active cleanup（fail-visible）") from exc
                active_ops = {
                    plan.op_id for plan in active_plans_from_events(
                        sorted(resolved_control.values(),
                               key=lambda ev: int(ev.get("seq") or 0)))}
                if active_ops:
                    latest_cleanup: dict[str, dict] = {}
                    for ev in boundary_control:
                        if str(ev.get("kind") or "") != KIND_CLEANUP:
                            continue
                        op_id = str((ev.get("payload") or {}).get("op_id") or "")
                        if op_id in active_ops:
                            latest_cleanup[op_id] = ev
                    missing_ops = active_ops - set(latest_cleanup)
                    if missing_ops:
                        raise ContextWindowError(
                            "窗口边界 active cleanup 缺少事件："
                            f"{sorted(missing_ops)}（fail-visible）")
                    for ev in latest_cleanup.values():
                        collected.setdefault(
                            str(ev.get("event_id") or ""), ev)

            missing = window_ids - found
            if missing:
                raise ContextWindowError(
                    f"上下文窗口引用不存在：{sorted(missing)}"
                    "（必须可从事件日志按 event_id 加载）")
            if epoch_event is not None:
                collected.setdefault(
                    str(epoch_event.get("event_id") or ""), epoch_event)
            events = sorted(collected.values(),
                            key=lambda ev: int(ev.get("seq") or 0))
            if current_segment:
                tail_segments.append(current_segment)
            return {
                "events": events,
                "page_base": page_base,
                "tail_segments": tail_segments,
                "reverts_in_range": reverts_in_range,
            }

        def _epoch_upto(limit: int) -> dict | None:
            chosen = None
            for rec in epoch_records:
                if int(rec.get("seq") or 0) <= int(limit):
                    chosen = rec
            return chosen

        def _branch_data(marker: BranchMarker, branch_seq: int) -> dict:
            """按 durable 分支坐标重建（prior window / 显式全量 + 分支后事件）。

            B3：`sys_branch` 自身就是 revert；不再解析第二个 sys_revert。
            B7：target_seq 必须等于 target_event_id 的全局 seq；不一致
            fail-visible（不自动修正），display/count/model 同用该坐标。
            - 不包含 `(target, branch]` 之间被隐藏的旧事件（含分支事件本身）；
            - 无 prior window ⇒ 显式全量分支（`branch_full=True`）；
            - 审计坐标不可解析 ⇒ `ContextWindowError`（fail-visible）。
            """
            target = int(marker.target_seq)
            target_id = (str(marker.target_event_id)
                         if marker.target_event_id is not None else "")
            if target_id and target_id not in seq_by_id:
                raise ContextWindowError(
                    f"分支目标不可解析：{target_id}（fail-visible）")
            if target_id and int(seq_by_id[target_id]) != target:
                raise ContextWindowError(
                    "分支 target_seq 与 target_event_id 不一致："
                    f"{target} != {seq_by_id[target_id]}（不自动修正）")
            if not target_id and target != 0:
                raise ContextWindowError(
                    f"空分支 target_seq 必须为 0：{target!r}")
            if marker.branch_head_event_id is not None:
                try:
                    journal.get_event(marker.branch_head_event_id)
                except Exception as exc:  # noqa: BLE001
                    raise ContextWindowError(
                        "分支 head 事件不可解析："
                        f"{marker.branch_head_event_id}") from exc

            candidates: list[tuple[int, dict, ContextWindowCheckpoint]] = []
            for rec in window_records:
                ck = ContextWindowCheckpoint.from_dict(
                    rec.get("payload") or {})
                if ck.through_seq <= target:
                    candidates.append((ck.through_seq, rec, ck))
            by_through = {through: (rec, ck)
                          for through, rec, ck in candidates}
            for seq, comp in compaction_by_seq.items():
                if int(seq) > target:
                    continue
                match = by_through.get(int(seq))
                if match is None:
                    raise ContextWindowError(
                        "有 sys_compaction 但缺少 sys_context_window："
                        f"seq={seq}（旧/缺窗口 schema，不支持兼容双读）")
                if match[1].summary_event_id != str(
                        comp.get("event_id") or ""):
                    raise ContextWindowError(
                        "上下文窗口边界与压缩事件不一致："
                        f"{match[1].summary_event_id!r}")
            for through, _rec, ck in candidates:
                comp = compaction_by_seq.get(int(through))
                if comp is None:
                    raise ContextWindowError(
                        f"窗口边界缺少对应压缩事件：{ck.summary_event_id}")
                if ck.summary_event_id != str(comp.get("event_id") or ""):
                    raise ContextWindowError(
                        "上下文窗口边界与压缩事件不一致："
                        f"{ck.summary_event_id!r}")

            note = ""
            base_events: list[dict] = []
            selected: ContextWindowCheckpoint | None = None
            for through, window_ev, ck in sorted(
                    candidates, key=lambda item: item[0], reverse=True):
                data = _collect(ck, window_ev, target,
                                epoch_event=_epoch_upto(target))
                collected_ids = {str(ev.get("event_id") or "")
                                 for ev in data["events"]}
                bad = [
                    str((ev.get("payload") or {}).get("target_event_id"))
                    for ev in data["reverts_in_range"]
                    if (ev.get("payload") or {}).get("target_event_id")
                    and str((ev.get("payload") or {}).get(
                        "target_event_id")) not in collected_ids
                ]
                if bad:
                    note = ("该窗口无法承接段内 revert 目标："
                            f"{bad[:3]}，回退到更早窗口")
                    continue
                base_events = data["events"]
                selected = ck
                break
            else:
                collected: dict[str, dict] = {}
                for rec in journal.iter_events():
                    if int(rec.get("seq") or 0) > target:
                        continue
                    collected[str(rec.get("event_id") or "")] = rec
                base_events = sorted(
                    collected.values(),
                    key=lambda ev: int(ev.get("seq") or 0))
                note = note or "无 prior window：显式全量分支"

            base_ids = {str(ev.get("event_id") or "")
                        for ev in base_events}
            if target_id and target_id not in base_ids:
                raise ContextWindowError(
                    f"分支目标不可解析：{target_id}"
                    "（目标不在分支事件集中——fail-visible）")

            merged: dict[str, dict] = {
                str(ev.get("event_id") or ""): ev for ev in base_events}
            for rec in journal.iter_events():
                if int(rec.get("seq") or 0) <= int(branch_seq):
                    continue
                merged[str(rec.get("event_id") or "")] = rec
            events = sorted(merged.values(),
                            key=lambda ev: int(ev.get("seq") or 0))
            comp_ev = (compaction_by_seq.get(int(selected.through_seq))
                       if selected is not None else None)
            return {
                "windowed": selected is not None,
                "has_compaction": bool(compaction_by_seq),
                "checkpoint": selected,
                "compaction_ev": comp_ev,
                "epoch_ev": _epoch_upto(target),
                "events": events,
                "tail_events": [],
                "page_base": None,
                "next_seq": max_seq + 1,
                "target_seq": target,
                "branch_full": selected is None,
                "branch_note": note,
                "branch": marker.to_dict(),
                "half_lines": torn[0],
                "journal": journal,
            }

        if target_seq is None and last_branch_ev is not None:
            branch_seq = int(last_branch_ev.get("seq") or 0)
            window_seq = (int(last_window_ev.get("seq") or 0)
                          if last_window_ev is not None else 0)
            if branch_seq > window_seq:
                marker = BranchMarker.from_dict(
                    last_branch_ev.get("payload") or {})
                return _branch_data(marker, branch_seq)

        if target_seq is None:
            if last_window_ev is None:
                if compaction_by_seq:
                    raise ContextWindowError(
                        "有 sys_compaction 但缺少 sys_context_window："
                        "旧/缺窗口 schema（不支持兼容双读）")
                # 未压缩会话：显式 UNBOUNDED（events 由 load_window 经
                # EventJournal.iter_events 流式构建——不调用 load_events）。
                return {"windowed": False, "has_compaction": False,
                        "checkpoint": None, "compaction_ev": None,
                        "epoch_ev": epoch_ev, "events": [],
                        "tail_events": [], "page_base": None,
                        "next_seq": max_seq + 1, "target_seq": None,
                        "branch": None,
                        "branch_full": False, "branch_note": "",
                        "half_lines": torn[0], "journal": journal}
            checkpoint = ContextWindowCheckpoint.from_dict(
                last_window_ev.get("payload") or {})
            if (last_compaction_ev is None
                    or str(last_compaction_ev.get("event_id") or "")
                    != checkpoint.summary_event_id):
                raise ContextWindowError(
                    "上下文窗口边界与最后一条 sys_compaction 不一致："
                    f"{checkpoint.summary_event_id!r}")
            data = _collect(checkpoint, last_window_ev, None,
                            epoch_event=epoch_ev)
            tail_events: list[dict] = []
            if data["tail_segments"]:
                chosen: list[list[dict]] = []
                page_count = 0
                for segment in reversed(list(data["tail_segments"])):
                    chosen.append(segment)
                    page_count += len(segment)
                    if page_count >= DEFAULT_PAGE_LIMIT:
                        break
                tail_events = [ev for segment in reversed(chosen)
                               for ev in segment]
            return {"windowed": True, "has_compaction": True,
                    "checkpoint": checkpoint,
                    "compaction_ev": last_compaction_ev,
                    "epoch_ev": epoch_ev, "events": data["events"],
                    "tail_events": tail_events,
                    "page_base": data["page_base"],
                    "next_seq": max_seq + 1, "target_seq": None,
                    "branch": None,
                    "branch_full": False, "branch_note": "",
                    "half_lines": torn[0], "journal": journal}

        # 目标分支：每个 <=target 的 compaction 必须有配对窗口；否 fail-visible。
        by_through = {through: (rec, ck)
                      for through, rec, ck in window_candidates}
        for seq, comp in compaction_by_seq.items():
            match = by_through.get(seq)
            if match is None:
                raise ContextWindowError(
                    "有 sys_compaction 但缺少 sys_context_window："
                    f"seq={seq}（旧/缺窗口 schema，不支持兼容双读）")
            if match[1].summary_event_id != str(comp.get("event_id") or ""):
                raise ContextWindowError(
                    "上下文窗口边界与压缩事件不一致："
                    f"{match[1].summary_event_id!r}")
        for through, _rec, ck in window_candidates:
            comp = compaction_by_seq.get(through)
            if comp is None:
                raise ContextWindowError(
                    f"窗口边界缺少对应压缩事件：{ck.summary_event_id}")
            if ck.summary_event_id != str(comp.get("event_id") or ""):
                raise ContextWindowError(
                    "上下文窗口边界与压缩事件不一致："
                    f"{ck.summary_event_id!r}")

        candidates = sorted(window_candidates, key=lambda item: item[0],
                            reverse=True)
        note = ""
        for through, window_ev, checkpoint in candidates:
            data = _collect(checkpoint, window_ev, int(target_seq),
                            epoch_event=epoch_ev)
            collected_ids = {str(ev.get("event_id") or "")
                             for ev in data["events"]}
            bad = [str((ev.get("payload") or {}).get("target_event_id"))
                   for ev in data["reverts_in_range"]
                   if (ev.get("payload") or {}).get("target_event_id")
                   and str((ev.get("payload") or {}).get("target_event_id"))
                   not in collected_ids]
            if bad:
                note = ("该窗口无法承接段内 revert 目标："
                        f"{bad[:3]}，回退到更早窗口")
                continue
            return {"windowed": True, "has_compaction": True,
                    "checkpoint": checkpoint,
                    "compaction_ev": compaction_by_seq.get(through),
                    "epoch_ev": epoch_ev, "events": data["events"],
                    "tail_events": [], "page_base": None,
                    "next_seq": max_seq + 1, "target_seq": int(target_seq),
                    "branch": None,
                    "branch_full": False, "branch_note": "",
                    "half_lines": torn[0], "journal": journal}

        # 无可用 prior window：显式全量分支（只到 target；报告必须标注）。
        collected: dict[str, dict] = {}
        for rec in journal.iter_events():
            if int(rec.get("seq") or 0) > int(target_seq):
                continue
            collected[str(rec.get("event_id") or "")] = rec
        if epoch_ev is not None:
            collected.setdefault(
                str(epoch_ev.get("event_id") or ""), epoch_ev)
        events = sorted(collected.values(),
                        key=lambda ev: int(ev.get("seq") or 0))
        return {"windowed": False, "has_compaction": bool(compaction_by_seq),
                "checkpoint": None, "compaction_ev": None,
                "epoch_ev": epoch_ev, "events": events,
                "tail_events": [], "page_base": None,
                "next_seq": max_seq + 1, "target_seq": int(target_seq),
                "branch": None,
                "branch_full": True,
                "branch_note": note or "无 prior window：显式全量分支",
                "half_lines": torn[0], "journal": journal}

    def _assert_index_count_flag(self, session_id: str) -> None:
        """当前索引门禁：存在则必须 format/count flag 合法；无索引仍返回。"""
        self._read_current_index(session_id)

    def load_window(self, session_id: str) -> dict | None:
        """窗口化加载（Phase 3b——有 window 的会话不读全量事件）。

        语义：
        - 流式定位最后一条 `sys_context_window`（`EventJournal.iter_events`，
          不构造全量 list；不使用 `load_events`）；
        - 若最后一条 `sys_branch` 比最后窗口更新 ⇒ 按 durable 分支坐标返回
          prior window/显式全量 + 目标前事件 + 分支后新事件（不含
          `(target, branch]` 的隐藏旧事件）；
        - 返回磁盘事件集合 = 窗口引用事件（`window_event_ids`）+ 当前 epoch
          + `through_seq` 之后事件（含窗口内目标的 revision/reclaim/
          turn_meta/turn_end overlay）
          + 窗口边界前仍在活动的 cleanup 事件（restore/reset/revert 只用于
          派生，不进入返回集）；
        - `transcript` 只是展示尾页（`messages_log` 派生源，不是第二内容源）；
        - 有 `sys_compaction` 无 `sys_context_window` ⇒ `ContextWindowError`
          （旧/缺 schema fail-visible，不兼容双读）；
        - 无 compaction 且无 window ⇒ 显式 `UNBOUNDED` 状态（唯一合法的
          全量模型状态）；事件经 `EventJournal.iter_events` 流式构建，
          **不调用** `load_events`。
        """
        from deeparche.orch.transcript import DisplayProjector

        self._assert_index_count_flag(session_id)
        data = self._scan_window_events(session_id)
        if data is None:
            return None
        if data.get("branch"):
            # P1-1/P1-2：durable 分支坐标优先于窗口/UNBOUNDED 判定。
            return self._load_branch(session_id, data)
        if not data["windowed"]:
            return self._load_unbounded(
                session_id, data["journal"], half_lines=data["half_lines"])

        checkpoint = data["checkpoint"]
        events = data["events"]
        tail_events = data["tail_events"] or []
        records = (DisplayProjector.project_page(
            tail_events, data["page_base"],
            start_seq=int(tail_events[0]["seq"]))
            if tail_events else [])

        idx: dict = {}
        from deeparche.orch.event_journal import events_path
        from deeparche.orch.transcript import conversation_count
        ev_path = events_path(self.sessions_dir, session_id)
        idx_path = ev_path.parent / "session.json"
        has_index = idx_path.is_file()
        if has_index:
            try:
                idx = json.loads(idx_path.read_text(encoding="utf-8"))
            except Exception:
                idx = {}
        im = idx.get("meta") or {}
        epoch_ev = data["epoch_ev"]
        epoch_system = ""
        if epoch_ev is not None:
            epoch_system = str(
                (epoch_ev.get("payload") or {}).get("system") or "")
        # 对话 turn 单一口径（A1）：索引计数已是该口径；无索引时才用尾页
        # 对话 turn 估算（windowed transcript 只是尾页——不能冒充全量）。
        if has_index:
            msg_count = int(im.get("message_count") or 0)
            estimate = bool(im.get("count_is_estimate", False))
        else:
            msg_count = conversation_count(records)
            estimate = True
        meta = SessionMeta(
            session_id=session_id, role=str(im.get("role") or "default"),
            created_at=float(im.get("created_at") or ev_path.stat().st_mtime),
            last_active=float(im.get("last_active") or ev_path.stat().st_mtime),
            message_count=msg_count,
            name=str(im.get("name") or ""),
            count_is_estimate=estimate,
            **_session_identity_from_index(idx),
            **_session_fork_from_index(idx),
        )
        compaction_payload = (data["compaction_ev"].get("payload") or {})
        # T5（2026-12-10）：cost_data 缺失/invalid ⇒ 从完整 EventArchive 重建；
        # 不做窗口 usage_ledger 推断，也不静默归零。
        _cost_data = _current_cost_data(idx.get("cost_data"))
        if not _cost_data:
            _cost_data = _cost_from_archive(data["journal"], {})
        return {
            "meta": meta,
            "system_prompt": epoch_system or str(
                idx.get("system_prompt") or ""),
            "system_spec": idx.get("system_spec"),
            "transcript": records,
            "cost_data": _cost_data,
            "checkpoint": dict(idx.get("checkpoint") or {}),
            "fork": dict(idx.get("fork") or {}),
            "events": events,
            "windowed": True,
            "branch": None,
            "context_window": checkpoint.to_dict(),
            "compaction_index": int(compaction_payload.get("index") or 0),
            "half_lines": int(data["half_lines"]),
            "event_archive": data["journal"],
        }

    def load_window_at(self, session_id: str, target_seq: int) -> dict | None:
        """按目标 seq 加载回滚分支（Phase 4a 跨窗口回滚）。

        语义：
        - 找 `through_seq <= target_seq` 的最近窗口；返回该窗口引用事件 +
          `(through, target_seq]` 事件（只到目标，不混入目标之后的 summary/
          compaction）；
        - 无 prior window ⇒ `branch_full=True`：显式全量分支（仅到 target；
          调用方/报告必须标注，不允许静默当作窗口路径）；
        - 目标段内 revert 目标必须可解析；窗口无法承接时回退到更早窗口，
          再不行走显式全量分支；
        - 不调用 `load_events`；旧/缺 schema fail-visible。
        """
        from deeparche.core.event_window import ContextWindowError

        if (isinstance(target_seq, bool) or not isinstance(target_seq, int)
                or target_seq < 0):
            raise ContextWindowError(f"非法回滚目标 seq={target_seq!r}")
        self._assert_index_count_flag(session_id)
        data = self._scan_window_events(session_id, target_seq=target_seq)
        if data is None:
            return None
        checkpoint = data["checkpoint"]
        return {
            "events": data["events"],
            "windowed": bool(data["windowed"]),
            "branch": None,
            "branch_full": bool(data["branch_full"]),
            "branch_note": str(data["branch_note"] or ""),
            "context_window": (checkpoint.to_dict()
                               if checkpoint is not None else None),
            "window_through": (int(checkpoint.through_seq)
                               if checkpoint is not None else None),
            "target_seq": int(target_seq),
            "next_seq": int(data["next_seq"]),
            "half_lines": int(data["half_lines"]),
            "event_archive": data["journal"],
        }

    def _load_branch(self, session_id: str, data: dict) -> dict:
        """durable 分支加载（P1-1/P1-2；不调用 `load_events`）。

        事件集已由 `_scan_window_events` 按 durable 坐标裁剪：
        prior window/显式全量 + 目标前事件 + branch 之后新事件；不含
        `(target, branch]` 的隐藏旧事件。`branch` 是 resume 选择
        `ContextManager.from_branch` 的唯一判据（不是第二内容源）。
        """
        from deeparche.orch.event_journal import events_path
        from deeparche.orch.transcript import (
            DisplayProjector, conversation_count)

        marker = dict(data.get("branch") or {})
        evs = list(data.get("events") or [])
        ev_path = events_path(self.sessions_dir, session_id)
        idx: dict = {}
        idx_path = ev_path.parent / "session.json"
        if idx_path.is_file():
            try:
                idx = json.loads(idx_path.read_text(encoding="utf-8"))
            except Exception:
                idx = {}
        im = idx.get("meta") or {}
        epoch_system = ""
        for ev in evs:
            if ev.get("kind") == "epoch":
                epoch_system = str(
                    (ev.get("payload") or {}).get("system") or "")
        records = DisplayProjector.project(evs)
        count = conversation_count(records)
        idx_count = int(im.get("message_count") or 0)
        meta = SessionMeta(
            session_id=session_id, role=str(im.get("role") or "default"),
            created_at=float(im.get("created_at") or ev_path.stat().st_mtime),
            last_active=float(im.get("last_active") or ev_path.stat().st_mtime),
            message_count=count,
            name=str(im.get("name") or ""),
            count_stale=bool(idx_count and idx_count != count),
            **_session_identity_from_index(idx),
            **_session_fork_from_index(idx),
        )
        checkpoint = data.get("checkpoint")
        compaction_ev = data.get("compaction_ev") or {}
        compaction_payload = compaction_ev.get("payload") or {}
        # T5：分支/窗口会话缺 cost_data ⇒ 从完整 archive（同 visible 语义）
        # 重建；缓存存在时直接使用（不重算历史）。
        _cost_data = _current_cost_data(idx.get("cost_data"))
        if not _cost_data:
            _journal = data.get("journal")
            if _journal is None:
                raise RuntimeError(
                    "会话缺少 cost_data 且 EventArchive 不可用——无法重建成本")
            _cost_data = _cost_from_archive(_journal, {})
        return {
            "meta": meta,
            "system_prompt": epoch_system or str(
                idx.get("system_prompt") or ""),
            "system_spec": idx.get("system_spec"),
            "transcript": records,
            "cost_data": _cost_data,
            "checkpoint": dict(idx.get("checkpoint") or {}),
            "fork": dict(idx.get("fork") or {}),
            "events": evs,
            "windowed": bool(data.get("windowed")),
            "unbounded": False,
            "branch": marker,
            "branch_full": bool(data.get("branch_full")),
            "branch_note": str(data.get("branch_note") or ""),
            "context_window": (checkpoint.to_dict()
                               if checkpoint is not None else None),
            "compaction_index": int(compaction_payload.get("index") or 0),
            "half_lines": int(data.get("half_lines") or 0),
            "event_archive": data.get("journal"),
            "next_seq": int(data.get("next_seq") or 0),
            "target_seq": int(marker.get("target_seq") or 0),
        }

    def _load_unbounded(self, session_id: str, journal, *,
                        half_lines: int = 0) -> dict | None:
        """显式 UNBOUNDED 加载（无 compaction/window 的唯一全量模型状态）。

        - 事件经 `EventJournal.iter_events` 流式收集（**不调用** `load_events`）；
        - 内容真源 = `<sid>/events.jsonl`；无 events.jsonl ⇒ None（无回退）；
        - `transcript` = 事件派生中性记录（UI/审计）；不再返回 UI `messages`；
        - system 以 **epoch 事件**为权威；索引 `system_prompt` 只作无 epoch
          旧会话的兜底；
        - 返回 `windowed=False` / `unbounded=True`——这是状态标签，不是第二
          套 loader（同一 `load_window` 入口的分支）。
        """
        from deeparche.orch.transcript import DisplayProjector
        from deeparche.orch.event_journal import events_path
        from deeparche.orch.transcript import conversation_count

        ev_path = events_path(self.sessions_dir, session_id)
        if not ev_path.is_file():
            return None
        evs = list(journal.iter_events())
        epoch_system = ""
        for ev in evs:
            if ev.get("kind") == "epoch":
                epoch_system = str((ev.get("payload") or {}).get("system") or "")
        idx = {}
        idx_path = ev_path.parent / "session.json"
        if idx_path.is_file():
            try:
                idx = json.loads(idx_path.read_text(encoding="utf-8"))
            except Exception:
                idx = {}
        im = idx.get("meta") or {}
        cp = idx.get("checkpoint") or {}
        # epoch 权威；仅无 epoch 的旧会话用索引 system 兜底。
        system = epoch_system or str(idx.get("system_prompt") or "")
        # 展示投影（T3）：事件直投——压缩前的历史仍然可见（不取模型 turns）。
        records = DisplayProjector.project(evs)
        count = conversation_count(records)
        idx_count = int(im.get("message_count") or 0)
        meta = SessionMeta(
            session_id=session_id, role=str(im.get("role") or "default"),
            created_at=float(im.get("created_at") or ev_path.stat().st_mtime),
            last_active=float(im.get("last_active") or ev_path.stat().st_mtime),
            message_count=count,
            name=str(im.get("name") or ""),
            count_stale=bool(idx_count and idx_count != count),
            **_session_identity_from_index(idx),
            **_session_fork_from_index(idx))
        _fork = idx.get("fork") if isinstance(idx, dict) else None
        _fork = _fork if isinstance(_fork, dict) else {}
        return {"meta": meta, "system_prompt": system,
                "system_spec": idx.get("system_spec"),
                "transcript": records,
                "cost_data": _cost_from_archive(
                    journal, idx.get("cost_data") or {}, events=evs),
                "checkpoint": cp,
                "fork": dict(_fork),
                "events": evs, "half_lines": int(half_lines),
                "event_journal": True,
                "windowed": False,
                "unbounded": True,
                "branch": None,
                "event_archive": journal}

    def _session_exists(self, session_id: str) -> bool:
        """占用探测：事件目录存在即占用（P4：manifest 已退役）。"""
        from deeparche.orch.event_journal import events_path
        return events_path(self.sessions_dir, session_id).is_file()

    def list_sessions(self) -> list[SessionMeta]:
        """列出所有会话。

        2026-08-17（R4c——/sessions resume 默认排序最优方案）：此前按**文件名
        字典序**（session_id 12 位 hex——非时间序——/sessions resume 选择器/
        completer//sessions 三处消费顺序混乱）。改为：
          - 一级键：命名会话优先（name 非空——用户显式标记价值最高）
          - 二级键：last_active 倒序（最近活跃优先——恢复会话 = 续接
            最近工作的心智——用户 90% 场景=继续上次会话）
        语义（实现与后端无关）：命名优先 + 最近活跃倒序。

        返回：
            会话元数据列表（命名优先 + 最近活跃倒序）

        读取纪律（Phase A）：**只读 `session.json` 索引/元数据**——不调用
        `load_events` 做全量扫描。索引缺失/损坏 ⇒ 计数不可得
        （`-1`, `count_is_estimate=True`，展示为 `—`），绝不静默全量。
        A1（2026-11-30）：索引 `message_count` 是**对话 turn** 数；索引存在
        且 flag 合法时 `0` 是精确值（如仅命令/通知的会话），不再当缺失。
        """
        sessions = []
        # 阶段 A：事件日志目录（无 manifest 也可被发现——崩溃前 manifest 不存在）
        known = {m.session_id for m in sessions}
        try:
            dirs = [d for d in self.sessions_dir.iterdir() if d.is_dir()]
        except OSError:
            dirs = []
        for d in dirs:
            ev_path = d / "events.jsonl"
            if not ev_path.is_file() or d.name in known:
                continue
            try:
                st = ev_path.stat()
                created = st.st_mtime
                last = st.st_mtime
                name = ""
                idx_count = 0
                estimate = True
                has_index = False
                # S1：身份标签从 session.json 索引读取（不加载 events）。
                identity: dict[str, Any] = {}
                fork_meta: dict[str, Any] = {}
                idx_path = d / "session.json"
                if idx_path.is_file():
                    # 旧索引缺 flag = unsupported；不能让外层通用 except 静默降级。
                    self._assert_index_count_flag(d.name)
                    try:
                        idx = json.loads(idx_path.read_text(encoding="utf-8"))
                        im = idx.get("meta") or {}
                        name = str(im.get("name") or "")
                        created = float(im.get("created_at") or created)
                        last = float(im.get("last_active") or last)
                        idx_count = int(im.get("message_count") or 0)
                        estimate = bool(im.get("count_is_estimate", False))
                        identity = _session_identity_from_index(idx)
                        fork_meta = _session_fork_from_index(idx)
                        has_index = True
                    except Exception:
                        estimate = True
                        has_index = False
                # 索引缺失/损坏：计数不可得（-1）——只读元数据，不扫描事件。
                # 索引存在：0 是精确的对话 turn 数（不再“静默 0”——flag 必须合法）。
                count = idx_count if has_index else -1
                sessions.append(SessionMeta(
                    session_id=d.name, role="default",
                    created_at=created, last_active=last,
                    message_count=count, name=name,
                    count_is_estimate=estimate, **identity, **fork_meta))
            except SessionIndexUnsupported:
                raise
            except Exception:
                sessions.append(SessionMeta(
                    session_id=d.name, role="default",
                    created_at=0.0, last_active=0.0,
                    message_count=-1, name="", count_is_estimate=True))
        sessions.sort(key=lambda m: (
            0 if m.name else 1,          # 一级：命名会话优先
            -(m.last_active or 0.0),     # 二级：最近活跃倒序
        ))
        return sessions

    def delete(self, session_id: str) -> bool:
        """删除会话——**清掉该会话的全部产物**（manifest + 段 + WAL + 声明产物）。

        `[2026-10-13]` 此前只删 manifest + 段：WAL（`<sid>.jsonl*`）与调用方声明的
        额外产物成为**孤儿**（"删除"只完成一半）。现按 `session_entries` 收口
        ——"一个会话的产物集合"只有一个权威。空掉的父目录一并清理（不留空壳）。

        参数：
            session_id: 会话 ID

        返回：
            **是否删掉了任何产物**（F8 2026-10-13）。此前返回"manifest 原本是否存在"
            ⇒ 一个只有旁路产物（如 `<sid>.state/`）、没有 manifest 的会话被删干净后
            仍返回 `False`，调用方打印"删除失败"——**与事实相反**（提示语误导）。
            删干净才算成功，语义与调用方的展示一致。
        """
        with self._meta_lock:
            self._meta_cache.pop(session_id, None)  # 缓存失效（2026-09-14）
        removed = remove_session_entries(self.session_entries(session_id),
                                         self.sessions_dir)
        self._drop_derived_index(session_id)
        return removed > 0

    def _drop_derived_index(self, session_id: str) -> None:
        """删除派生索引缓存（不在产物集合内，但删除/移动时不得留孤儿）。"""
        from deeparche.orch.event_journal import INDEX_NAME, events_path
        idx = events_path(self.sessions_dir, session_id).with_name(INDEX_NAME)
        if not idx.is_file():
            return
        try:
            idx.unlink()
        except OSError:
            return
        _prune_empty_parents(self.sessions_dir, [idx])

    def set_name(self, session_id: str, name: str) -> bool:
        """命名会话：只局部更新当前索引的 name/last_active。

        B1：不经过 save_index 重建；保留 format/system_spec/checkpoint/
        cost/count。旧/损坏索引 fail-visible；索引缺失返回 False（不创建）。
        """
        from deeparche.orch.event_journal import events_path
        if not events_path(self.sessions_dir, session_id).is_file():
            return False
        with self._index_lock_for(session_id):
            idx = self._read_current_index(session_id)
            if idx is None:
                return False
            idx_path = (self.sessions_dir / self._safe_id(session_id)
                        / "session.json")
            payload = dict(idx)
            meta = dict(payload.get("meta") or {})
            meta["name"] = str(name)
            meta["last_active"] = time.time()
            payload["meta"] = meta
            tmp = idx_path.with_name(
                f".{idx_path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            replace_with_retry(tmp, idx_path)
            return True

    def close(self) -> None:
        """释放资源：释放本 store 持有的全部 writable 租约（幂等）。

        文件后端本身无资源；租约必须显式 release（正常 release 会递增
        ``writer_epoch``），否则只能等待进程退出时由 OS 自动释放。
        """
        with self._writer_leases_lock:
            leases = list(self._writer_leases.values())
            self._writer_leases.clear()
        for lease in leases:
            try:
                lease.release()
            except Exception as exc:  # noqa: BLE001 —— 关闭路径不掩盖首个错误
                warnings.warn(f"[session-lock] 释放租约失败：{exc}",
                              RuntimeWarning, stacklevel=2)

    def _path_for(self, session_id: str) -> Path:
        """获取会话文件路径（防止路径遍历）。

        参数：
            session_id: 会话 ID

        返回：
            文件路径
        """
        return self.sessions_dir / f"{self._safe_id(session_id)}.json"

    @staticmethod
    def _safe_id(session_id: str) -> str:
        """文件名安全 id（路径遍历防护——**唯一变换点**）。"""
        return session_id.replace("/", "_").replace("\\", "_").replace("..", "_")

    def session_entries(self, session_id: str) -> list[SessionEntry]:
        """该会话的**全部产物条目**（**"会话产物集合"的唯一权威**）。

        两段合成（平台零约定——见本模块"会话产物条目"段）：

        1. **平台自有格式**：精确前缀匹配（`<sid>.json` 整名 / `<sid>.seg*` /
           `<sid>.jsonl*` / `<sid>.json.*`）——**不用** `glob(f"{sid}.*")`：那会把
           同前缀 id（`abc` vs `abc.def`）的文件误收进来。`rel` = 文件名。
        2. **调用方声明的额外产物**：构造参数 `extra_entries` 给的 `(rel, path)`；
           平台不解释其语义、不校验其命名 ⇒ 目录形态产物（如 `<sid>.state/x.json`）
           由调用方以自己的约定接入（ROADMAP §零：底座能力经参数使用）。

        顺序：按 `rel` 排序（**确定性**——复制/回滚/测试断言都不依赖文件系统顺序）。
        """
        safe = self._safe_id(session_id)
        out: list[SessionEntry] = []
        # P4：事件目录（内容真源）+ UI 索引；旧 manifest/段已退役。
        ev_dir = self.sessions_dir / safe
        for fname in ("events.jsonl", "session.json"):
            fp = ev_dir / fname
            if fp.is_file():
                out.append(SessionEntry(f"{safe}/{fname}", fp))
        # 旧生成级 WAL 残留（仅 drop 清理；不读、不写、不迁移）
        for p in self.sessions_dir.glob(f"{safe}.jsonl*"):
            if p.is_file():
                out.append(SessionEntry(p.name, p))
        if self._extra_entries is not None:
            for rel, path in self._extra_entries(self.sessions_dir, session_id) or []:
                out.append(SessionEntry(str(rel), Path(path)))
        return sorted(out, key=lambda e: e.rel)

    def session_files(self, session_id: str) -> list[Path]:
        """该会话的**全部产物文件**（= `session_entries` 的路径投影）。

        保留为薄封装：既有调用方（跨工作区复制的验收断言等）语义不变；
        需要 `rel`（相对路径）时用 `session_entries`。
        """
        return [e.path for e in self.session_entries(session_id)]

    def copy_to(self, session_id: str, target: "FileSessionStore", *,
                move: bool = False) -> dict:
        """跨工作区**复制**会话产物（定稿 1 #2 / 定稿 4——`/sessions copy` 存储层）。

        契约（验收可机械核对）——搬运语义**单源**在 `copy_session_entries`：

        - **产物集合完整**：平台自有格式（manifest/段/WAL）+ 调用方声明的额外产物
          （构造参数 `extra_entries`）——不再只搬扁平文件（目录产物此前被漏掉）；
        - **字节一致**：逐条 sha256 校验，源哈希 == 目标哈希才算复制成功；
        - **原会话保留**：默认复制（`move=False`）——源不动；
          `move=True`（**显式移动**）仅在**全部校验通过后**删源（校验失败保留源——不丢数据）；
        - **目标已存在同名** ⇒ 拒绝（`ok=False, reason="exists"`）——不静默覆盖。

        返回：`{"ok", "reason", "copied": [(rel, sha256)], "moved": bool}`
        """
        entries = self.session_entries(session_id)
        result = copy_session_entries(entries, target.sessions_dir, move=move)
        if result.get("moved"):
            # 移动后清理源侧空掉的父目录（`<sid>.state/` 等）——本原语**不认识根**
            # （条目是绝对路径）⇒ 由拥有根的存储负责收尾（不留空壳）
            _prune_empty_parents(self.sessions_dir, [e.path for e in entries])
            self._drop_derived_index(session_id)
            with self._meta_lock:
                self._meta_cache.pop(session_id, None)
        return result


# ------------------------------------------------------------------
def new_session_id() -> str:
    """生成新会话 ID。

    2026-09-16（F7——加熵）：此前 md5(str(time.time()))——同一时钟刻度
    （Windows 计时器粒度）内连续创建可产生相同 ID → 会话文件互相覆盖。
    改用 uuid4（hex[:12]——格式/长度与既有会话 ID 一致）。

    返回：
        会话 ID（12 位 hex）
    """
    return uuid4().hex[:12]


# ============================================================
# 生成级 WAL（批 W1 2026-09-24——`<id>.jsonl` 旁路追加日志）
# ============================================================
