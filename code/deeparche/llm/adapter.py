"""
协议适配器——三协议翻译 + 官方 SDK 委托（非必要不自己做轮子）。

设计变更（2026-08）：请求/流式/usage/错误/重试全部委托官方 SDK
（openai SDK 覆盖 compatible + responses；anthropic SDK 覆盖 claude），
本层只保留四件事：
1. 协议选择与参数翻译（thinking/effort/max_tokens → SDK 参数）
2. base_url 自动补全（/v1、/anthropic；append_suffix=False 可禁用——兼容特殊 API）
3. 消息/工具格式转换（responses input、claude format）
4. 响应归一化：SDK 流式 chunk → 统一事件 dict；SDK 响应 → (content, tool_calls, usage, reasoning)

理论依据：
- DeepSeek/MiMo 官方文档 Python 示例 = openai SDK（thinking 用 extra_body）
- Codex 官方配置 wire_api="responses" = openai SDK responses 客户端
- Anthropic 官方 SDK 原生支持 extended thinking（thinking block）

归一化流式事件（chat_stream 输出，协议无关）：
    {"type": "text", "delta": str}
    {"type": "reasoning", "delta": str}
    {"type": "tool_call_delta", "index": int, "id"|"name"|"arguments": str|None}   # 增量
    {"type": "tool_call_done", "tool_call": {"id", "name", "arguments": dict}}     # 完整
    {"type": "done", "usage": Usage|None}  # usage 只随 done 携带——无独立
    # usage 事件；error 事件用于断流检测（2026-08-19 注释修正）
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping

from deeparche.core.types import Usage
from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S
from deeparche.llm.media import media_block, placeholder
from deeparche.llm.stream_parser import parse_compatible_usage, parse_responses_usage


#: claude 协议 `max_tokens` 的**兜底**（Anthropic 必填字段）。
#: E5（2026-10-16）：值取 **128K**——Anthropic 官方模型输出上限量级（Sonnet/Opus
#: 系列 64K、部分 128K），且本值只作"用户既没配 `max_output_tokens`、模型表
#: 也没收录"时的**最后兜底**（正常路径走 `[models.<名>].max_output_tokens`）。
#: 说明：它**不是**任何单一模型的官方精确值——按"宁可给大"处理（给大只会多花钱，
#: 给小会截断深度思考）。**新模型应加进能力表**，而不是依赖本兜底。
#: 2026-10-16 审计 B：本兜底**不再静默**——`ProtocolAdapter.__init__` 命中它
#: （claude 协议 + 未收到 max_output_tokens）时发 RuntimeWarning（值不变；
#: 能力表取值由装配侧解析后经 max_output_tokens 传入——llm 不 import orch）。
_CLAUDE_FALLBACK_MAX_TOKENS = 128000


def _normalize_anthropic_usage(src) -> tuple[int, int, int, int]:
    """Anthropic usage → `(总输入, 读缓存, 非缓存读取, 写缓存)`。

    **单源**（B3 2026-10-16）：Anthropic 的 `input_tokens` **不含缓存**
    （缓存是单独计费字段——依据 `docs/协议规范/11_prompt_caching.md` L30 /
    SDK 字段注释 / `.tasks/EXPERIENCE` 20260802 第 5 条）。统一"总输入"口径：

    - `input = API.input + read + creation`（与 compatible 协议一致）
    - `miss  = API.input + creation`（creation 与 miss 同价——归入非缓存读取组）
    ⇒ 恒等校验 `input == read + miss` 成立（否则误报 `⚠ usage-异常`，且
    cache_miss 恒 0 会让缓存命中轮**输入价格低估**）。
    `or 0`：端点可能返回 null（如 mimo 的 claude 端点）。

    此前该公式在**非流式 / 流式 message_start / 流式 message_delta 三处
    各写一遍** ⇒ 改动易漏；现三处共用本函数。
    """
    read = getattr(src, "cache_read_input_tokens", 0) or 0
    creation = getattr(src, "cache_creation_input_tokens", 0) or 0
    api_in = getattr(src, "input_tokens", None) or 0
    return api_in + read + creation, read, api_in + creation, creation


def _claude_thinking_tokens(usage_obj) -> int:
    """从 Anthropic usage 对象提取推理 token（output_tokens_details.thinking_tokens）。

    官方字段命名（anthropic SDK 0.120.2 usage.py）：
    - output_tokens_details.thinking_tokens（非 OpenAI 的 reasoning_tokens 命名）
    - "output_tokens remains the inclusive, authoritative total used for billing；
      output_tokens - thinking_tokens approximates the non-reasoning output"
    流式 MessageDeltaUsage 与完整 Usage 均带此结构；缺失返回 0。
    """
    try:
        details = getattr(usage_obj, "output_tokens_details", None)
        if details is None:
            return 0
        return int(getattr(details, "thinking_tokens", 0) or 0)
    except Exception:
        return 0

# 思考深度档位（单源定义；对齐 Codex ReasoningEffort 透传语义）
# - 默认五档，toml [agent] thinking_efforts 可覆盖（用于 /thinking 循环切换）
# - 档位是"用户意图"字符串，直传各家 API（零映射零转换，Codex as_str() 同款）：
#   官方档位差异（DeepSeek: low/high/max；OpenAI: low/medium/high/xhigh...）由用户按模型维护
THINKING_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "high"  # 启动默认（MiMo/DeepSeek 官方默认）


def next_effort(current: str | None, efforts: tuple[str, ...]) -> str | None:
    """循环切换到下一档（对齐 Kilo Ctrl+T cycleVariant）。

    当前档在列表中 → 下一档；不在/无档 → 列表第一档；空列表 → None。
    """
    if not efforts:
        return None
    if current in efforts:
        idx = efforts.index(current)
        return efforts[(idx + 1) % len(efforts)]
    return efforts[0]


def extract_json(text: str) -> dict | None:
    """容错提取 JSON 对象（2026-08-03——结构化输出客户端兜底校验）。

    用途：端点不支持 response_format / 仅支持 json_object（无 schema 强制）
    时的客户端校验——从模型输出中定位首个 { ... } 完整对象并解析
    （2026-08-17 实测：claude 兼容端点已支持 response_format 透传——
    但 mimo 返回 code block 包裹 JSON——extract_json 仍是必要双保险）。

    Args:
        text: 模型输出文本（可能含 Markdown 围栏/前后说明文字）

    Returns:
        解析后的 dict；无合法 JSON 返回 None（调用方提示重试）
    """
    if not text:
        return None
    import json as _json

    # 去 Markdown 围栏（```json ... ```）
    stripped = text.strip()
    if "```" in stripped:
        for part in stripped.split("```"):
            candidate = part.strip()
            if candidate.startswith(("json", "{")):
                if candidate.startswith("json"):
                    candidate = candidate[4:].strip()
                stripped = candidate
                break
    # 定位首个 { 与匹配的 }（括号平衡扫描——嵌套安全）
    start = stripped.find("{")
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(stripped)):
        ch = stripped[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = stripped[start:i + 1]
                try:
                    obj = _json.loads(candidate)
                    return obj if isinstance(obj, dict) else None
                except _json.JSONDecodeError:
                    return None
    return None


def normalize_base_url(base_url: str, protocol: str, append_suffix: bool = True) -> str:
    """按协议补全 base_url 路径后缀。

    规则：
    - compatible / responses → 缺 /v1 则补（openai SDK 默认 base_url 即带 /v1）
    - claude → 官方端点（host 含 anthropic.com）不补（SDK 默认）；
      其他（DeepSeek/MiMo 等 Anthropic 兼容端点）缺 /anthropic 则补
    - append_suffix=False → 原样返回（特殊 API 禁用补全）

    Args:
        base_url: 用户配置的端点
        protocol: 协议
        append_suffix: 是否允许自动补全（默认 True）

    Returns:
        补全后的 base_url
    """
    url = base_url.rstrip("/")
    if not append_suffix or not url:
        return url
    if protocol == "claude":
        if "anthropic.com" in url or url.endswith("/anthropic"):
            return url
        return url + "/anthropic"
    if url.endswith("/v1"):
        return url
    return url + "/v1"


def build_adapter(
    *,
    protocol: str = "compatible",
    base_url: str = "https://api.openai.com/v1",
    api_key: str = "",
    model: str = "mimo-v2.5-pro",
    thinking: "ThinkingConfig | None" = None,
    max_output_tokens: int | None = None,
    append_suffix: bool = True,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_retries: int = DEFAULT_MAX_RETRIES,
    sampling: "SamplingConfig | None" = None,
    prompt_cache: dict | None = None,
    headers: dict[str, str] | None = None,
    headers_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    headers_render_child: "Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]] | None" = None,
    request_extensions: dict[str, str] | None = None,
    request_extensions_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
) -> "ProtocolAdapter":
    """Provider 适配器唯一构造入口（2026-09-10 单源收敛）。

    三路共用：主装配（bootstrap）/ 运行时切换（providers.rebuild_llm）/
    子代理模型覆盖（providers.build_llm_client）——新增字段只改本函数与
    调用方传参，杜绝"某一路漏传字段"式漂移（append_suffix 曾仅在切换
    路径生效即为实例）。

    **判别型拒绝**：`systemone` 不是对话协议（TypeSafe Jev / Laya 的
    `/v1/systemone` 契约——单次无状态、无流式、无生成）。判别型经
    `product/orch/model_calls/discriminator.py` 走 TypeSafe 官方 `typesafe-sdk`，
    **不经过本适配器**。在此拦截后，主装配/运行期切换/子代理/通道 C/fallback 链
    **全部自动**拒绝该协议（零遗漏——比逐处检查更符合"路径单一"）。
    """
    if protocol not in DIALOGUE_PROTOCOLS:
        hint = ("判别型协议（systemone）只经 "
                "[model_calls.reviewer].backend=\"discriminator\" 使用；"
                if protocol == "systemone" else "")
        raise ValueError(
            f"协议 {protocol!r} 不是对话协议——不可构建对话适配器"
            f"（本层实现: {'/'.join(DIALOGUE_PROTOCOLS)}）。{hint}"
            f"见 deeparche.example.toml")
    return ProtocolAdapter(
        protocol=protocol,
        base_url=base_url,
        api_key=api_key,
        model=model,
        thinking=thinking,
        max_output_tokens=max_output_tokens,
        append_suffix=append_suffix,
        timeout=timeout,
        max_retries=max_retries,
        sampling=sampling,
        prompt_cache=prompt_cache,
        headers=headers,
        headers_render=headers_render,
        headers_render_child=headers_render_child,
        request_extensions=request_extensions,
        request_extensions_render=request_extensions_render,
    )


@dataclass
class ThinkingConfig:
    """推理配置（深度思考）。

    属性：
        enabled: 是否启用推理
        effort: 思考深度档位（reasoning_effort 直传值；None = 不发送 effort 参数）
        budget_tokens: 推理 Token 预算（仅 Anthropic/claude 协议使用）
        mode: thinking 形态（2026-08-18 P2 预留——协议演进入口）：
            "manual" = {"type":"enabled","budget_tokens":N}（当前——官方 4.5
            及更早/兼容端点）；"adaptive" = {"type":"adaptive","effort":...}
            （官方 4.7+——budget_tokens 400 拒绝——05 文档校监）。预留字段——
            触发场景（切官方 Anthropic 4.7+）时 adapter 构造分支 ~6 行完成
            （协议隔离层已内置——loop/cli 零感知）
    """
    enabled: bool = True
    effort: str | None = DEFAULT_EFFORT
    budget_tokens: int = 10000  # 推理 Token 预算（claude 协议）
    mode: str = "manual"  # "manual"（budget_tokens）| "adaptive"（4.7+ 预留）


# 采样字段键集（W0-2 2026-10-06——采样解析单源：from_mapping 与 any_set 共用）
_SAMPLING_KEYS = ("temperature", "top_p", "stop", "frequency_penalty",
                  "presence_penalty", "extra_body", "extra_kwargs")


@dataclass
class SamplingConfig:
    """采样参数配置（2026-08-16 A3——两层参数面第 1 层：标准化参数）。

    设计（参考 openai-agents ModelSettings + kilo Generation 共识）：
    - 全部字段 None = 不发送 = provider 默认（行业共识；零回归）
    - 配置入口：[models.*] / [models.<模型>] toml 节 + agents/*/agent.toml
      智能体级覆盖（具体 > 一般）
    - 协议矩阵（_SAMPLING_WIRE）：只发送该协议支持的标准参数

    第 2 层透传（extra_body/extra_kwargs）：协议/SDK 演进、新参数、
    多模态残缺能力——用户直接填透传字段，框架零改动（无感更新核心）。
    """

    temperature: float | None = None
    top_p: float | None = None
    stop: list[str] | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    # 透传通道（第 2 层——无感更新）
    extra_body: dict | None = None    # 合并进请求 body（openai extra_body / claude kwargs）
    extra_kwargs: dict | None = None  # 直接合并进 SDK 调用 kwargs

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "SamplingConfig | None":
        """从配置映射构建（W0-2 2026-10-06——采样字段解析**单源**）。

        只读 7 个采样键；任一存在才返回实例（否则 None = 不覆盖）。
        预设目录（agent.toml `[agent]`）与内联 `[agents.<name>]` 两个通道
        共用本入口——此前两处各写一份解析（字段漂移风险；本卡要求三通道
        字段同构，解析必须单源）。

        Args:
            raw: 配置映射（如 agent.toml 的 [agent] 节 / [agents.<name>] 节）

        Returns:
            SamplingConfig；七键全缺返回 None（= 不覆盖）
        """
        data = raw or {}
        if not any(k in data for k in _SAMPLING_KEYS):
            return None
        return cls(
            temperature=data.get("temperature"),
            top_p=data.get("top_p"),
            stop=(list(data["stop"]) if data.get("stop") else None),
            frequency_penalty=data.get("frequency_penalty"),
            presence_penalty=data.get("presence_penalty"),
            extra_body=(dict(data["extra_body"]) if data.get("extra_body") else None),
            extra_kwargs=(dict(data["extra_kwargs"]) if data.get("extra_kwargs") else None),
        )

    def any_set(self) -> bool:
        """是否配置了任何值（智能体级覆盖判定用）。"""
        return any(getattr(self, f) is not None for f in _SAMPLING_KEYS)

    def merge(self, override: "SamplingConfig") -> "SamplingConfig":
        """字段级覆盖合并（override 非 None 值胜——智能体 > 模型级）。"""
        return SamplingConfig(**{
            f: (getattr(override, f) if getattr(override, f) is not None
                else getattr(self, f))
            for f in ("temperature", "top_p", "stop", "frequency_penalty",
                      "presence_penalty", "extra_body", "extra_kwargs")})


# 协议 wire 矩阵（2026-08-16 A3）：协议 → 支持的标准采样参数
# （frequency/presence penalty 仅 OpenAI chat 系；top_k/seed 非一等字段
# ——走 extra 透传）
# 本层**正向**声明的对话协议清单（2026-10-14 用户裁定）。
#
# 与 `orch/providers.py::_PROTOCOLS`（**登记面**：`[providers.<id>].protocol`
# 允许填写的取值——含 `systemone` 等**非对话**协议）**分属两层**：
#
#   · orch 登记面 = 供应商配置的合法取值（配置校验用）
#   · llm 实现面 = **本层真正实现**的协议（只有对话协议）
#
# `build_adapter` 按本清单**正向**校验 ⇒ 非对话协议天然不通过，
# 无需为每个非对话协议加一条 `if` 排除（新增协议零改动）。
DIALOGUE_PROTOCOLS = ("compatible", "responses", "claude")

_SAMPLING_WIRE = {
    "compatible": ("temperature", "top_p", "frequency_penalty",
                   "presence_penalty", "stop"),
    "responses": ("temperature", "top_p", "stop"),
    "claude": ("temperature", "top_p", "stop"),
}


class ProtocolAdapter:
    """协议适配器——SDK 委托 + 参数翻译（见模块 docstring）。"""

    def __init__(
        self,
        *,
        protocol: str = "compatible",
        base_url: str = "https://api.openai.com/v1",
        api_key: str = "",
        model: str = "mimo-v2.5-pro",
        thinking: ThinkingConfig | None = None,
        max_output_tokens: int | None = None,
        append_suffix: bool = True,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        sampling: SamplingConfig | None = None,
        prompt_cache: dict | None = None,
        headers: dict[str, str] | None = None,
        headers_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
        headers_render_child: "Callable[[str, str], Callable[[Mapping[str, str]], dict[str, str]]] | None" = None,
        request_extensions: dict[str, str] | None = None,
        request_extensions_render: "Callable[[Mapping[str, str]], dict[str, str]] | None" = None,
    ) -> None:
        """初始化适配器。

        Args:
            protocol: 协议（compatible | responses | claude）
            base_url: API 端点（自动补全 /v1 或 /anthropic；append_suffix=False 禁用）
            api_key: API 密钥
            model: 模型名
            thinking: 推理配置（None = 默认开启）
            max_output_tokens: 最大输出（None = 不传，服务端默认）
            append_suffix: 是否自动补全路径后缀（特殊 API 可禁用）
            timeout: SDK 请求超时（秒）
            max_retries: SDK 重试次数
            sampling: 采样参数（2026-08-16 A3——None = 全不发送）
            prompt_cache: OpenAI 显式缓存配置（2026-08-18 P3——官方
                prompt_cache_options/breakpoint 透传——11 文档第 6 节校监）：
                {"options": {"mode": "explicit", "ttl": "30m"},
                 "breakpoints": {"system": True}}——SDK 无类型——extra_body
                透传（先例：thinking）；默认 None = 零行为变化。
                **仅 OpenAI 官方端点（GPT-5.6 系）使用——MiMo/DeepSeek
                无此字段（透传未知行为）——配置显式启用**。
                **协议范围（2026-08-18 审查注明）**：options 对 responses/
                compatible 均透传；**breakpoints.system 仅 responses 协议
                生效**（compatible 无块构造——静默不生效——已知限制）
            headers: 供应商级自定义请求头（2026-09-10——如 x-opencode-session）；
                经 SDK default_headers 注入全部请求（三协议 × 流式/非流式 +
                重试）——传输层，不进消息字节（缓存红线安全）
            headers_render: **请求前**整表渲染器（H1 2026-09-25——统一模板
                占位符；产品注入——平台不认识占位符语义）。存在时 headers
                视为**原始模板**：每请求经 `request_headers()` 渲染后走 SDK
                `extra_headers`（per_call 占位符可变）；None = 静态路径
                （headers 已解析——客户端级 default_headers，行为不变）
            headers_render_child: 子代理重绑工厂（H1——签名
                `(child_session_id, parent_session_id) -> headers_render`；
                子代理 adapter 构建点调用——`{session_id}` 解析为自身 id）
        """
        self.protocol = protocol
        self.base_url = normalize_base_url(base_url, protocol, append_suffix)
        self.api_key = api_key
        self.model = model
        self.thinking = thinking or ThinkingConfig()
        self.max_output_tokens = max_output_tokens
        # 2026-10-16 审计 B（claude max_tokens 兜底无出处 + 不可见）：claude
        # 协议 `max_tokens` 是 Anthropic 必填——未收到 max_output_tokens 时按
        # `_CLAUDE_FALLBACK_MAX_TOKENS` 兜底（值不变）。不替用户挑"更好"的
        # 默认值：只把事实说清（回退值 + 它不是该模型官方上限 + 正确做法），
        # 把"静默"改成"可见"。
        # 分层：能力表（MODEL_LIMITS）在 orch——llm 不得 import orch；取值由
        # 装配侧解析（resolve_model_config：cli > [models.<名>] > 能力表）后
        # 经 max_output_tokens 传入（见 orch/bootstrap.BuildConfig）。
        self.timeout = timeout
        self.max_retries = max_retries
        self.sampling = sampling or SamplingConfig()
        # 2026-08-18（P3——OpenAI 显式缓存配置——官方端点场景；None = 零行为变化）
        self.prompt_cache = prompt_cache
        # 2026-09-10（单源收敛）：记录 append_suffix/headers——被子代理覆盖
        # 路径继承（此前子代理构造不传 append_suffix——配置漂移）
        self.append_suffix = append_suffix
        self.headers = dict(headers or {})
        # H1 2026-09-25（统一模板占位符）：请求前渲染器 + 子代理重绑工厂
        # （产品注入；None = 静态路径——行为与旧版逐字节一致）
        self.headers_render = headers_render
        self.headers_render_child = headers_render_child
        # 2026-10-21（affinity）：供应商配置的顶层 body 扩展
        # （如 prompt_cache_key）；None/空 = 请求字节零变化。
        self.request_extensions = dict(request_extensions or {})
        self.request_extensions_render = request_extensions_render
        self._client: Any = None  # SDK 客户端（懒创建）
        # Phase 2 2026-10-21：协议策略注册表（消灭 if/elif 分发）
        from deeparche.llm.protocols import get_strategy
        from deeparche.llm.protocols import common as _common
        self._strategy = get_strategy(protocol)
        self._strategy.on_init(self) if hasattr(self._strategy, "on_init") else None
        for _attr, _fn in self._strategy.bindings().items():
            setattr(self, _attr, (lambda f: (lambda *a, **k: f(self, *a, **k)))(_fn))
        for _attr in ("_merge_prompt_cache", "_merge_request_extensions",
                      "_merge_sampling", "_prepare_content",
                      "_prepare_messages"):
            setattr(self, _attr,
                    (lambda f: (lambda *a, **k: f(self, *a, **k)))(
                        getattr(_common, _attr)))
        setattr(self, "_text_block",
                lambda text: self._strategy.text_block(self, text))

    # ---- 采样参数 wire 映射与透传（2026-08-16 A3）----


    #: 顶层 body 扩展禁止覆盖的框架键（affinity 字段只能是附加信息）
    _REQUEST_EXTENSION_RESERVED = frozenset({
        "model", "messages", "input", "tools", "system", "stream",
        "stream_options", "max_tokens", "max_output_tokens",
    })



    # ---- SDK 客户端（懒创建；切换供应商 = 重建 adapter = 新客户端）----

    def _sdk(self) -> Any:
        if self._client is None:
            self._client = self._strategy.create_client(self)
        return self._client

    # ---- 请求头（H1 2026-09-25——统一模板占位符接入）----

    def request_headers(self) -> dict[str, str] | None:
        """本次请求 headers（动态渲染单源——渲染器存在时逐请求 render）。

        静态路径（无渲染器）返回 None：headers 已在客户端级注入
        （default_headers）。动态路径由 `_merge_request_headers` 送入 SDK
        `extra_headers`——per_call 占位符每请求重新取值。
        """
        if not self.headers or self.headers_render is None:
            return None
        return self.headers_render(dict(self.headers))

    def _merge_request_headers(self, kwargs: dict) -> None:
        """请求 kwargs 注入请求头（三个 kwargs 构建器尾部单点调用）。"""
        extra = self.request_headers()
        if extra:
            kwargs["extra_headers"] = extra

    # ---- 非流式调用 ----

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             capabilities: dict | None = None, format: dict | None = None,
             *, max_tokens: int | None = None):
        """非流式对话（Phase 2：委托协议策略）。"""
        return self._strategy.chat(self, messages, tools, capabilities, format,
                                   max_tokens=max_tokens)

    # ---- 媒体内容预处理（协议无关转换，门控在 llm/media.py）----




    # ---- 请求 kwargs 公共构建（R2 2026-09-16——三协议 × 流/非流单源）----
    # 目的（审计 R2）：六条路径此前各自内联拼 kwargs（条件分档与注释重复）；
    # 现按协议收成三个构建器——chat/stream 共用同一实现（差异只有 stream
    # 标志与 stream_options）。**请求面零漂移**由 test_adapter_protocol 的
    # 六路径快照守卫（重构前后 JSON 逐字节一致，R2 已跑对照）。







    # ---- 流式调用（归一化事件，协议无关）----

    def chat_stream(self, messages: list[dict], tools: list[dict] | None = None,
                    capabilities: dict | None = None,
                    response_format: dict | None = None,
                    *, reasoning=(), timeout: float | None = None,
                    max_retries: int | None = None,
                    cancel_token=None):
        """流式对话（Phase 2：委托协议策略）。

        `timeout`（CMP-2B）：**本次请求**的供应商 inactivity 阈值（秒）。
        非 None 时由协议层作为 SDK 的 per-request `timeout` 下发；默认同时
        禁用 SDK 请求级重试（超时必须真正中止，而不是被 SDK 重试延长）。

        `max_retries`（PLAN-000428 C1）：**本次请求的传输层重试覆盖**。
        非 None 时以该值替代"timeout ⇒ 0"的默认，使带 inactivity timeout 的
        侧调用（summarize）也能按配置重试无输出/网络失败。None = 旧行为。

        `cancel_token`（T1）：取消凭据（TurnToken/兼容对象）。协议层在流建立
        与读取间检查/竞态该取消源，取消时主动 close 底层流且不产 done/error；
        全部实际流式协议（compatible/responses/claude）支持显式该参数。
        """
        extra = {}
        if reasoning:
            extra["reasoning"] = reasoning
        if timeout is not None:
            extra["timeout"] = float(timeout)
        if max_retries is not None:
            extra["max_retries"] = int(max_retries)
        if cancel_token is not None:
            extra["cancel_token"] = cancel_token
        if not extra:
            # 空旁路 = 旧行为（自定义/测试 Strategy 的 stream 无需新增参数）
            return self._strategy.stream(self, messages, tools, capabilities,
                                         response_format)
        return self._strategy.stream(self, messages, tools, capabilities,
                                     response_format, **extra)

    def _stream_client(self, timeout: float | None,
                       max_retries: int | None = None) -> Any:
        """流式请求的 SDK 客户端（per-request inactivity timeout 单点）。

        SDK 的客户端 `max_retries` 会重试 APITimeoutError（连接建立/首包
        等待超时）——侧调用默认要求"阈值处真正中止"，故 timeout 非 None 且
        未显式给 `max_retries` 时用 `with_options(max_retries=0)` 关闭请求级
        重试；timeout 本身作为本次 create 的 `timeout` 参数（httpx read
        timeout 按每次 read 重置）。

        `max_retries` 非 None（summarize 的 C1 契约）= 显式请求级重试覆盖：
        按该值重试，每次尝试仍受同一 timeout 约束；供"无输出/网络失败"使用。
        """
        client = self._sdk()
        if timeout is not None or max_retries is not None:
            retries = max_retries if max_retries is not None else 0
            client = client.with_options(max_retries=int(retries))
        return client




    # ---- 格式转换 ----
