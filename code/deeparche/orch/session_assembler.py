"""SessionAssembler 通用协议（orch 层；零产品依赖）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class SessionSpec:
    """装配输入：主/子代理共用；具体字段由产品实现解释。

    P3 2026-10-22：子代理必须携带**自己的**身份（session_id）与
    `SubAgentAssemblyPayload`；主代理继续用 `assembly_config`。
    """
    assembly_config: Any = None
    session_kind: str = "main"
    #: 子代理：本实例会话 id（存储键——事件日志路径唯一来源）
    session_id: str = ""
    #: 直接创建者（所有权 fail-closed）；主代理会话为当前主会话 id
    parent_session_id: str | None = None
    #: 根会话（id 前缀/展示）；子代理嵌套时逐级传递根 id
    root_session_id: str | None = None
    #: root..直接父 的祖先链（授权用；主代理为空元组）
    lineage: tuple[str, ...] = ()
    #: 产品定义的装配负载（子代理：SubAgentAssemblyPayload；主代理 None）
    payload: Any = None
    #: 父会话 scope（M1.1——子代理独立 scope 的 owner 链；主代理 None）
    parent_scope: Any = None


@dataclass(frozen=True)
class SessionBundle:
    """装配输出：主/子实例的通用运行时包。

    主代理：`result` 填产品 AssemblyResult，同时回填通用字段；
    子代理：`result=None`，通用字段必须完整（context/loop/tools/...）。
    `subagent_mgr` **不在此处**——嵌套编排图留在 orch（factory 后置构造）。
    """
    result: Any = None
    system: str = ""
    context: Any = None
    loop: Any = None
    tools: Any = None
    compaction: Any = None
    tracker: Any = None
    runner: Any = None
    event_journal: Any = None
    session: Any = None
    extra: Any = None
    #: M1.1：会话级所有权（model_calls/manager/成本亲和/后台任务）
    scope: Any = None
    #: 本 scope 拥有的 system model-call 服务（main/child 各自实例）
    model_calls: Any = None


@runtime_checkable
class SessionAssembler(Protocol):
    def build(self, spec: SessionSpec) -> SessionBundle: ...
