"""
DeepArche 框架核心数据类型定义

本模块定义了跨所有层使用的基础数据结构，是整个框架的数据基础。

设计原理：
- 统一格式：使用统一的数据结构表示不同协议的消息内容
- 可序列化：所有数据类型都支持序列化和反序列化，便于持久化
- 类型安全：使用 dataclass 提供类型检查和默认值

核心数据类型：
- Part：消息内容片段（文本、推理、工具调用、工具结果等）
- Turn：单轮对话（角色 + 内容片段列表）
- Usage：Token 使用统计（支持缓存追踪）
- StreamEvent：统一流式事件（用于实时显示更新）

使用场景：
- Part：用于表示消息中的不同类型内容，支持多模态（文本、图像、音频、视频）
- Turn：用于表示完整的对话轮次，包含角色和多个内容片段
- Usage：用于追踪和统计 Token 使用情况，支持缓存命中率计算
- StreamEvent：用于流式输出，统一不同协议的流式事件格式

注意事项：
- tool_call_id 的生成使用 MD5 哈希，确保唯一性
- 序列化时只保存非 None 字段，减少存储空间
- Usage 的缓存统计用于成本计算和性能优化
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


# ============================================================
# 辅助函数
# ============================================================

def ensure_tool_call_id(tc: dict) -> str:
    """确保工具调用有唯一 ID，如果为空则自动生成。

    设计原理：
    - 使用 MD5 哈希确保 ID 的唯一性和确定性
    - 对工具调用参数进行 JSON 序列化并排序，确保相同参数生成相同 ID
    - 取哈希值前 8 位作为 ID，既保证唯一性又保持简洁

    Args:
        tc: 工具调用字典，包含 name、arguments 等字段

    Returns:
        工具调用 ID，格式为 "call_{8位哈希}"

    示例：
        >>> tc = {"name": "file_read", "arguments": {"path": "test.txt"}}
        >>> tool_id = ensure_tool_call_id(tc)
        >>> print(tool_id)
        call_a1b2c3d4
    """
    tc_id = tc.get("id", "")
    if not tc_id:
        tc_id = f"call_{hashlib.md5(json.dumps(tc, sort_keys=True).encode()).hexdigest()[:8]}"
    return tc_id



# ============================================================
# 取消标记（2026-08-05 单源——P0-1 审计修复）
# ============================================================

# 回合取消的最终内容标记（**内核取消协议单源**：loop 产出 done 事件 /
# orch 消费侧判定取消入库——跨层统一使用本常量；不绑定任何展示层语义）。
# 历史事故：loop 曾产英文 "[Cancelled]"、消费侧只判中文 "[已取消]"——
# 取消轮被当正常回复入库+触发快照保存）
CANCELLED_MARKER = "[已取消]"


# ============================================================
# StreamEvent — 统一流式事件
# ============================================================

@dataclass
class StreamEvent:
    """核心流式事件，用于实时显示更新。

    设计原理：
    - 统一不同 LLM 协议的流式输出格式
    - 支持增量更新（delta）和完整内容（content）
    - 工具事件设计（参考 Kilo），提供细粒度的工具执行状态

    事件类型：
    - reasoning: 推理内容（增量）——统一事件类型，见 ARCHITECTURE.md 术语约束
    - text: 文本内容（增量）
    - tool_call: 工具调用（完整）
    - tool_result: 工具结果（完整）
    - compaction: 压缩事件
    - confirm_request: 审批请求
    - done: 完成事件
    - error: 错误事件

    工具事件（参考 Kilo 设计——五阶段设计未落地，实际为以下完整事件）：
    - tool_call_start: 工具调用开始（名称 + 参数）
    - tool_call_delta: 工具调用增量（流式参数）
    - tool_call_end: 工具调用结束
    - tool_result_start: 工具结果开始
    - tool_result_end: 工具结果结束

    使用场景：
    - 实时显示 LLM 的推理过程
    - 实时显示工具调用和执行结果
    - 统一不同协议的流式输出处理

    注意事项：
    - delta 字段用于增量更新，text 和 tool_call 等字段用于完整内容
    - tool_call 字段用于 LLM 层内部事件（携带完整 tool_call dict），
      内核/展示层使用 tool_name、tool_arguments、tool_call_id 字段
    - tool_call_id 用于关联工具调用和工具结果
    - usage 字段在 done 事件中提供 Token 使用统计
    """
    type: str
    delta: str | None = None
    tool_call: dict | None = None  # 内部工具调用事件（LLM 层产出，完整 tool_call dict）
    tool_name: str | None = None
    tool_arguments: dict | None = None
    tool_result: str | None = None
    tool_status: str | None = None  # "ok" | "error"
    # 统一工具执行耗时（执行边界唯一测量——毫秒；未实际执行 = None）。
    # 展示/审计旁路：不进入模型消息字节。
    duration_ms: int | None = None
    # 结构化工具错误码（2026-08-14 dsh 借鉴 ①——core/errors.py 单源四码）：
    # 机器路由旁路——不进模型消息字节（缓存红线）；消费方 = 展示层标签 /
    # 落库审计。tool_result 事件专用。
    error_code: str | None = None
    content: str | None = None
    usage: Any = None
    tool_call_id: str | None = None
    # done 事件的结束原因（P4 截断感知）：stop | length | content_filter | max_tokens | tool_calls 等
    finish_reason: str | None = None
    # confirm_request 事件的审批原因（2026-08-03——安全策略判定的系统侧
    # 原因，如“命令访问工作区外（..），需审批”；展示层可选显示——非缓存字节）
    reason: str | None = None
    # confirm_request 的审批身份（M1.2c：loop/CLI/bus 共用同一 ticket；
    # 非缓存字节，不进入 build_messages）
    request_id: str | None = None
    args_hash: str | None = None
    # 附加元数据（2026-08-17 ctx 口径修复——loop 的 done 透传"最后一次调用
    # 的单次 usage"（last_call_usage）：展示层"本轮/ctx"显示用单次而非
    # total_usage 累计（工具循环 12 次调用累加 12 倍——ctx 假象）。通用
    # 附加字段——不进模型消息字节（缓存安全）
    extra: dict | None = None
    # Claude thinking block 的签名（瞬态；仅 reasoning_signature 事件携带）。
    # 不写 EventLog；最终进入 Part.thinking_signature（见 core/types.py Part）。
    thinking_signature: str | None = None


# ============================================================
# Part — 消息内容片段
# ============================================================

@dataclass
class Part:
    """消息内容片段——跨协议的统一格式。

    设计原理：
    - 统一不同 LLM 协议的消息内容表示
    - 支持多模态内容（文本、图像、音频、视频）
    - 使用 dataclass 提供类型安全和序列化支持

    支持的内容类型：
    - text: 纯文本内容
    - reasoning: 推理/思考内容（如 Claude 的 thinking）
    - tool_call: 工具调用
    - tool_result: 工具执行结果
    - media: 媒体内容（mime 区分图像/音频/视频——2026-08-19 注释修正）

    使用场景：
    - 表示用户输入的文本内容
    - 表示 Agent 的推理过程
    - 表示工具调用和结果
    - 支持多模态对话（如图像输入）

    序列化说明：
    - to_dict() 方法将 Part 序列化为字典，用于持久化
    - from_dict() 类方法从字典反序列化为 Part
    - 只序列化非 None 字段，减少存储空间

    注意事项：
    - tool_call_id 必须唯一，用于关联工具调用和结果
    - 媒体统一使用 media_url/media_base64 字段，mime_type 指定具体格式（image/audio/video）
    - media_url 支持公网 URL 与 data URL（data:{mime};base64,...）两种形式
    """
    type: str
    text: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_arguments: dict | None = None
    tool_result: str | None = None
    #: 结构化工具错误码（core/errors.py 五码）——**旁路字段**：不进
    #: build_messages 的模型字节；随事件持久化，UI/审计投影回填。
    error_code: str | None = None
    # 媒体内容（多模态：图片/音频/视频，统一字段；mime_type 区分具体类型）
    # 优先级：media_url（公网 URL 或 data URL）> media_base64（本地编码，序列化时拼 data URL）
    media_url: str | None = None
    media_base64: str | None = None
    media_path: str | None = None  # 原始本地路径（占位提示/压缩剥离/快照定位）
    mime_type: str | None = None
    #: Claude thinking block 的签名（仅 type=="reasoning" 有意义）。
    #: None/"" = 未获得；回退策略：该 thinking 块不发送给 Claude
    #: （官方实测：无 signature 的 thinking 块 ⇒ 400；整块省略 ⇒ 200）。
    #: 不进 build_messages；只随事件持久化，由 Claude Adapter 旁路消费。
    thinking_signature: str | None = None

    def to_dict(self) -> dict:
        """将 Part 序列化为字典，用于持久化存储。

        设计原理：
        - 只序列化非 None 字段，减少存储空间
        - 使用字典格式便于 JSON 序列化
        - 保持字段名称与 dataclass 一致

        Returns:
            包含 Part 所有非 None 字段的字典

        示例：
            >>> part = Part(type="text", text="Hello")
            >>> part.to_dict()
            {'type': 'text', 'text': 'Hello'}
        """
        d = {"type": self.type}
        if self.text is not None:
            d["text"] = self.text
        if self.tool_call_id is not None:
            d["tool_call_id"] = self.tool_call_id
        if self.tool_name is not None:
            d["tool_name"] = self.tool_name
        if self.tool_arguments is not None:
            d["tool_arguments"] = self.tool_arguments
        if self.tool_result is not None:
            d["tool_result"] = self.tool_result
        if self.error_code:
            d["error_code"] = self.error_code
        if self.media_url is not None:
            d["media_url"] = self.media_url
        if self.media_base64 is not None:
            d["media_base64"] = self.media_base64
        if self.media_path is not None:
            d["media_path"] = self.media_path
        if self.mime_type is not None:
            d["mime_type"] = self.mime_type
        if self.thinking_signature:
            d["thinking_signature"] = self.thinking_signature
        return d

    @classmethod
    def from_dict(cls, data: dict) -> Part:
        """从字典反序列化为 Part 对象。

        设计原理：
        - 使用 get() 方法获取字段，兼容缺失字段的情况
        - 必须包含 type 字段，其他字段可选
        - 与 to_dict() 方法对应，实现双向转换

        Args:
            data: 包含 Part 数据的字典，必须包含 type 字段

        Returns:
            Part 对象

        示例：
            >>> data = {'type': 'text', 'text': 'Hello'}
            >>> Part.from_dict(data)
            Part(type='text', text='Hello', ...)
        """
        return cls(
            type=data["type"],
            text=data.get("text"),
            tool_call_id=data.get("tool_call_id"),
            tool_name=data.get("tool_name"),
            tool_arguments=data.get("tool_arguments"),
            tool_result=data.get("tool_result"),
            error_code=(data.get("error_code") or None),
            media_url=data.get("media_url"),
            media_base64=data.get("media_base64"),
            media_path=data.get("media_path"),
            mime_type=data.get("mime_type"),
            thinking_signature=(data.get("thinking_signature") or None),
        )


# ============================================================
# Turn — 单轮对话
# ============================================================

@dataclass
class Turn:
    """单轮对话——包含角色和内容片段列表。

    设计原理：
    - 将一轮对话抽象为角色 + 内容片段的组合
    - 支持一轮对话包含多个不同类型的内容片段
    - 提供便捷的属性方法访问特定类型的内容

    支持的角色：
    - system: 系统消息（如框架提示词）
    - user: 用户输入
    - assistant: Agent 响应
    - tool: 工具结果

    使用场景：
    - 表示完整的对话轮次
    - 支持一轮对话包含文本、推理、工具调用等多种内容
    - 便于上下文管理和序列化

    属性说明：
    - text: 获取所有文本类型内容的拼接
    - tool_calls: 获取所有工具调用列表
    - has_tool_calls: 检查是否包含工具调用
    - has_reasoning: 检查是否包含推理内容
    - reasoning_text: 获取所有推理内容的拼接

    序列化说明：
    - to_dict() 方法将 Turn 序列化为字典
    - from_dict() 类方法从字典反序列化为 Turn
    """
    role: str
    parts: list[Part] = field(default_factory=list)
    # 稳定事件身份（2026-10-21 Event Log）：一条 Turn = 一条 wire message；
    # 不进入模型字节。None = 手工构造/旧路径，由 ContextManager 在 append 时赋值。
    event_id: str | None = None
    # 内部 typed 标记（CMP-2A）：`"compaction"` = 压缩摘要轮。识别/分区只看
    # 该字段，不解析任何文本标签；`build_messages` 不序列化它。
    kind: str | None = None
    # 压缩摘要结构状态（C2）：exact / soft_fallback。只用于压缩摘要轮；
    # UI/审计字段，不进 build_messages（模型字节只有 role/parts）。
    schema_status: str | None = None
    # 实计 usage（2026-08-17 压缩全实计化——kilo 消息模型对齐）：loop 每轮

    @property
    def text(self) -> str:
        """获取所有文本类型内容的拼接。

        Returns:
            拼接后的文本内容，多个文本片段用换行符分隔
        """
        return "\n".join(p.text or "" for p in self.parts if p.type == "text")

    @property
    def tool_calls(self) -> list[dict]:
        """获取所有工具调用列表。

        Returns:
            工具调用列表，每个元素包含 id、name、arguments 字段
        """
        return [
            {"id": p.tool_call_id, "name": p.tool_name, "arguments": p.tool_arguments}
            for p in self.parts if p.type == "tool_call"
        ]

    @property
    def has_tool_calls(self) -> bool:
        """检查本轮对话是否包含工具调用。

        Returns:
            如果包含工具调用返回 True，否则返回 False
        """
        return any(p.type == "tool_call" for p in self.parts)

    @property
    def has_reasoning(self) -> bool:
        """检查本轮对话是否包含推理内容。

        Returns:
            如果包含推理内容返回 True，否则返回 False
        """
        return any(p.type == "reasoning" for p in self.parts)

    @property
    def reasoning_text(self) -> str:
        """获取所有推理内容的拼接。

        Returns:
            拼接后的推理内容，多个推理片段用换行符分隔
        """
        return "\n".join(p.text or "" for p in self.parts if p.type == "reasoning")

    def to_dict(self) -> dict:
        """将 Turn 序列化为字典，用于持久化存储。

        Returns:
            包含 role 和 parts 的字典
        """
        d = {
            "role": self.role,
            "parts": [p.to_dict() for p in self.parts],
        }
        if self.event_id is not None:
            d["event_id"] = self.event_id
        if self.kind is not None:
            d["kind"] = self.kind
        if self.schema_status is not None:
            d["schema_status"] = self.schema_status
        return d

    @classmethod
    def from_dict(cls, data: dict, *, event_id: str | None = None) -> Turn:
        """从字典反序列化为 Turn 对象。

        Args:
            data: 包含 Turn 数据的字典，必须包含 role 字段

        Returns:
            Turn 对象
        """
        return cls(
            role=data["role"],
            parts=[Part.from_dict(p) for p in data.get("parts", [])],
            event_id=event_id if event_id is not None else data.get("event_id"),
            kind=(data.get("kind") or None),
            schema_status=(data.get("schema_status") or None),
        )


# ============================================================
# Usage — Token 使用统计
# ============================================================

@dataclass(frozen=True)
class CacheStats:
    """缓存统计唯一计算源（2026-10-21——Cost 口径单源）。

    两个分母按任务定义分开，不得在渲染层各写一遍：

    - 本轮：`read / (miss + read)`（总输入 = 未缓存 + 缓存重读）
    - 全局：`read / input_tokens`（累计 API 总输入）
    """

    read_tokens: int
    miss_tokens: int
    api_input_tokens: int
    component_input_tokens: int
    has_cache: bool
    consistent: bool

    @property
    def turn_total_input(self) -> int:
        """本轮总输入：有缓存字段时 = read + miss；否则 input_tokens。"""
        if self.has_cache:
            return self.component_input_tokens
        return self.api_input_tokens

    @property
    def turn_miss_tokens(self) -> int:
        """本轮未缓存：无缓存字段时 input_tokens 全部视为未缓存。"""
        if self.has_cache:
            return self.miss_tokens
        return self.api_input_tokens

    @property
    def turn_hit_rate(self) -> float | None:
        total = self.turn_total_input
        if not self.has_cache or total <= 0:
            return None
        return self.read_tokens / total

    @property
    def global_hit_rate(self) -> float | None:
        total = self.api_input_tokens or self.component_input_tokens
        if not self.has_cache or total <= 0:
            return None
        return self.read_tokens / total


@dataclass
class Usage:
    """Token 使用统计，支持缓存追踪。

    设计原理：
    - 统计不同类型的 Token 使用情况
    - 支持缓存命中/未命中的追踪，用于成本计算和性能优化
    - 提供便捷的属性方法计算总量和命中率

    属性说明：
        input_tokens: 输入 Token 数（**含缓存**——API prompt_tokens 原值；
                     2026-08-17 注释修正——此前误写"不包括缓存"——
                     parse 直接填 prompt_tokens，缓存命中包含在内）
        output_tokens: 输出 Token 数（**含 reasoning**——适配器归一化后的
                      总输出；2026-10-21 REAL-02 口径统一）
        reasoning_tokens: 推理/思考 Token 数（**output_tokens 的子集**；
                          不是额外输出）
        cache_read_tokens: 缓存命中 Token 数
        cache_miss_tokens: 缓存未命中 Token 数

    使用场景：
    - 追踪单次 LLM 调用的 Token 使用
    - 累计多轮对话的 Token 使用
    - 计算缓存命中率，评估缓存效果
    - 成本计算和预算控制

    属性方法：
    - total_tokens: 总 Token 数（输入 + 输出；reasoning 已包含在输出中）
    - prompt_tokens: 提示 Token 数（输入 + 缓存读取）
    - cache_hit_rate: 缓存命中率（0.0 ~ 1.0）

    注意事项：
    - 缓存命中可以显著降低成本，提高响应速度
    - reasoning_tokens 是某些模型（如 Claude）特有的推理 Token
    """
    input_tokens: int = 0
    # 总输出（含 reasoning）。适配器必须把协议字段归一化到此语义；
    # 计价按“非 reasoning + reasoning 替代价”拆分，不能再次相加。
    output_tokens: int = 0
    # reasoning 是 output_tokens 的子集（0 = 未提供/非思考模型）。
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_miss_tokens: int = 0
    # 写缓存档（2026-10-02 预留——cache_creation 分列计价）：
    # **cache_miss_tokens 的子集**（creation 归入 miss 的那一部分——不变量
    # input == read + miss 不变）。多数厂商写缓存无溢价 ⇒ 计价回退 input_price
    # （行为与合并时代逐字节一致）；写计费厂商（如 Claude 写入 1.25×）配
    # `cache_write_price` 后按该价**替代**计费。
    cache_write_tokens: int = 0
    # 多模态 Token 明细（MiMo 官方：prompt_tokens_details 下同名字段；0 = 未提供/非多模态）
    image_tokens: int = 0
    audio_tokens: int = 0
    video_tokens: int = 0
    # 估算标记：服务端未返回 usage（如 deepseek compatible 流式）时客户端估算——
    # 显示层据此标注（~ 前缀 + cache ?），避免"估算值"被当作精确计费/缓存数据
    estimated: bool = False
    # 调用耗时（秒——2026-08-17：展示层输出速度 tok/s 用；0 = 未记录）
    elapsed: float = 0.0
    # API 请求次数（2026-10-20 cost 展示 v2）：单次解析 = 1；聚合（本轮/累计）
    # 由 `add` 求和。用途：把「累计 API 输入」的跳变归因为「请求 N 次」
    # （工具轮一次用户轮会发多次请求——此前展示无此计数，用户误以为算错）。
    calls: int = 0

    def is_consistent(self) -> bool:
        """usage 恒等校验（2026-08-17——cost 诊断）：

        input_tokens == cache_read + cache_miss（API prompt_tokens 应等于
        缓存命中与未命中之和）。估算轮与无缓存数据轮跳过（返回 True——
        无缓存是回退语义，不判异常）。

        Returns:
            True = 恒等或无需校验；False = 字段不一致（API 变化/解析错误）
        """
        if self.estimated:
            return True
        if self.cache_read_tokens + self.cache_miss_tokens == 0:
            return True  # 无缓存数据（回退语义）
        return self.input_tokens == self.cache_read_tokens + self.cache_miss_tokens

    def is_real(self) -> bool:
        """真实实计（0.8.0——**行为决策链唯一可用口径**）。

        服务端返回且非估算、总量 > 0 → True。估算值（estimated=True——如
        端点不返回流式 usage 时的客户端兜底）仅用于展示（~ 标注），
        不得进入压缩触发/tail 权重/种子回填等决策（单轨语义：不猜测）。
        """
        return (not self.estimated) and self.total_tokens > 0

    def cache_stats(self) -> CacheStats:
        """缓存统计唯一计算源（本轮/全局分母见 CacheStats）。"""
        read = max(0, int(self.cache_read_tokens or 0))
        miss = max(0, int(self.cache_miss_tokens or 0))
        api_input = max(0, int(self.input_tokens or 0))
        return CacheStats(
            read_tokens=read,
            miss_tokens=miss,
            api_input_tokens=api_input,
            component_input_tokens=read + miss,
            has_cache=(read + miss) > 0,
            consistent=self.is_consistent(),
        )

    def add(self, other: Usage) -> None:
        """累加另一个 Usage 实例的统计数据。

        Args:
            other: 另一个 Usage 实例

        示例：
            >>> usage1 = Usage(input_tokens=100, output_tokens=50)
            >>> usage2 = Usage(input_tokens=200, output_tokens=100)
            >>> usage1.add(usage2)
            >>> print(usage1.input_tokens)
            300
        """
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_miss_tokens += other.cache_miss_tokens
        self.cache_write_tokens += other.cache_write_tokens
        # M3：多模态 Token 明细累加（此前遗漏——多轮成本汇总丢失）
        self.image_tokens += other.image_tokens
        self.audio_tokens += other.audio_tokens
        self.video_tokens += other.video_tokens
        self.calls += other.calls
        self.estimated = self.estimated or other.estimated  # 任一估算 → 汇总标注估算

    @property
    def total_tokens(self) -> int:
        """总 Token 数（输入 + 输出）。

        `output_tokens` 已含 reasoning（REAL-02 2026-10-21 口径统一），
        因此这里**不再加** `reasoning_tokens`；`max` 仅防御异常端点返回
        reasoning > output 的不一致数据，避免总量被低估。

        Returns:
            总 Token 数
        """
        return self.input_tokens + max(self.output_tokens, self.reasoning_tokens)

    @property
    def prompt_tokens(self) -> int:
        """提示 Token 数（输入 + 缓存读取）。

        ⚠️ 2026-08-17：**不要用于"总输入"显示**——input_tokens 已含
        缓存命中（API prompt_tokens 原值），本属性会重复计算 cached
        （显示虚高约 2 倍）。保留仅因历史兼容；新代码用 input_tokens。

        Returns:
            提示 Token 数
        """
        return self.input_tokens + self.cache_read_tokens

    @property
    def cache_hit_rate(self) -> float:
        """缓存命中率（0.0 ~ 1.0）。

        Returns:
            缓存命中率，如果没有缓存数据则返回 0.0

        示例：
            >>> usage = Usage(cache_read_tokens=80, cache_miss_tokens=20)
            >>> print(usage.cache_hit_rate)
            0.8
        """
        # 统一走 CacheStats（本轮口径）；全局率由 CacheStats.global_hit_rate
        # 单独计算（分母 = API input_tokens）。开发期不做兼容：渲染层不再
        # 直接使用本属性做全局率。
        rate = self.cache_stats().turn_hit_rate
        return rate if rate is not None else 0.0

    def to_dict(self) -> dict:
        """序列化为字典（用于成本数据持久化）。

        Returns:
            包含所有统计字段的字典
        """
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            # 写缓存档（旧数据无此键 → 默认 0 → 计价回退 input_price）
            "cache_write_tokens": self.cache_write_tokens,
            # M3：多模态明细持久化（此前 to_dict 不序列化——会话保存后丢失）
            "image_tokens": self.image_tokens,
            "audio_tokens": self.audio_tokens,
            "video_tokens": self.video_tokens,
            "estimated": self.estimated,
            "elapsed": self.elapsed,
            # API 请求次数（2026-10-20）：历史落盘无此键 → 默认 0
            "calls": self.calls,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> Usage:
        """从字典反序列化（容错：缺失字段默认 0）。

        Args:
            data: 包含 Usage 数据的字典，可以为 None 或不完整

        Returns:
            Usage 实例
        """
        data = data or {}
        return cls(
            input_tokens=data.get("input_tokens", 0),
            output_tokens=data.get("output_tokens", 0),
            reasoning_tokens=data.get("reasoning_tokens", 0),
            cache_read_tokens=data.get("cache_read_tokens", 0),
            cache_miss_tokens=data.get("cache_miss_tokens", 0),
            cache_write_tokens=data.get("cache_write_tokens", 0),
            # M3：多模态明细反序列化
            image_tokens=data.get("image_tokens", 0),
            audio_tokens=data.get("audio_tokens", 0),
            video_tokens=data.get("video_tokens", 0),
            estimated=bool(data.get("estimated", False)),
            elapsed=float(data.get("elapsed", 0.0) or 0.0),
            calls=int(data.get("calls", 0) or 0),
        )


# ============================================================
# MCP 服务器配置（2026-08-24 从 orch/mcp 移入——纯数据类——core 层：
# bootstrap(orch) 构造配置经 core import——orch→core 正向合法——
# builtin/mcp 使用——避免 orch 依赖 builtin 的类定义）
# ============================================================

@dataclass
class MCPServerConfig:
    """MCP 服务器配置（纯数据——跨层共享）。

    传输（2026-09-15——远程支持）：`command`（stdio 子进程）与 `url`
    （Streamable HTTP 远程端点）**互斥且必居其一**（装配侧单源校验——
    orch bootstrap 的 build_mcp_server_config）；`headers` 仅 http 传输
    使用（${ENV} 在启动点插值——装配侧完成）。
    """
    name: str
    command: list[str]
    cwd: str | None = None
    env: dict[str, str] | None = None
    # 握手/初始化/关闭超时（2026-10-19 用户裁定：30 → 60——npx 冷启动常见
    # >30s，慢服务器握手被误判失败。⚠ 本键 **0 = 立即超时**（不是"不限"））
    timeout: int = 60
    # 工具调用超时（2026-09-13 拆分——此前与握手共用 timeout：长 MCP 工具
    # （浏览器/构建类）30s 被误杀。握手/初始化/关闭仍用 timeout）
    # 2026-10-19（用户裁定）：300 → 1800——长 MCP 工具（构建/部署类）被截。
    # ⚠ 本键同样 **0 = 立即超时**
    tool_timeout: int = 1800
    # 远程传输（2026-09-15）：url=http(s) 端点（与 command 互斥）；
    # headers=请求头（已插值——token 经 ${ENV}；错误信息不回显值）
    url: str | None = None
    headers: dict[str, str] | None = None


def parse_tool_arguments(raw: Any) -> dict:
    """工具调用参数解析（**单源**——B1 2026-10-16 自 `orch/messages.py` 下移）。

    背景：本函数原在 `orch/messages.py`，而 `core/` 在 `orch/` **之下** ⇒
    `core/loop.py` / `core/subagent_result.py` **无法 import 它**，只好各写一份
    "`isinstance(str)` + try/except ⇒ `{}`"（**分层强制的多路实现**——6 处副本）。
    下移 `core` 后，全链（core / orch / product）共用同一实现；`orch.messages`
    改 re-export（既有导入路径不变）。

    与 `Part.tool_arguments` 的契约同族（都属"消息结构"知识）。

    Args:
        raw: 参数（JSON 字符串 / dict / 其他）

    Returns:
        dict（非法 JSON 回退空 dict——**容错不抛**）
    """
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    if isinstance(raw, dict):
        return raw
    return {}
