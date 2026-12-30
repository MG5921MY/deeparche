"""subagent_config —— subagent.py 拆分（批 A，纯搬运）：类型/结果/解析。

包含 SubAgentConfig / SubAgentResult / parse_subagent_policy /
_session_name / _SubagentDeny；subagent.py 原样 re-export。
0.50.0：内联 `[agents.<name>]` 配置格式已删除（唯一来源 = agent 预设目录），
`SubAgentConfig` 仅保留运行期契约。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from deeparche.core.subagent_result import normalize_subagent_label  # noqa: F401


# ============================================================
# `[model_calls]` section 级合并（纯结构；产品/平台同一实现）
# ============================================================

def merge_model_call_sections(global_model_calls: dict | None,
                              agent_model_calls: dict | None) -> dict | None:
    """全局 ⊕ agent `[model_calls]` → effective（section 级精准覆盖）。

    - agent 缺失（None）或空表 → 继承全局；
    - agent 出现的每个 section **整体替换**全局同名 section；
    - 未出现的 section 继承全局；section 内不做 key merge；
    - 两侧都缺失 → None。
    """
    if agent_model_calls is None:
        return copy.deepcopy(global_model_calls) \
            if global_model_calls is not None else None
    if not agent_model_calls:
        return copy.deepcopy(global_model_calls) \
            if global_model_calls is not None else {}
    effective = copy.deepcopy(global_model_calls or {})
    for name, section in agent_model_calls.items():
        effective[name] = copy.deepcopy(section)
    return effective


# ============================================================
# 数据结构
# ============================================================

@dataclass
class SubAgentConfig:
    """子代理运行期类型定义（唯一来源 = agent 预设目录 `mode="all"`）。

        字段：
            name: 子代理类型名（模型调用名）
            description: 模型匹配依据（必须能区分不同子代理的用途）
            tool_policy: `[tools.policy]` 六字段（None = 只用全局策略）
            execution_mode: 执行模式约束：
                "auto"（默认）: 由模型 background 参数决定
                "sync"       : 强制同步（忽略模型 background=true）
                "async"      : 强制异步（忽略模型 background=false）
        """

    name: str
    description: str = ""
    tool_policy: Any = None
    execution_mode: str = "auto"  # "auto" | "sync" | "async"（约束语义）
    # 持久化开关（有状态子代理）：true（默认）= 对话落盘，可续接。
    persistent: bool = True
    # 运行期实例配置（由预设 `[hooks].paths` / `[agent] max_turns` 透传；
    # 运行期 subagent 调用参数仍可覆盖）：
    hooks: list[str] | None = None
    max_turns: int | None = None
    # 智能体级提示与能力（agent.toml section 形状；路径已绝对化）：
    #   system_prompt: system.md 倾向文本
    #   skills: `[skills].directories`
    #   tools: `[tools].paths`
    #   mcp: `[[mcp.servers]]`
    #   sampling: `[agent]` 采样字段
    #   prompts: `[prompts]` 整表（None = 全局）
    #   model_calls: `[model_calls]` section 覆盖表（None/空 = 全局）
    #   *_mode: 与全局的合并模式（extend / replace）
    system_prompt: str = ""
    skills: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    mcp: list[dict] = field(default_factory=list)
    sampling: Any = None
    prompts: dict | None = None
    model_calls: dict | None = None
    tools_mode: str = "extend"
    skills_mode: str = "extend"
    mcp_mode: str = "extend"
    hooks_mode: str = "extend"
    base_dir: str | None = None

    def effective_background(self, requested: bool | None) -> bool:
        """执行模式约束 → 实际后台标记（三层优先级：类型约束 > 模型参数 > 默认同步）。

        Args:
            requested: 模型传入的 background 参数（None = 未传）

        Returns:
            True = 后台执行；False = 同步执行
        """
        if self.execution_mode == "sync":
            return False
        if self.execution_mode == "async":
            return True
        return bool(requested)  # auto：模型决定（缺省同步）


@dataclass
class SubAgentResult:
    """子代理执行结果（结构化回传——对齐 kilocode <task> / MiMo <actor_result>）。

    字段：
        status: "ok" | "error" | "denied"（denied = enabled/max_depth/模型选择
            开关/持久化/配额/所有权等校验拒绝）；
            **"cancelled"（T4 2026-10-05）** = 用户取消且 `flush=true`
            回收了部分产出——**消费方必须显式处理**（不得当成功；正文带
            `[已取消——以下为部分产出]` 前缀）
        output: 子代理最终输出（文本）
        subagent_id: 子代理标识
        depth: 嵌套深度（根=0——子=父+1；调用门 = [subagent] max_depth，
            0=不限；工具 schema 不随 depth 变化）
        usage: 子代理 usage（None = 无上报；独立记账——进自己的 CostTracker
            与会话——不跨层汇总——审计清晰）
    """

    status: str
    output: str
    subagent_id: str
    depth: int
    usage: Any = None
    # M1.1b：子 scope id + 只读成本投影（父成本派生视图用；不双记）
    child_scope_id: str | None = None
    cost: dict | None = None
    # 持久化消息日志（2026-08-16 有状态子代理：persistent 时落盘用；
    # None = 无状态——不影响既有调用方）
    messages_log: list[dict] | None = None
    # 最终 done 内容（未装饰——落盘 assistant 消息用；result.output 含
    # 工具摘要/拒绝说明等装饰，不可作历史消息）
    final_content: str | None = None
    # 有状态会话 id（2026-08-16 审计修复——session 属性回传信号）：
    # 非 None = 本次运行实际落盘/续接（工具层据此回传 session 属性——
    # 类型声明持久化且参数缺省时同样回传，续接链路不因参数缺失中断）；
    # None = 无状态（与 messages_log/final_content 同模式）
    session_id: str | None = None
    # 人类可读标签（2026-09-10 白名单补齐——label 工具参数；展示用：
    # 结果信封 label 属性 + 后台状态展示 + 持久会话名）
    label: str | None = None
    # T1 结构化结果协议（2026-10-04）——信封可选块的数据源。
    # None = 不注入对应块（兼容性铁律：三字段全缺省 ⇒ 信封与旧实现逐字节
    # 相同）。summary = 终稿首行（≤120 字）；artifacts = extract_artifacts
    # 机械提取的产出物；next_suggestions 本轮留空（字段预留——模型自报须
    # 改子代理提示词，属 prompt 资产变更，单独立项）。
    summary: str | None = None
    artifacts: list[dict] | None = None
    next_suggestions: list[str] | None = None


# ============================================================
# toml 配置解析（`[subagent]` 全局运行策略）
# ============================================================

def parse_subagent_policy(toml_subagent: dict | None) -> dict:
    """解析 toml [subagent] 节（父代理侧 subagent 调用许可）。

    字段（缺省安全默认——不配置即按此生效）：
        enabled: 父代理是否允许创建子代理（**false 不再移除工具**——工具面
            保持存在；创建调用返回 denied，既有 child 的管理仍可用）
        max_depth: 子代理树最大深度（**默认 3**；0 = 不限；负数/非法值在
            装配期 fail-visible——创建调用在 depth >= max_depth 时 denied；
            工具 schema/描述不随 depth 变化）
        allow_model_change: 模型选择全局开关（**默认 True**——2026-10-19 用户
            裁定：默认允许申请换模型/调档（供应商/模型/思考强度一体）；
            候选模型可用 model_allowlist / model_denylist 收窄。设 False 则
            model/thinking_effort 参数与 model_info 查询被拒）
        max_concurrent: 并发上限（**0 = 不限制（默认）**——2026-10-19 用户
            裁定：与 2026-09-13「默认开放」原则一致，保守小配额会让使用者
            中途受挫；想设上限者显式配 >0，超额软拒绝可恢复）
        max_total: 会话内总调用上限（0 = 不限制——默认 0；2026-09-13 默认
            开放决策：计数不回收（完成/失败/取消均不退还），硬上限会在
            会话中途阻断工作流；>0 时作为成本兜底仍可用）
        wait_timeout: 后台任务等待超时秒（2026-08-05 配置化——wait_all
            收口停滞检测；**默认 0 = 无限**——2026-10-19 用户裁定：此前
            3600=1 小时会误杀合法长任务；逃生手段 = 用户取消）
        wait_timeout_ms: subagent_wait 工具缺省等待超时毫秒（2026-08-18
            定稿——**默认 0 = 无限等待**——2026-10-19 用户裁定；与 wait_timeout
            （停滞检测）语义区分：本键是显式等待的缺省值）
        max_turns_max: 子代理工具参数 max_turns 的上限（0 = 不限制——默认；
            >0 时超限拒绝并提示；不约束类型配置/全局 [agent] max_turns——
            那是用户手写配置，属信任面）

    示例 toml：
        [subagent]
        enabled = true
        max_depth = 3
        allow_model_change = true
        max_concurrent = 0
        max_total = 0
        wait_timeout = 0
        wait_timeout_ms = 0
        max_turns_max = 0

    Args:
        toml_subagent: toml 的 subagent 节字典（None/空 = 全默认）

    Returns:
        {"enabled": bool, "max_depth": int, "allow_model_change": bool,
         "max_concurrent": int, "max_total": int, "wait_timeout": float,
         "wait_timeout_ms": int, "max_turns_max": int}
    """
    raw = toml_subagent or {}
    # T3（2026-10-05）：白/黑名单**二选一**——同时给 ⇒ 装配期 fail-visible
    # （范围语义歧义；ValueError 与 [providers.*] 非法值同纪律）
    _model_list = _parse_model_list(raw, "model_allowlist")
    _deny_list = _parse_model_list(raw, "model_denylist")
    if _model_list and _deny_list:
        raise ValueError(
            "[subagent] model_allowlist 与 model_denylist 只能二选一"
            "（同时配置会让范围语义歧义）——请移除其一")
    return {
        "enabled": bool(raw.get("enabled", True)),
        # 子代理树最大深度（默认 3；0 = 不限；负数/非法 fail-visible）
        "max_depth": _parse_max_depth(raw.get("max_depth", 3)),
        # 模型选择全局开关（2026-10-19 用户裁定默认 True=允许申请换模型/调档；
        # 候选模型可用 model_allowlist / model_denylist 收窄——供应商/模型/
        # 思考强度一体）
        "allow_model_change": bool(raw.get("allow_model_change", True)),
        # 0 = 不限制；负数防御性归零（2026-10-19 用户裁定默认 0=不限）
        "max_concurrent": max(0, int(raw.get("max_concurrent", 0) or 0)),
        # 0 = 不限制（默认 0——2026-09-13 默认开放决策：计数不回收，
        # 硬上限中途阻断；>0 时同值即成本兜底）
        "max_total": max(0, int(raw.get("max_total", 0) or 0)),
        # 等待超时（秒；**0 = 无限（默认）**——2026-10-19 用户裁定）
        "wait_timeout": max(0.0, float(raw.get("wait_timeout", 0) or 0)),
        # subagent_wait 缺省超时（毫秒；0 = 无限等待——0ms 无业务意义）
        "wait_timeout_ms": max(0, int(raw.get("wait_timeout_ms", 0) or 0)),
        # 工具参数 max_turns 上限（路线 A——0 = 不限制；>0 才判定）
        "max_turns_max": max(0, int(raw.get("max_turns_max", 0) or 0)),
    }
    # T3 说明（2026-10-05）：白/黑名单**不加入返回 dict**——`parse_subagent_policy`
    # 的返回键集是既有契约（`test_subagent.py::test_parse_subagent_policy`
    # 逐键断言）；名单消费侧在 `orch/subagent_models::_model_lists` **直接读
    # `[subagent]` 配置**。本函数只负责**二选一校验**（上方——装配期 fail-visible）。


def _parse_max_depth(value: Any) -> int:
    """`[subagent] max_depth` 解析（默认 3；0 = 不限；负数/非法 fail-visible）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"[subagent] max_depth 必须是 >=0 的整数（0 = 不限），"
            f"实际 {value!r}")
    if value < 0:
        raise ValueError(
            f"[subagent] max_depth 不能为负数（0 = 不限），实际 {value!r}")
    return value


def _parse_model_list(raw: dict, key: str) -> list[str]:
    """T3：名单键解析（缺省 []；非字符串列表 ⇒ fail-visible）。

    通配符语义（消费侧）：`provider/*`（该供应商全部）、`*/model`（任意
    供应商该模型）、精确 `provider/model`。
    """
    val = raw.get(key)
    if val is None:
        return []
    if not isinstance(val, list) or not all(
            isinstance(x, str) and x.strip() for x in val):
        raise ValueError(
            f"[subagent] {key} 必须是字符串列表"
            f"（如 [\"mimo/*\"]）——实际: {val!r}")
    return [x.strip() for x in val]


def _session_name(loop: Any, messages: list[dict],
                  title_prompt: str | None = None) -> str:
    """会话标题生成（2026-08-19 阶段1 合并——主/子代理单源 orch/title）：
    新会话 LLM 生成 ≤20 字标题（硬上限 40 截断——与 orch/title 一致口径）
    ——失败静默（命名是锦上添花——不中断会话）；
    返回空串 = 调用方保持既有名（save 层语义）。子代理用**自己的 LLM**
    （它是"作为主代理"——主代理用自己 LLM 生成标题——机制一致）；
    title_prompt（[prompts] 配置）由 SubAgentManager 装配传入——与主代理
    一致（实例配置链——子代理获得完整标题配置通道）。
    """
    from deeparche.orch.title import generate_session_title
    return generate_session_title(loop, messages, title_prompt)


# ============================================================
# SubAgentManager（编排——父代理侧子代理生命周期管理）
# ============================================================

class _SubagentDeny(Exception):
    """run_subagent 阶段拒绝对哨兵（2026-08-26 任务F——保持原 return 形态）。

    阶段方法内部仍写 `return SubAgentResult(...)` 无法短路调用方——
    统一封装：阶段内以 `raise _SubagentDeny(SubAgentResult(...))` 短路，
    run_subagent 捕获后返回 e.result。携带 result 不参与堆栈格式化。
    """

    def __init__(self, result):
        super().__init__(result.get("status") if isinstance(result, dict) else result.status)
        self.result = result
