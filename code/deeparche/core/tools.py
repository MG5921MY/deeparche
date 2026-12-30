"""
工具注册与执行模块

本模块提供工具的定义、注册和执行功能，是 Agent 与外部系统交互的核心机制。

设计原理：
- 装饰器模式：使用装饰器简化工具注册流程
- 线程安全：使用锁机制保证并发安全
- 并行执行：支持多工具并行执行，提高效率
- 元数据驱动：通过元数据支持安全策略和钩子系统

核心组件：
- ToolDef：工具定义，包含名称、描述、参数、执行函数和元数据
- ToolRegistry：工具注册表，负责工具的注册、注销、查询和执行

    元数据说明：
- read_only: 只读操作（如文件读取）
- writes_local: 写入本地文件
- network_access: 网络访问
- executes_code: 执行代码
- risk_level: 风险级别（low/medium/high）
- scope: 作用域（global/session/mcp）

能力双通道注册（2026-08-25——分离注册重建）：
- ToolDef：模型通道（list_schemas 进 tools 参数；风险/审查元数据）
- CommandDef：用户通道（REPL /xxx——免审批）——tools 下的独立类——
  ToolRegistry 统一管理（add_command）——注册函数合一产出两者
- 双视图原生（无派生无过滤）：模型视图 = _tools；用户视图 = _commands
- 共享函数是显式选择（命令 handler 闭包调工具 fn）——不是机制耦合

使用场景：
- 注册内置工具（文件操作、Shell 执行等）
- 注册 MCP 服务器提供的工具
- 注册 Skill 提供的工具
- 支持工具的并行执行以提高效率

线程安全：
- 所有工具注册和注销操作都使用锁保护
- 并行执行使用线程池，每个工具执行是独立的

注意事项：
- 工具执行函数必须返回字符串（或 {"text"/"media"/"error_code"} 结构化旁路 dict——
    2026-08-19 注释合并：两处表述统一）结果
- **结构化旁路返回**（2026-08-15 四层审计 P1-7 文档化）：函数可返回
  dict 以携带旁路信息（loop 消费；模型只见 text——缓存字节零影响）：
  - {"text": str}：文本结果（等价 str 返回）
  - {"text": str, "media": [dict]}：媒体工具结果（媒体 Part 与文本分离）
  - {"text": str, "error_code": str}：结构化错误码（core/errors.py 五码
    之一——机器路由/审计；文案仍进模型）
- 参数类型会自动转换（字符串转整数/浮点数）
- 并行执行时结果按原始调用顺序返回
"""

from __future__ import annotations

import contextvars
import inspect
import re
import threading
import time
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from concurrent.futures import (
    FIRST_COMPLETED,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from typing import Any, Callable

# C1（2026-08-26）：工具失败哨兵——execute_parallel 异常映射点识别后
# 产出结构化字典结果（{"text","error_code"}——码走旁路不进模型字节）
from deeparche.core.errors import (
    TOOL_CANCELLED,
    TOOL_CRASH,
    TOOL_INVALID_ARGS,
    TOOL_TIMEOUT,
    ToolError,
)
from deeparche.core.call_grant import (
    CallGrant, CallGrantError, CallGrantRegistry)
from deeparche.core.call_lease import CallLease, CallLeaseRegistry
from deeparche.core.command_grammar import CommandGrammar


# 当前执行批次的可取消资源注册集（2026-08-18——工具取消内核）：
# - **threading.local 而非 contextvar**（实测：Python 3.12 ThreadPoolExecutor
#   线程不拷贝调用方 context——contextvar 不传播——工具线程读不到）；
#   execute_parallel 提交的包装函数在**工具线程内**设置本批注册集——
#   工具 fn 内可注册本批次的资源（Popen 对象或 callable 回调）——
#   execute_parallel 主线程遍历执行取消
# - 按资源形态分工（思维教训：Python 无结构化并发——不同资源天然不同
#   终止手段）：Popen → 内核杀进程树（可靠不依赖工具实现质量）；
#   callable → 调用（工具自实现协作式中断）
# - 缓存红线零影响：纯运行期执行层状态——不触碰装配期字节
class _BatchState(threading.local):
    """线程本地批次状态（registry=None = 非执行批次）。"""

    registry: set | None = None


_batch_state = _BatchState()

_grant_var: contextvars.ContextVar[CallGrant | None] = contextvars.ContextVar(
    "dach_call_grant", default=None)
_lease_var: contextvars.ContextVar[CallLease | None] = contextvars.ContextVar(
    "dach_call_lease", default=None)
_turn_token_var: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "dach_turn_token", default=None)
#: 正在执行工具调用的注册表（工具线程内；直接调用 fn() 时为 None）。
#: 只作**运行期诊断**：工具无法经参数拿到"自己在哪张注册表上执行"，
#: 而 scoped registry 每 agent 状态重建 ⇒ tools_audit 等诊断工具必须
#: 在**执行时**取当前实例，不能靠注册期闭包捕获的定义池。
_exec_registry_var: contextvars.ContextVar["ToolRegistry | None"] = (
    contextvars.ContextVar("dach_exec_registry", default=None))


def get_executing_registry() -> "ToolRegistry | None":
    """当前正在执行工具调用的注册表（工具线程内；非执行路径 = None）。

    `ToolRegistry.execute()` 在唯一执行边界设置；工具 fn 内经本函数读到
    **实际执行**的那张注册表（=/agent 切换后的 scoped registry）。
    """
    return _exec_registry_var.get()


def get_active_turn_token() -> Any | None:
    """当前工具线程的 TurnToken（协作式取消检查；工具线程内）。"""
    return _turn_token_var.get()


def get_active_call_grant() -> CallGrant | None:
    """当前工具调用的 CallGrant（工具线程内；协作式副作用前检查）。"""
    return _grant_var.get()


def get_active_call_lease() -> CallLease | None:
    """当前工具调用的 CallLease（工具线程内；资源登记/心跳）。"""
    return _lease_var.get()


def bind_call_grant(fn: Callable[..., str],
                    grant: CallGrant,
                    lease: CallLease | None = None) -> Callable[..., str]:
    """包装工具 fn：执行线程内激活 grant/lease；进入/退出都检查 active。"""
    def _wrapped(**kwargs):
        token = _grant_var.set(grant)
        lease_token = _lease_var.set(lease) if lease is not None else None
        prev_reg = _batch_state.registry
        if lease is not None:
            _batch_state.registry = lease.cancellables
        try:
            grant.ensure_active()
            if lease is not None and not lease.active:
                raise CallGrantError("工具调用 lease 已关闭")
            result = fn(**kwargs)
            grant.ensure_active()   # 迟到结果栅栏（执行完已撤销 ⇒ 丢弃）
            if lease is not None and not lease.active:
                raise CallGrantError("工具调用 lease 已关闭（迟到结果丢弃）")
            return result
        finally:
            _batch_state.registry = prev_reg
            if lease_token is not None:
                _lease_var.reset(lease_token)
            _grant_var.reset(token)
    return _wrapped


def get_active_cancellables() -> set | None:
    """当前执行批次的可取消资源注册集（工具线程内调用）。

    优先返回当前 CallLease.cancellables（M1.3b 单源）；无 lease 时回退
    批次 registry（兼容直接执行/旧测试路径）。
    """
    lease = _lease_var.get()
    if lease is not None:
        return lease.cancellables
    return _batch_state.registry


# ============================================================
# 后台执行取消槽（F8/S2 2026-09-19——声明式可取消）
# ============================================================
# 协议（ToolDef.cancel_factory）：
#   cancel_factory(args: dict) -> CancelSlot（可调用对象：调用 = 取消）
#   - 工厂在 **submit 时**求值（loop 后台分支；args = 本次调用参数快照）；
#   - 返回的槽交 BackgroundRunner 作 cancel_callback（取消/停滞超时时触发）；
#   - 执行期**协作交换**：loop 经 bind_cancel_slot 包装工具调用（不改工具
#     fn 签名）——执行线程内槽经 contextvar 可见（get_active_cancel_slot），
#     工具实现启动资源后 bind(终止器)；返回/异常时内核自动 unbind；
#   - 与同步路径 cancel_check 对照：两条语义并存（同步=批次注册集+内核轮询；
#     后台=声明式槽+级联回调）——不合并第三种；
#   - 缓存红线：纯运行期对象——不进 schema/请求字节（list_schemas 不读取）。
class CancelSlot:
    """一次后台执行的取消槽（可调用：调用 = 尽力终止；幂等）。"""

    __slots__ = ("_killer",)

    def __init__(self) -> None:
        self._killer: Callable[[], None] | None = None

    def bind(self, killer: Callable[[], None]) -> None:
        """登记终止器（工具执行线程内——资源启动后调用；末次登记生效）。"""
        self._killer = killer

    def unbind(self) -> None:
        """清除终止器（资源已结束——内核包装的 finally 调用；取消变 no-op）。"""
        self._killer = None

    def __call__(self) -> None:
        """取消（BackgroundRunner 级联回调——best-effort，不向上抛）。"""
        killer = self._killer
        if killer is not None:
            try:
                killer()
            except Exception:
                pass


_cancel_slot_var: contextvars.ContextVar[CancelSlot | None] = contextvars.ContextVar(
    "dach_cancel_slot", default=None)


def get_active_cancel_slot() -> CancelSlot | None:
    """当前后台执行的取消槽（工具执行线程内调用）。

    None = 非声明式后台执行（未声明 cancel_factory / 同步路径 / 直接调用）——
    工具按"无后台取消能力"处理（行为不变）。
    """
    return _cancel_slot_var.get()


def bind_cancel_slot(fn: Callable[..., str],
                     slot: CancelSlot) -> Callable[..., str]:
    """包装工具 fn：执行线程内激活取消槽（F8/S2——协作交换；不改工具签名）。

    内核（loop 后台分支）用本包装提交任务——任务线程内
    `get_active_cancel_slot()` 返回该槽；工具登记终止器后，级联回调（槽调用）
    即终止该资源。返回/异常时自动 unbind（资源已结束——幂等）。
    """
    def _wrapped(**kwargs):
        token = _cancel_slot_var.set(slot)
        try:
            return fn(**kwargs)
        finally:
            slot.unbind()
            _cancel_slot_var.reset(token)
    return _wrapped


# ============================================================
# Schema 自动推断——从函数类型注解生成 JSON Schema
# 理论依据：docs/理论起点「Agent 框架的极简理论」原则 4——
# "从类型注解自动生成 schema，不要手写 JSON"
# 实现参考：archive/legacy infer_input_schema（增强：参数描述/items/Union）
# 缓存安全：推断结果只依赖函数签名与 docstring（静态绑定），
# 同一会话内 schema 字节稳定，不影响工具列表缓存
# ============================================================

def _annotation_type(annotation: Any) -> dict:
    """类型注解 → JSON Schema 类型描述。

    支持：
    - 基本类型：str/int/float/bool/dict/list
    - 泛型：list[T] → array(items=...)、dict[str, T] → object
    - Optional[X] → X 的类型（可空）
    - Union[A, B] → anyOf
    - Literal → string（枚举值写入 enum）
    - 无注解 → 不写 type（未知类型，交给 LLM 判断）
    """
    if annotation is inspect.Signature.empty or annotation is Any:
        return {}

    # 基本类型
    if annotation is str:
        return {"type": "string"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is dict:
        return {"type": "object"}
    if annotation is list:
        return {"type": "array"}

    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)

    # Optional[X] / Union[X, None]（兼容 typing.Union 与 PEP 604 的 X | None）
    union_types = (typing.Union,)
    try:
        import types
        union_types = (typing.Union, types.UnionType)
    except AttributeError:
        pass
    if origin in union_types:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _annotation_type(non_none[0])
        if len(non_none) > 1:
            return {"anyOf": [_annotation_type(a) for a in non_none]}

    # 泛型容器
    if origin in (list, typing.List):
        schema = {"type": "array"}
        if args:
            item_schema = _annotation_type(args[0])
            if item_schema:
                schema["items"] = item_schema
        return schema
    if origin in (dict, typing.Dict):
        schema = {"type": "object"}
        if len(args) == 2:
            value_schema = _annotation_type(args[1])
            if value_schema:
                schema["additionalProperties"] = value_schema
        return schema
    if origin in (tuple, typing.Tuple):
        return {"type": "array"}
    if origin in (set, typing.Set):
        return {"type": "array"}

    # Literal["a", "b"] → string + enum
    if origin is typing.Literal:
        schema = {"type": "string"}
        values = [str(a) for a in args if not isinstance(a, type(None))]
        if values:
            schema["enum"] = values
        return schema

    return {"type": "string"}


def _extract_arg_descriptions(fn: Callable) -> dict[str, str]:
    """从 docstring 的参数段提取参数描述。

    支持两种段标记（中文注释规范下工具 docstring 可用中文结构词）：
        Args:     （英文，legacy 兼容）
        参数:      （中文）
    参数行格式：
        name: 描述文本
        name (int): 描述文本

    实现说明：逐行解析参数段——参数行匹配即记录，
    遇到非参数的非空行（如 Returns: / 返回: / 示例：）即结束段。
    """
    doc = inspect.getdoc(fn) or ""
    lines = doc.splitlines()
    in_args = False
    descriptions: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if stripped in ("Args:", "参数:"):
            in_args = True
            continue
        if not in_args:
            continue
        m = re.match(r"^(\w+)(?:\([^)]*\))?:\s*(.*)$", stripped)
        if m:
            descriptions[m.group(1)] = m.group(2).strip()
        elif stripped and not m:
            break  # 离开 Args 段（如 Returns: / 示例：）
    return descriptions


def infer_schema(fn: Callable) -> dict:
    """从函数类型注解自动推断参数 JSON Schema（理论原则 4 的落地）。

    设计原理（参考 legacy infer_input_schema + 生产级增强）：
    - inspect.signature 获取参数列表；get_type_hints 解析真实注解
      （兼容 `from __future__ import annotations`）
    - 无默认值的参数加入 required
    - 参数描述从 docstring Args 段自动提取
    - *args/**kwargs 不生成属性（不确定的参数交给 LLM 判断）
    - 显式传入 parameters 时（register/add）优先使用，不调用本函数

    缓存安全：结果只依赖函数签名与 docstring（静态绑定），会话内稳定。

    Args:
        fn: 工具函数

    Returns:
        JSON Schema（OpenAI 工具格式：{"type": "object", "properties", "required"}）

    使用示例：
        >>> def search(query: str, top_k: int = 5) -> str:
        ...     \"\"\"搜索知识库。
        ...     Args:
        ...         query: 搜索关键词
        ...         top_k: 返回条数
        ...     \"\"\"
        >>> infer_schema(search)
        {'type': 'object', 'properties': {'query': {'type': 'string', 'description': '搜索关键词'},
        ...  'top_k': {'type': 'integer', 'description': '返回条数'}}, 'required': ['query']}
    """
    try:
        signature = inspect.signature(fn)
    except (ValueError, TypeError):
        return {"type": "object", "properties": {}, "required": []}

    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}

    descriptions = _extract_arg_descriptions(fn)
    properties: dict[str, dict] = {}
    required: list[str] = []

    for name, parameter in signature.parameters.items():
        # 跳过 *args / **kwargs
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        annotation = hints.get(name, parameter.annotation)
        prop = _annotation_type(annotation)
        desc = descriptions.get(name)
        if desc:
            prop["description"] = desc
        properties[name] = prop
        if parameter.default is inspect.Signature.empty:
            required.append(name)

    return {
        "type": "object",
        "properties": properties,
        "required": required,
    }


def _merge_schema_hints(schema: dict[str, Any], hints: dict | None) -> dict[str, Any]:
    """schema 扩展入口（2026-08-18 P2——官方新支持特性注入）。

    官方 structured outputs 支持 anyOf/pattern/minItems/maxItems/递归 $ref
    （docs/协议规范/10 校监修正——2026-08-18）——保守推断子集之外的
    显式扩展：hints 顶层键直接并入；"properties" 下按属性名并入（属性级
    扩展如 pattern/minItems——浅合并——按键覆盖（同键 hint 覆盖基础字段——不整体替换 schema——
    2026-08-19 注释修正））。

    Args:
        schema: 推断/显式参数 schema
        hints: 扩展 hint 字典（None = 零行为变化——默认）

    Returns:
        合并后的 schema（原对象不改——返回新字典）
    """
    if not hints:
        return schema
    out = dict(schema)
    props = hints.get("properties")
    if props:
        merged = dict(out.get("properties") or {})
        for pname, phint in props.items():
            if pname in merged:
                merged[pname] = {**merged[pname], **phint}
            else:
                merged[pname] = phint
        out["properties"] = merged
    for k, v in hints.items():
        if k != "properties":
            out[k] = v
    return out


TRUNCATE_SUFFIX = "\n... [truncated]"

# 工具结果截断预算默认值（2026-09-13 默认开放——10000→20000；唯一声明：
# AgentLoop/BackgroundRunner/子代理链与 builtin 工具落盘判断同源引用；
# 产品经 [tools] result_truncate_limit 覆盖；0 = 禁用截断）
# 2026-10-19：20000 → 50000（用户裁定）——20k 字符 ≈ 5k token，长文件/长日志
# 常被截断；50k ≈ 12.5k token，相对 256k 窗口占比仍很小。超限仍走落盘+预览。
DEFAULT_RESULT_TRUNCATE_CHARS = 50000

# 并行工具执行的线程数默认值（唯一声明：`ToolRegistry.execute_parallel` 的
# max_workers 与 `AgentLoop.max_parallel_tools` 同源引用；2026-10-16 A2⑥：
# 此前两处各写 4 字面量——改一处不改另一处即"并行度双源"）。
# 2026-10-19：4 → 8（用户裁定）——4 个线程在"一轮里同时读多个文件 + 搜索 +
# 跑命令"的常见批量下会被串行化，拖长单轮墙钟；8 覆盖常见并行批量又不至于
# 在工具内部再起线程时过度抢占。产品经 `[agent] max_parallel_tools` 覆盖
# （>=1；调大即更多工具同时跑）。
DEFAULT_MAX_PARALLEL_TOOLS = 8


def truncate_result(text: str, limit: int | None) -> str:
    """工具/后台结果截断单源（2026-09-10——loop 与 background 共用）。

    语义：超限 → 截断 + 统一后缀；limit 空/None/0 → 原样返回（不限）。
    内核自洽兜底：未接落盘的工具（自定义/第三方）超预算时由此可见截断，
    不静默丢弃。此前 AgentLoop 与 BackgroundRunner 各写一份相同逻辑
    （后缀漂移风险）。默认值见 DEFAULT_RESULT_TRUNCATE_CHARS。
    """
    if limit and len(text) > limit:
        return text[:limit] + TRUNCATE_SUFFIX
    return text


_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_tool_name(name: str) -> str:
    """内核只校验 provider 可接受的 public_name 形态；不解析 namespace。"""
    text = str(name or "")
    if not _TOOL_NAME_RE.fullmatch(text):
        raise ValueError(
            f"工具名非法（仅 [A-Za-z0-9_-]，1..64 字符）: {name!r}")
    return text


@dataclass
class ToolDef:
    """工具定义，包含元数据用于安全策略和钩子系统。

    设计原理：
    - 使用 dataclass 简化工具定义
    - 元数据驱动，支持安全策略和钩子系统
    - 参数使用 JSON Schema 格式，兼容 OpenAI 工具格式

    字段说明：
        name: 工具名称（唯一标识）
        description: 工具描述（用于 LLM 理解工具用途）
        parameters: 参数定义（JSON Schema 格式）
        fn: 工具执行函数（必须返回字符串结果；或返回
            {"text", ["media"], ["error_code"]} 结构化旁路 dict——见模块
            docstring"注意事项"）

    元数据字段（用于安全策略和钩子）：
        read_only: 只读操作（如文件读取）
        writes_local: 写入本地文件
        network_access: 网络访问
        executes_code: 执行代码
        risk_level: 风险级别（"low" | "medium" | "high"）
        scope: 作用域（"global" | "session" | "mcp"）
        path_args: 路径参数名（如 ("path",)）——安全策略据此判定工作区外访问
            （工作区外路径按 external_path_default 决策：confirm/allow/deny）

    使用场景：
    - 定义内置工具（文件操作、Shell 执行等）
    - 定义 MCP 工具（由 MCP 服务器提供）
    - 定义 Skill 工具（由 Skill 提供）

    注意事项：
    - 工具名称必须唯一
    - 执行函数必须返回字符串（或 {"text"/"media"/"error_code"} 结构化旁路 dict——
    2026-08-19 注释合并：两处表述统一）
    - 参数定义必须符合 JSON Schema 规范
    """
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., str]
    # 元数据（用于安全策略和钩子）
    read_only: bool = False       # 只读操作
    writes_local: bool = False    # 写入本地文件
    network_access: bool = False  # 网络访问
    executes_code: bool = False   # 执行代码
    risk_level: str = "low"       # "low" | "medium" | "high"
    scope: str = "global"         # "global" | "session" | "mcp"
    path_args: tuple[str, ...] = ()  # 路径参数名（安全策略做工作区外判定）
    # permission：内核无状态字段（产品正在阅读其语义；当前不承担审批覆盖）。
    # 保留字段与 clone/复制路径；产品/内置工具不写入审批覆盖。
    permission: str | None = None
    # 资源声明（2026-08-25 权限内核 v3——模型 A 资源维度）：
    # 参数名 → 资源类型（{"path": "fs", "url": "net", "command": "cmd"}）——
    # 调用时参数值 → Resource 实例（多资源原子审批）。零逻辑声明（builtin
    # 只填映射——评估在内核 permission.py）。
    # 不进模型视图（list_schemas 三字段断言锁定——与 meta 同级不可见性——
    # 安全判定输入不暴露给被约束方）。
    # 旧 path_args 的外部路径判定语义并入（fs 资源越界 → 默认 ask）。
    resource_args: dict[str, str] | None = None
    # 异步执行三态（2026-08-03——对齐 permission 元数据模式）：
    # True = 强制后台执行（立即返回占位 + 完成注入）
    # False = 强制同步执行（覆盖全局默认）
    # None = 未声明——用 AgentLoop.default_async（全局默认，默认同步）
    # 注意：仅独立任务类工具适合异步（依赖链工具同步执行——见 ARCHITECTURE.md）
    background: bool | None = None
    # 声明式后台取消（F8/S2 2026-09-19）：工厂 submit 时求值得 CancelSlot
    # （可调用=取消；执行期工具经 get_active_cancel_slot 取槽并 bind 终止器）。
    # 未声明 = 后台任务不保证协作取消（行为不变）；不进入 schema（list_schemas
    # 只读 name/description/parameters）。
    cancel_factory: Callable[[dict], Any] | None = None
    # P6.1：inline（线程）| process（独立 worker process）。有 process_entry
    # 且未显式指定时默认 process；无 entry 显式 process 注册失败。
    run_mode: str = "inline"
    process_entry: str | None = None
    # schema 扩展入口（2026-08-18 P2——官方 JSON Schema 新支持特性注入）：
    # 官方 structured outputs 支持 anyOf/pattern/minItems/maxItems/递归 $ref
    # （10 文档校监修正）——保守推断子集之外的显式扩展（注册时 merge 进
    # parameters——顶层键直接并入；"properties" 下按属性名并入）。
    # 默认 None = 零行为变化（纯入口——非自动启用）
    schema_hints: dict | None = None


def _process_placeholder(**_kwargs: Any) -> str:
    """process 工具的 fn 占位（永不执行；防止 inline 误调用）。"""
    raise RuntimeError("process 工具必须在 ToolHost 执行，禁止 inline 调用")


def _validate_process_entry(entry: str) -> str:
    """校验 `module:func` 可导入且 callable；返回规范化入口。"""
    raw = str(entry or "").strip()
    module_name, sep, attr = raw.partition(":")
    if not sep or not module_name or not attr or " " in raw:
        raise ValueError(f"process_entry 非法（应为 module:func）: {entry!r}")
    try:
        import importlib
        mod = importlib.import_module(module_name)
        fn = getattr(mod, attr, None)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"process_entry 无法导入: {entry!r}（{exc}）") from exc
    if not callable(fn):
        raise ValueError(f"process_entry 不可调用: {entry!r}")
    return f"{module_name}:{attr}"


def _resolve_run_mode(fn: Callable[..., str] | None, meta: dict[str, Any]
                      ) -> tuple[str, str | None]:
    """注册期单源：默认 inline；有 process_entry 默认 process；非法失败。"""
    entry = meta.get("process_entry")
    entry = _validate_process_entry(entry) if entry else None
    raw_mode = meta.get("run_mode")
    if raw_mode is None:
        mode = "process" if entry else "inline"
    else:
        mode = str(raw_mode)
    if mode not in ("inline", "process"):
        raise ValueError(f"非法 run_mode: {mode!r}（应为 inline/process）")
    if mode == "process":
        if not entry:
            raise ValueError("run_mode=process 必须提供 process_entry")
        if fn is not None and fn is not _process_placeholder:
            if (getattr(fn, "__closure__", None)
                    or "<locals>" in str(getattr(fn, "__qualname__", ""))):
                raise ValueError(
                    "process 工具不接受闭包/局部 fn；请用模块级 process_entry")
    return mode, entry


def _report_execution_ms(timing: Callable[[int], None] | None,
                         started: float) -> None:
    """上报唯一执行边界耗时（毫秒）——计时回调失败不得影响工具结果。"""
    if timing is None:
        return
    try:
        timing(max(0, int((time.perf_counter() - started) * 1000)))
    except Exception:  # noqa: BLE001 —— 展示/审计元数据不阻断执行
        pass


@dataclass
class CommandDef:
    """用户命令（REPL /xxx 触发——展示层调用——用户免审批）。

    能力双通道注册（2026-08-25——分离注册重建）：
    - ToolDef 与 CommandDef 是同一内核能力注册的两类通道：
      ToolDef = 模型通道（list_schemas 进 tools 参数；风险/审查元数据）；
      CommandDef = 用户通道（REPL /xxx——免审批——用户明确调用）
    - 两者独立注册、独立管理——**不互相依赖**：命令可无对应工具
      （如 /tools——纯用户入口）；工具可无对应命令（如 file_read——
      纯模型能力）。共享函数是显式选择（命令 handler 闭包调工具 fn）。
    - handler 由展示层调用——ctx 为命令执行上下文（展示层构造——
      含 emit/confirm 等注入回调）——本层仅以 duck typing 传递
      （不 import 上层——builtin/展示层可注册命令而不破坏分层）。

    字段说明：
        name: 命令名（含 / 前缀——如 "/tools"）
        help: 帮助行（/help 列表展示）
        handler: 命令处理器（ctx, arg_str) -> None——ctx duck typing
        aliases: 别名（含 / 前缀——并入注册表查找）
        grammar: 唯一命令语法（core.command_grammar.CommandGrammar）；
            子命令/位置参数/flag/free_text 全部显式声明。不得用第二套位次表
            并行描述同一命令。
        extensions: **opaque** 扩展数据槽（任意产品/第三方命名空间映射）。
            core 只保存本字段：不读取、不解释、不执行；不进入模型 schema/
            事件/序列化/授权。语义由持有者（产品层/工具包）自行解释。
    """
    name: str
    help: str
    handler: Callable[[Any, str], None]
    aliases: tuple[str, ...] = ()
    grammar: CommandGrammar | None = None
    extensions: Mapping[str, Any] | None = None


#: 语义名：CommandDef 就是“用户命令规格”（CommandSpec）；同一对象，不是第二套实现。
CommandSpec = CommandDef


class ToolRegistry:
    """工具注册表，负责工具的注册、注销、查询和执行。

    设计原理：
    - 使用字典存储工具，按名称快速查找
    - 使用锁机制保证线程安全
    - 支持装饰器模式简化注册流程
    - 支持并行执行提高效率

    职责：
    - 工具注册和注销
    - 工具查询和列表
    - 工具执行（单次和并行）
    - 工具过滤（按名称或元数据）
    - 生成 OpenAI 格式的工具 Schema

    线程安全：
    - 所有修改操作（注册、注销）都使用锁保护
    - 查询操作不需要锁（字典读取是原子的）
    - 并行执行使用线程池，每个工具执行独立

    使用场景：
    - 注册内置工具（文件操作、Shell 执行等）
    - 注册 MCP 服务器提供的工具
    - 注册 Skill 提供的工具
    - 支持工具的并行执行以提高效率
    """

    def __init__(self) -> None:
        """初始化工具注册表。

        创建空的工具字典、命令字典和线程锁。
        """
        self._tools: dict[str, ToolDef] = {}
        self._commands: dict[str, CommandDef] = {}
        self._lock = threading.Lock()
        # M1.3a：本 registry 的 grant 容器（scope 装配可替换；无全局单例）
        self.grant_registry = CallGrantRegistry()
        # M1.3b：资源租约（scope 装配可替换；watchdog 由 scope 启动）
        self.lease_registry = CallLeaseRegistry()
        # P6.1：process 工具宿主（assembly/scope 注入；None = fail-closed）
        self.process_host = None

    def _insert(self, tool_def: ToolDef) -> None:
        """加锁写入 + 同名覆盖告警（register 与 add 共用——线程安全单点）。

        设计（2026-08-13 生产就绪）：此前 register 装饰器直接写 _tools——
        不加锁（与类 docstring"所有修改操作锁保护"矛盾）、无重复告警
        （同名覆盖静默——与 add 的告警语义不一致）。收敛为单点：两种
        注册路径共享同一插入逻辑。
        """
        with self._lock:
            # 同名覆盖告警（2026-08-05——历史事故：CLI shell 双注册同名覆盖
            # 导致沙箱版被直连版替换（沙箱失效）。覆盖可能是错误也可能是
            # 有意的重注册——stderr 提示暴露问题，不阻断）
            if tool_def.name in self._tools:
                import sys
                print(f"warning: 工具 '{tool_def.name}' 重复注册——旧定义被覆盖",
                      file=sys.stderr)
            self._tools[tool_def.name] = tool_def

    def register(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any] | None = None,
        **meta_kwargs: Any
    ):
        """装饰器：注册工具。

        设计原理：
        - 使用装饰器模式简化工具注册流程
        - 支持元数据配置（read_only、writes_local、network_access、executes_code、risk_level、scope）
        - 自动创建 ToolDef 并存储到注册表
        - parameters 省略时自动从函数类型注解推断（理论原则 4，见 infer_schema）

        Args:
            name: 工具名称（必须唯一）
            description: 工具描述
            parameters: 参数定义（JSON Schema 格式，省略时自动推断）
            **meta_kwargs: 元数据（read_only、writes_local、network_access、executes_code、risk_level、scope）

        Returns:
            装饰器函数

        使用示例：
            >>> registry = ToolRegistry()
            >>> @registry.register(
            ...     name="file_read",
            ...     description="读取文件内容",
            ...     parameters={"type": "object", "properties": {"path": {"type": "string"}}},
            ...     read_only=True
            ... )
            ... def file_read(path: str) -> str:
            ...     return f"Reading {path}"

        schema 自动推断示例（省略 parameters）：
            >>> @registry.register(name="search", description="搜索")
            ... def search(query: str, top_k: int = 5) -> str:
            ...     \"\"\"搜索。
            ...     Args:
            ...         query: 关键词
            ...         top_k: 返回条数
            ...     \"\"\"
        """
        def decorator(fn: Callable[..., str]) -> Callable[..., str]:
            schema = parameters if parameters is not None else infer_schema(fn)
            # 2026-08-13（生产就绪）：与 add 共享 _insert（加锁 + 重复告警）——
            # 此前直接写 _tools（无锁/无告警——与类 docstring 线程安全声明矛盾）
            self._insert(self._make_tool_def(
                name, description, fn, schema, meta_kwargs))
            return fn
        return decorator

    def _make_tool_def(self, name: str, description: str,
                       fn: Callable[..., str], schema: dict[str, Any],
                       meta_kwargs: dict[str, Any]) -> ToolDef:
        """ToolDef 构造单源（register/add 共用——2026-09-14）。

        两份各自构造曾发生"add 丢参"事故（H5 permission / H7 path_args 静默
        丢失）；单点构造保证两入口元数据完全一致（schema_hints 合并亦单点）。
        """
        validate_tool_name(name)
        mode, entry = _resolve_run_mode(fn, meta_kwargs)
        if fn is None:
            if mode != "process":
                raise ValueError("add() 的 inline 工具必须提供 fn")
            fn = _process_placeholder
        return ToolDef(
            name=name,
            description=description,
            parameters=_merge_schema_hints(
                schema, meta_kwargs.get("schema_hints")),
            fn=fn,
            read_only=meta_kwargs.get("read_only", False),
            writes_local=meta_kwargs.get("writes_local", False),
            network_access=meta_kwargs.get("network_access", False),
            executes_code=meta_kwargs.get("executes_code", False),
            risk_level=meta_kwargs.get("risk_level", "low"),
            scope=meta_kwargs.get("scope", "global"),
            path_args=tuple(meta_kwargs.get("path_args") or ()),
            permission=meta_kwargs.get("permission"),
            background=meta_kwargs.get("background"),
            cancel_factory=meta_kwargs.get("cancel_factory"),
            schema_hints=meta_kwargs.get("schema_hints"),
            resource_args=meta_kwargs.get("resource_args"),
            run_mode=mode,
            process_entry=entry,
        )

    def add(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any] | None = None,
        fn: Callable[..., str] | None = None,
        **meta_kwargs: Any
    ) -> ToolDef:
        """直接注册工具（非装饰器模式，线程安全）。

        设计原理：
        - 装饰器模式（register）需要代码结构配合，程序化注册
          （MCP 工具发现、repo_map 等运行时注册）无法使用装饰器
        - add() 提供直接注册语义：传入 fn 立即注册
        - 与 register() 共享 ToolDef 元数据（read_only/scope 等）
        - parameters 省略时自动从函数类型注解推断（理论原则 4，见 infer_schema）

        Args:
            name: 工具名称（必须唯一）
            description: 工具描述
            parameters: 参数定义（JSON Schema 格式，省略时自动推断）
            fn: 工具执行函数（必须返回字符串）
            **meta_kwargs: 元数据（read_only、writes_local、network_access、executes_code、risk_level、scope）

        Returns:
            创建的 ToolDef 实例

        使用示例：
            >>> registry = ToolRegistry()
            >>> registry.add(
            ...     name="echo", description="回显",
            ...     parameters={"type": "object", "properties": {}},
            ...     fn=lambda: "echo",
            ...     read_only=True,
            ... )
        """
        schema = (parameters if parameters is not None else
                  (infer_schema(fn) if fn is not None
                   else {"type": "object", "properties": {}}))
        # 2026-09-14（构造单源）：与 register 共用 _make_tool_def——元数据透传
        # 单点（H5 permission / H7 path_args 曾因两份构造各自漏参而静默丢失）
        tool_def = self._make_tool_def(name, description, fn, schema, meta_kwargs)
        # 2026-08-13（生产就绪）：与 register 共享 _insert（加锁 + 重复告警）
        self._insert(tool_def)
        return tool_def

    def unregister(self, name: str) -> bool:
        """注销工具（线程安全）。

        Args:
            name: 工具名称

        Returns:
            如果工具存在并成功注销返回 True，否则返回 False
        """
        with self._lock:
            if name in self._tools:
                del self._tools[name]
                return True
            return False

    def unregister_scope(self, scope: str) -> int:
        """注销指定作用域的所有工具（线程安全）。

        Args:
            scope: 作用域（"global" | "session" | "mcp"）

        Returns:
            注销的工具数量
        """
        with self._lock:
            to_remove = [name for name, tool in self._tools.items() if tool.scope == scope]
            for name in to_remove:
                del self._tools[name]
            return len(to_remove)

    def replace_scope(self, scope: str,
                      register: Callable[["ToolRegistry"], Any]) -> Any:
        """按 scope 原子替换工具集（内核通用原语——不触碰命令面）。

        语义（2026-12-01——工具源 scope 替换）：

        ```text
        snapshot
        -> unregister_scope(scope)
        -> register(self)
        -> 失败 restore(snapshot) 并原样抛出
        ```

        为什么需要：热重载/MCP server 刷新是在**已有**注册表上重新注册同 scope
        工具；若直接 `add()` 会走 `_insert` 的同名覆盖告警。先清该 scope 再做
        整组注册，预期刷新不产生告警；真正的跨源同名冲突仍由 `_insert` 可见。

        边界：
        - 只删除 `ToolDef.scope == scope` 的**工具**；命令与别名归包注册
          （`RegistrationPlan`）管理，本原语不得用于绕过包替换；
        - 快照/恢复沿用 `snapshot()` / `restore()` 的原地一次替换语义；
        - 注册函数由调用方提供，通常调用 `registry.add()`（可重复执行）。

        Args:
            scope: 要替换的工具归属 scope（如 `mcp__<server>`）
            register: 接收本注册表、执行整组注册的函数

        Returns:
            `register(self)` 的返回值
        """
        snapshot = self.snapshot()
        self.unregister_scope(scope)
        try:
            return register(self)
        except BaseException:
            self.restore(snapshot)
            raise

    def get(self, name: str) -> ToolDef | None:
        """根据名称获取工具。

        Args:
            name: 工具名称

        Returns:
            ToolDef 对象，如果不存在返回 None
        """
        return self._tools.get(name)

    def has(self, name: str) -> bool:
        """检查工具是否存在。

        Args:
            name: 工具名称

        Returns:
            如果工具存在返回 True，否则返回 False
        """
        return name in self._tools

    @property
    def names(self) -> list[str]:
        """所有已注册工具的名称列表。

        Returns:
            工具名称列表
        """
        return list(self._tools.keys())

    def list_all(self) -> list[ToolDef]:
        """所有已注册工具的定义列表。

        Returns:
            ToolDef 列表
        """
        return list(self._tools.values())

    def list_schemas(self) -> list[dict]:
        """生成 OpenAI 格式的工具 Schema 列表（按名称排序以保持稳定哈希）。

        设计原理：
        - 按名称排序确保相同工具集生成相同的 Schema 列表
        - 稳定的哈希值有助于缓存和比较

        Returns:
            OpenAI 格式的工具 Schema 列表
        """
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]

    # ============================================================
    # 命令管理（2026-08-25——能力双通道注册：CommandDef 用户通道）
    # 模型视图（list_schemas）零命令——用户视图（find_command）零工具——
    # 双视图原生（无派生无过滤）。clone 默认不拷命令（命令是 REPL 全局层）；
    # 批量刷新需要"工具+命令"一起进副本时显式 `copy_commands=True`
    # （2026-11-30 P2a——热重载 clone/restore 命令面保留的根入口）。
    # ============================================================

    def add_command(self, command: CommandDef) -> None:
        """注册用户命令（同名替换——幂等——线程安全）。

        2026-08-25（分离注册重建）：命令独立注册（可无对应工具）。
        同名替换而非抛错（与 _insert 的工具覆盖告警同语义）——防重复
        装配/热重载误触。别名并入查找表（find_command 精确命中）。

        Args:
            command: 命令定义（name 含 / 前缀）
        """
        with self._lock:
            # 同名替换必须连旧别名一起清掉：否则旧 alias 仍指向旧 CommandDef，
            # 包替换/热重载后“旧命令不可执行”会被别名绕过。
            old = self._commands.get(command.name)
            if old is not None and old is not command:
                for key, value in list(self._commands.items()):
                    if value is old:
                        del self._commands[key]
            self._commands[command.name] = command
            for alias in command.aliases:
                self._commands[alias] = command

    def unregister_command(self, name: str) -> bool:
        """注销命令及其全部别名（包原子替换/卸载用）。"""
        with self._lock:
            command = self._commands.get(name)
            if command is None:
                return False
            for key, value in list(self._commands.items()):
                if value is command:
                    del self._commands[key]
            return True

    def find_command(self, text: str) -> CommandDef | None:
        """按输入解析命令（"/tools x" → CommandDef；别名解析）。

        Args:
            text: 用户输入（含 / 前缀）

        Returns:
            CommandDef；未命中返回 None
        """
        name = text.split()[0].lower() if text.split() else text
        return self._commands.get(name)

    def list_commands(self) -> list[CommandDef]:
        """全部命令（按 name 去重排序——/help 展示）。

        Returns:
            CommandDef 列表（别名不重复计入）
        """
        seen: set[str] = set()
        result = []
        for command in self._commands.values():
            if command.name not in seen:
                seen.add(command.name)
                result.append(command)
        return sorted(result, key=lambda c: c.name)

    def command_names(self) -> list[str]:
        """全部命令名（含别名）——Tab 补全单源。

        Returns:
            排序后的命令名列表（含 / 前缀）
        """
        return sorted(self._commands.keys())

    def snapshot(self) -> dict:
        """注册表内容快照（**原地恢复**用——批量变更的一致性原语）。

        为什么需要（与 `clone()` 的分工）：**批量变更**（成组注册 / 注销）若**中途
        失败**，注册表可能停在"半新半旧"（部分条目已改、其余未改）⇒ 需要"回到变更
        前"的能力。`clone()` 返回**新实例**（视图构建用），无法把内容写回**同一
        对象**——而调用方与既有视图持有的是同一份注册表引用 ⇒ 必须有"原地恢复"的
        数据来源。

        约定（与 `clone()` 一致）：批量变更只**增删字典条目**、不原地修改 ToolDef
        字段 ⇒ 浅拷贝字典即可（对象引用共享是安全的）。

        Returns:
            `{"tools": {名: ToolDef}, "commands": {名: CommandDef}}`（浅拷贝；
            命令键**始终存在**——空字典表示"该快照拥有空命令面"）
        """
        with self._lock:
            return {"tools": dict(self._tools),
                    "commands": dict(self._commands)}

    def restore(self, snap: dict) -> None:
        """把注册表内容**一次替换**为快照（批量变更的接管 / 失败回退）。

        语义：只替换内容（`_tools` / `_commands`），**对象身份不变** ⇒ 调用方与既有
        视图持有的引用继续有效（视图重建由调用方按需触发）。

        **为什么是"一次替换"而不是"逐条增删"**（2026-10-14）：读方（`names` /
        `list_all` / `list_schemas`）**不加锁**（依赖"字典读取原子"）——若逐条变更
        （先 `clear()` 再 `update()`），并发读方会观测到**中间态**（甚至**空工具面**，
        而 `list_schemas()` 正是每轮请求构建时调用）。这里用**一次属性赋值**
        （CPython `STORE_ATTR` 原子）⇒ 读方要么看到旧内容、要么看到新内容，
        **永不观测到空 / 半态**。

        命令键缺省（2026-11-30 P2a）：快照**没有** `"commands"` 键时保留当前
        命令面，而不是按空集合覆盖。`clone()` 默认不拷命令 ⇒ 若调用方直接
        `restore(clone.snapshot())`，缺键语义可防止"工具刷新顺带清空命令面"；
        需要刷新命令的调用方应 `clone(copy_commands=True)`（快照含完整命令键）。
        """
        with self._lock:
            self._tools = dict(snap.get("tools") or {})
            if "commands" in snap:
                self._commands = dict(snap.get("commands") or {})

    def clone(
        self,
        *,
        allow: set[str] | None = None,
        deny: set[str] | None = None,
        include: set[str] | None = None,
        exclude: set[str] | None = None,
        copy_commands: bool = False,
    ) -> ToolRegistry:
        """复制注册表并过滤——返回新实例（智能体切换视图用，原注册表零触碰）。

        设计（2026-08-03）：filter() 是原地修改——智能体切换（/agent）需要
        "master 全量 → 预设视图"的不可逆安全切换：每次从 master 克隆新视图并
        替换 loop.tools，切回时 master 不受污染（MCP/内置工具始终可恢复）。

        2026-08-19 阶段2（统一视图构建器——唯一 ToolDef 拷贝实现）：clone
        成为主/子代理/恢复三处视图过滤的**唯一实现**（此前 subagent.py 与
        cli/main.py resume 各有一份手写拷贝循环——ToolDef 字段漂移风险）。
        - include：强制保留集（白名单视图的编排工具——存在才并入 allow——
          与 allow 同时使用时语义 = "白名单 + 必要工具"；allow=None 时忽略
          （全保留已含））
        - exclude：硬排除集（即使 allow 含也移除——最后应用——由调用方按
          视图语义显式给出；管理工具族是 `builtin:subagent` 普通包，不再
          由本层/子代理构建器恒排除——包存在只由 `[tools.policy]` 决定）

        Args:
            allow: 只保留这些工具名（None = 全部）
            deny: 移除这些工具名（None = 不移除）
            include: 强制保留工具名（存在才并入 allow——None = 不并入）
            exclude: 硬排除工具名（最后应用——None = 不排除）
            copy_commands: 是否把命令面（含别名）一并复制到副本。默认 False
                保持"视图 = 纯工具"契约；批量刷新（热重载）传 True，使副本
                快照可用于 `restore()` 保留/更新命令面（2026-11-30 P2a）。

        Returns:
            新的 ToolRegistry（工具定义完整拷贝——fn 引用共享，安全）
        """
        new_registry = ToolRegistry()
        # M1.3a：视图共享所属 scope 的 grant registry（不新建第二授权域）
        new_registry.grant_registry = self.grant_registry
        _allow = set(allow) if allow is not None else None
        if include is not None and _allow is not None:
            _allow = _allow | {n for n in include if n in self._tools}
        with self._lock:
            commands = dict(self._commands) if copy_commands else None
            for name, tool in self._tools.items():
                if _allow is not None and name not in _allow:
                    continue
                if deny is not None and name in deny:
                    continue
                if exclude is not None and name in exclude:
                    continue
                new_registry.add(
                    name=tool.name,
                    description=tool.description,
                    parameters=tool.parameters,
                    fn=tool.fn,
                    read_only=tool.read_only,
                    writes_local=tool.writes_local,
                    network_access=tool.network_access,
                    executes_code=tool.executes_code,
                    risk_level=tool.risk_level,
                    scope=tool.scope,
                    path_args=tool.path_args,
                    permission=tool.permission,
                    background=tool.background,
                    # 2026-08-19 阶段1（ToolDef 拷贝单源修复）：schema_hints
                    # 补齐——此前缺漏导致经 clone 的工具 structured outputs
                    # 扩展静默丢失（与 _build_child_tools 手写拷贝同族漂移）
                    schema_hints=tool.schema_hints,
                    # 2026-08-25（权限内核 v3）：resource_args 拷贝
                    # （clone 视图继承资源声明——审批接线用）
                    resource_args=tool.resource_args,
                    # 2026-10-21（REAL-05）：后台取消工厂必须随视图拷贝；
                    # 此前漏拷 ⇒ 子代理/预设视图的后台 shell 无法取消。
                    cancel_factory=tool.cancel_factory,
                    run_mode=tool.run_mode,
                    process_entry=tool.process_entry,
                )
            if commands is not None:
                # 命令表整体复制（含别名键——别名也是 find_command 的入口）。
                new_registry._commands = commands
        return new_registry

    def _coerce_args(self, tool: ToolDef, arguments: dict[str, Any]) -> dict[str, Any]:
        """参数类型强制转换（共享方法）。

        设计原理：
        - LLM 通过 JSON 传递参数，整数/数字类型可能以字符串形式到达
        - 根据工具的参数 Schema 进行类型转换
        - 转换失败时保持原值

        Args:
            tool: 工具定义
            arguments: 原始参数字典

        Returns:
            类型转换后的参数字典

        示例：
            >>> tool = ToolDef(name="test", description="", parameters={"properties": {"count": {"type": "integer"}}}, fn=lambda **kwargs: "")
            >>> _coerce_args(tool, {"count": "42"})
            {'count': 42}
        """
        coerced = {}
        for k, v in arguments.items():
            if k in tool.parameters.get("properties", {}):
                prop_type = tool.parameters["properties"][k].get("type")
                if prop_type == "integer" and isinstance(v, str):
                    try:
                        v = int(v)
                    except ValueError:
                        pass
                elif prop_type == "number" and isinstance(v, str):
                    try:
                        v = float(v)
                    except ValueError:
                        pass
            coerced[k] = v
        return coerced

    def execute(self, name: str, arguments: dict[str, Any], *,
                timing: Callable[[int], None] | None = None) -> str:
        """执行工具。

        Args:
            name: 工具名称
            arguments: 工具参数
            timing: 实际 handler/process host 执行耗时回调（毫秒；
                仅执行边界内调用——不含 grant/lease/排队/审批等待）

        Returns:
            工具执行结果（字符串）

        Raises:
            KeyError: 工具不存在
            Exception: 工具执行异常（由调用方捕获——P0-1 修复：此前吞异常返回
                "Error: ..." 字符串导致 is_error 恒 False、on_tool_error 语义失效；
                调用方（execute_parallel）据此正确标记 error 状态）
        """
        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(f"tool '{name}' not found")
        # 2026-11-13（OUT-000233 T1）：在**唯一执行边界**执行 required
        # 契约——schema 声明与运行时执行不得分离；只校验 required，
        # 不做全量 JSON Schema；文案只含参数名/描述，不泄漏内部函数名。
        required = list((tool.parameters or {}).get("required") or [])
        missing = [key for key in required if key not in arguments]
        if missing:
            props = (tool.parameters or {}).get("properties") or {}
            parts = []
            for key in missing:
                desc = str((props.get(key) or {}).get("description") or "").strip()
                parts.append(f"{key}（{desc}）" if desc else key)
            raise ToolError(
                f"缺少必填参数：{'、'.join(parts)}",
                code=TOOL_INVALID_ARGS)
        grant = _grant_var.get()
        lease = _lease_var.get()
        own_grant = grant is None
        if own_grant:
            try:
                grant = self.grant_registry.issue(name, arguments)
            except CallGrantError as exc:
                raise ToolError(str(exc), code=TOOL_CANCELLED) from exc
        if not self.grant_registry.validate(grant):
            raise ToolError("工具调用授权已失效（取消或 registry 重建）",
                            code=TOOL_CANCELLED)
        own_lease = lease is None
        lease_token = None
        prev_reg = _batch_state.registry
        if own_lease:
            try:
                lease = self.lease_registry.create(
                    grant, timeout_s=getattr(self, "lease_timeout_s", None))
            except Exception as exc:  # noqa: BLE001
                raise ToolError(f"无法建立工具资源租约: {exc}",
                                code=TOOL_CANCELLED) from exc
            lease_token = _lease_var.set(lease)
            _batch_state.registry = lease.cancellables
        exec_registry_token = _exec_registry_var.set(self)
        try:
            try:
                grant.ensure_active()
            except CallGrantError as exc:
                raise ToolError(str(exc), code=TOOL_CANCELLED) from exc
            if lease is not None and not lease.active:
                raise ToolError("工具调用资源租约已关闭",
                                code=TOOL_CANCELLED)
            if str(getattr(tool, "run_mode", "inline")) == "process":
                host = self.process_host
                if host is None:
                    raise ToolError(
                        "process 工具无 ToolHost（装配缺失；拒绝降级 inline）",
                        code=TOOL_CRASH)
                _t0 = time.perf_counter()
                try:
                    _res = host.run(tool.process_entry or "", arguments,
                                    grant=grant, lease=lease)
                finally:
                    _report_execution_ms(timing, _t0)
                if _res.error_code:
                    raise ToolError(_res.text, code=_res.error_code,
                                    outcome=_res.outcome)
                result = {"text": _res.text, "outcome": _res.outcome}
            else:
                _kwargs = self._coerce_args(tool, arguments)
                _t0 = time.perf_counter()
                try:
                    result = tool.fn(**_kwargs)
                finally:
                    _report_execution_ms(timing, _t0)
            if lease is not None and not lease.active:
                raise ToolError("工具调用结果已丢弃（租约已关闭）",
                                code=TOOL_CANCELLED)
            if own_lease:
                lease.worker_finished()
                lease.complete()
            elif own_grant:
                self.grant_registry.settle(grant)
            return result
        except Exception:
            if own_lease:
                lease.worker_finished()
                lease.complete()   # 已关闭租约是 no-op；清理仍执行
            elif own_grant:
                self.grant_registry.settle(grant)
            raise
        finally:
            _exec_registry_var.reset(exec_registry_token)
            _batch_state.registry = prev_reg
            if lease_token is not None:
                _lease_var.reset(lease_token)

    def execute_parallel(
        self,
        calls: list[dict[str, Any]],
        max_workers: int = DEFAULT_MAX_PARALLEL_TOOLS,
        tick: Callable[[], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        lifecycle: Callable[..., None] | None = None,
        turn_token: Any | None = None,
        timing: Callable[[str, str, int, bool], None] | None = None,
    ) -> list[tuple[str, str, str, bool] | dict]:
        """并行执行多个工具调用。

        设计原理：
        - 使用线程池实现并行执行
        - 单个调用时直接执行，避免线程池开销
        - 结果按原始调用顺序返回

        Args:
            calls: 工具调用列表，每个元素包含 id、name、arguments
            max_workers: 最大工作线程数（默认单源 = `DEFAULT_MAX_PARALLEL_TOOLS`
                =4——与 `AgentLoop.max_parallel_tools` 同值同源）
            tick: 等待期间回调（每轮 as_completed 循环调用——2026-08-05：
                父线程等待工具执行时可处理子代理待决审批等（弹窗）——
                tick 由上层注入（如 background_runner.tick）——core 不感知
                审批语义，仅提供通用等待期工作机会
            cancel_check: 取消检查回调（2026-08-18——工具取消内核）：等待
                期每轮调用——返回 True 触发取消：遍历注册集终止未完成资源
                （Popen→内核杀进程树 / callable→调用）——未完成调用补
                TOOL_CANCELLED 结果（tool_call↔tool_result 配对完整——
                模型上下文一致——防误判真实失败）
            timing: 工具执行耗时回调（call_id, tool_name, duration_ms,
                read_only）——仅在工具 handler/process host 实际执行后调用；
                未执行（未知工具/取消未启动）不调用

        Returns:
            结果列表，每个元素为 (call_id, name, result, is_error) 元组

        注意事项：
        - 工具执行函数必须是线程安全的
        - 结果按原始调用顺序返回，而非完成顺序
        """
        # 本批次注册集（threading.local——包装函数在工具线程内设置；
        # 主线程设置供单调用路径与取消遍历读取）
        reg = set()
        _batch_state.registry = reg
        try:
            if (len(calls) == 1 and tick is None and cancel_check is None
                    and lifecycle is None and turn_token is None):
                # 无 tick/取消需求：单调用直接执行（避免线程池开销——原设计）
                c = calls[0]
                try:
                    per_call = None
                    if timing is not None:
                        _tool = self.get(c["name"])
                        _ro = bool(getattr(_tool, "read_only", False))
                        _cid, _name = c["id"], c["name"]

                        def per_call(ms, _cid=_cid, _name=_name, _ro=_ro):
                            timing(_cid, _name, ms, _ro)

                    result = self.execute(c["name"], c["arguments"],
                                          timing=per_call)
                    return [(c["id"], c["name"], result, False)]
                except ToolError as exc:
                    # C1（2026-08-26）：哨兵异常 → 结构化字典结果（码走旁路）
                    return [(c["id"], c["name"], exc.to_result(), True)]
                except Exception as exc:
                    return [(c["id"], c["name"], f"Error: {exc}", True)]

            # 取消发生在派发前 / registry 已关闭：不 issue、不提交任何工具。
            if (not self.grant_registry.accepting
                    or (cancel_check is not None and cancel_check())):
                return [(c["id"], c["name"],
                         {"text": "Error: 工具已被取消（用户中断回合）",
                          "error_code": TOOL_CANCELLED}, True)
                        for c in calls]
            results = []
            # M1.3b：长工具/短工具分离有界池——长工具（executes_code /
            # background / 声明式 cancel）占慢池，不饿死短工具。
            _slow_workers = max(1, min(2, max_workers))
            pool = ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="tool-fast-")
            slow_pool = ThreadPoolExecutor(
                max_workers=_slow_workers,
                thread_name_prefix="tool-slow-")
            try:
                future_to_call = {}
                future_to_grant = {}
                future_to_lease = {}
                for c in calls:
                    grant = self.grant_registry.issue(
                        c["name"], c["arguments"])
                    lease = self.lease_registry.create(
                        grant, timeout_s=getattr(self, "lease_timeout_s", None))
                    if lifecycle is not None:
                        try:
                            lifecycle("start", c, grant,
                                      self.get(c["name"]))
                        except Exception as exc:  # noqa: BLE001
                            results.append((
                                c["id"], c["name"],
                                {"text": f"Error: 工具未启动（{exc}）",
                                 "error_code": TOOL_CANCELLED}, True))
                            grant.revoke("start_failed")
                            lease.close("start_failed")
                            continue
                    _tool = self.get(c["name"])
                    _slow = bool(_tool is not None and (
                        getattr(_tool, "executes_code", False)
                        or getattr(_tool, "background", False)
                        or getattr(_tool, "cancel_factory", None) is not None))
                    _executor = slow_pool if _slow else pool
                    per_call = None
                    if timing is not None:
                        _ro = bool(getattr(_tool, "read_only", False))
                        _cid, _name = c["id"], c["name"]

                        def per_call(ms, _cid=_cid, _name=_name, _ro=_ro):
                            timing(_cid, _name, ms, _ro)

                    future = _executor.submit(
                        self._execute_in_batch, c["name"],
                        c["arguments"], grant, lease, turn_token, per_call)
                    future_to_call[future] = c
                    future_to_grant[future] = grant
                    future_to_lease[future] = lease

                pending = set(future_to_call)
                while pending:
                    if tick is not None:
                        # 等待期工作（2026-08-05）：子代理待决审批弹窗等——
                        # 父线程在等待工具执行时保持交互能力（死锁解除）。
                        # 每 0.1s 轮询调 tick——pending 审批可能任意时刻到达
                        tick()
                    if cancel_check is not None and cancel_check():
                        # 取消（OUT-000883 T2）：复用既有 CallGrant/CallLease
                        # 单源；不等待 worker、不固定 sleep：
                        # 1) 撤销全部 active grant；
                        # 2) 未启动 future 先 cancel 并标记 worker_finished
                        #    （worker 从未运行，不误标 leaked）；
                        # 3) lease close_all 清理已登记资源（process 优先）；
                        #    关闭后迟到的资源登记由 lease 立即回收；
                        # 4) _cancel_active 兜底既有注册集清理。
                        self.grant_registry.revoke_all("cancelled")
                        cancelled_before_start = {}
                        for f in pending:
                            _cancelled = f.cancel()
                            cancelled_before_start[f] = _cancelled
                            if _cancelled:
                                try:
                                    future_to_lease[f].worker_finished()
                                except Exception:  # noqa: BLE001
                                    pass
                        self.lease_registry.close_all("cancelled")
                        self._cancel_active()
                        for f in pending:
                            c = future_to_call[f]
                            if cancelled_before_start.get(f):
                                attempt_status = "cancelled"
                            elif f.done():
                                attempt_status = "unknown"
                            else:
                                attempt_status = "leaked"
                            if lifecycle is not None:
                                try:
                                    lifecycle("end", c, future_to_grant[f],
                                              self.get(c["name"]), None, True,
                                              attempt_status=attempt_status)
                                except Exception:  # noqa: BLE001
                                    pass
                            results.append((
                                c["id"], c["name"],
                                {"text": "Error: 工具已被取消（用户中断回合）",
                                 "error_code": TOOL_CANCELLED},
                                True))
                        break
                    done, pending = wait(pending, timeout=0.1,
                                         return_when=FIRST_COMPLETED)
                    for future in done:
                        c = future_to_call[future]
                        grant = future_to_grant[future]
                        lease = future_to_lease[future]
                        if (not grant.active
                                or not self.grant_registry.validate(grant)
                                or lease.status in ("timeout", "cancelled")):
                            _code = (TOOL_TIMEOUT
                                     if getattr(grant, "reason", "") == "timeout"
                                     else TOOL_CANCELLED)
                            if lifecycle is not None:
                                try:
                                    # 已启动但结果被撤销/超时丢弃 ⇒ 副作用 unknown
                                    lifecycle("end", c, grant,
                                              self.get(c["name"]), None, True,
                                              attempt_status="unknown")
                                except Exception:  # noqa: BLE001
                                    pass
                            if lease.active:
                                lease.close("cancelled")
                            results.append((
                                c["id"], c["name"],
                                {"text": "Error: 工具结果已丢弃（调用已撤销或超时）",
                                 "error_code": _code}, True))
                            continue
                        try:
                            result = future.result()
                            if lifecycle is not None:
                                try:
                                    lifecycle("end", c, grant,
                                              self.get(c["name"]),
                                              result, False)
                                except Exception:  # noqa: BLE001
                                    pass
                            lease.worker_finished()
                            lease.complete()
                            results.append((c["id"], c["name"], result, False))
                        except ToolError as exc:
                            # C1：哨兵异常 → 结构化字典结果（码走旁路）
                            if lifecycle is not None:
                                try:
                                    lifecycle("end", c, grant,
                                              self.get(c["name"]),
                                              exc.to_result(), True)
                                except Exception:  # noqa: BLE001
                                    pass
                            lease.worker_finished()
                            lease.complete()
                            results.append((c["id"], c["name"], exc.to_result(), True))
                        except Exception as exc:
                            if lifecycle is not None:
                                try:
                                    lifecycle("end", c, grant,
                                              self.get(c["name"]),
                                              str(exc), True)
                                except Exception:  # noqa: BLE001
                                    pass
                            lease.worker_finished()
                            lease.complete()
                            results.append((c["id"], c["name"], f"Error: {exc}", True))
            finally:
                # 非阻塞退出：取消/异常路径不得等待未完成 worker；
                # 已提交但未运行的 future 取消，迟到结果由 grant/lease 栅栏拒绝。
                pool.shutdown(wait=False, cancel_futures=True)
                slow_pool.shutdown(wait=False, cancel_futures=True)
            # 按原始顺序排序
            call_id_order = {c["id"]: i for i, c in enumerate(calls)}
            results.sort(key=lambda r: call_id_order.get(r[0], 0))
            return results
        finally:
            _batch_state.registry = None

    def _execute_in_batch(self, name: str, arguments: dict[str, Any],
                          grant: CallGrant, lease: Any,
                          turn_token: Any | None = None,
                          timing: Callable[[int], None] | None = None) -> str:
        """批次执行包装：工具线程内绑定 grant+lease+turn token。

        资源注册集 = lease.cancellables（唯一来源；不再另建批次 set）。
        """
        prev = _batch_state.registry
        _batch_state.registry = lease.cancellables
        token = _grant_var.set(grant)
        lease_token = _lease_var.set(lease)
        ttoken = _turn_token_var.set(turn_token)
        try:
            return self.execute(name, arguments, timing=timing)
        finally:
            _turn_token_var.reset(ttoken)
            lease.worker_finished()
            _lease_var.reset(lease_token)
            _grant_var.reset(token)
            _batch_state.registry = prev

    def _cancel_active(self) -> None:
        """终止本批次全部已注册的可取消资源（2026-08-18——工具取消内核）。

        按资源形态分工（思维教训：不统一抽象——Python 无结构化并发）：
        - subprocess.Popen → 内核杀进程树（_kill_process_tree——可靠）
        - callable → 调用（工具自实现协作式中断——如子代理 loop.cancel）
        注册集 clear——线程安全的 set 操作原子（GIL）。

        注册窗口（2026-08-18 真实竞态）：旧实现靠固定 sleep 等待迟到登记；
        OUT-000883 T2 起由 CallLease.cancellables 在关闭态立即回收迟到资源，
        取消路径不再固定 sleep（不阻塞取消结果返回）。
        """
        reg = _batch_state.registry
        if not reg:
            return
        import subprocess as _sp
        from deeparche.core.sandbox import _kill_process_tree
        for item in list(reg):
            try:
                if isinstance(item, _sp.Popen):
                    _kill_process_tree(item)
                elif callable(item):
                    item()
            except Exception:
                pass
        reg.clear()
