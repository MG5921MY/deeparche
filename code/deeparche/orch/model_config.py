"""
模型配置解析（纯函数——平台零约定：S3 2026-09-12）。

本模块只处理"给定配置字典 → 模型级生效配置"的纯计算与 TOML 读取；
产品两级配置发现（用户级/本地级）与默认值见
`deeparche.product.orch.config`（平台不读取任何用户目录、不携带默认配置）。

内容：
- load_toml / deep_merge（通用解析与合并）
- 模型能力表（MODEL_LIMITS/MODEL_EFFORTS/MODEL_MODALITIES——对齐 models.dev）
  维护纪律（0.8.0 审计 B6）：硬编码数据带来源与核对日期；官方调整后更新
  并同步日期（当前核对：2026-09）
- resolve_model_config / model_context_limit
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from deeparche.core.media import VIDEO_FPS_DEFAULT  # 单源（2026-09-13）
from deeparche.llm.adapter import DEFAULT_EFFORT, THINKING_EFFORTS

# Python 3.11+ 内置 tomllib
try:
    import tomllib
except ImportError:
    # Python 3.10 兼容性
    try:
        import tomli as tomllib  # type: ignore
    except ImportError:
        tomllib = None  # type: ignore


# ============================================================
# 通用解析与合并（纯函数）
# ============================================================

def load_toml(path: Path, *, raise_on_error: bool = False) -> dict:
    """加载 TOML 文件。

    默认行为（兼容既有调用方）：文件不存在/读取或解析失败返回空字典，
    解析失败同时打印 warning（失败**可见**——不静默降级）。

    `raise_on_error=True`（投影等需要区分“合法空配置”与“解析失败”的调用方）：
    - 文件不存在仍返回 `{}`；
    - 读取/解析/无可用解析器失败抛出异常，不打印 warning、不返回 `{}`。
    """
    if not path.exists():
        return {}
    if tomllib is None:
        # 2026-10-06（W2-3a）：配置存在却无可用解析器——此前**静默**返回空 dict，
        # 用户以为配置生效实则全默认（与本仓"不静默降级"铁律冲突的最后一处）。
        msg = (f"配置文件未生效（{path}）：无可用 TOML 解析器"
               "——需 Python 3.11+ 或安装 tomli（pip install tomli）")
        if raise_on_error:
            raise RuntimeError(msg)
        import sys
        import warnings
        warnings.warn(msg, RuntimeWarning)
        print(f"warning: {msg}", file=sys.stderr)
        return {}
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except Exception as exc:
        if raise_on_error:
            raise
        # 2026-08-13（第四轮审计 P2）：配置解析失败静默返回空 dict——
        # 权限/业务配置静默失效（用户以为规则生效实则默认）。
        # 风格对齐"发现/记录/反馈"——stderr 警告（不中断）。
        import sys
        import warnings
        print(f"warning: 配置解析失败 {path}: {exc}", file=sys.stderr)
        print("  （各节/键的正确写法与可粘贴片段可查 config_info"
              "——只读，不会改动配置）", file=sys.stderr)
        # 2026-10-06（W2-3a）：补 warnings 通道（程序化可见——仓内主流风格，
        # 同族见 core/loop.py 的「工具列表读取失败」）；上方 stderr 打印原样不动。
        warnings.warn(f"配置文件未生效（解析失败）: {path}: {exc}",
                      RuntimeWarning)
        return {}


def deep_merge(base: dict, override: dict) -> dict:
    """深度合并两个字典。override 覆盖 base。

    设计原理：
    - 只合并非 None 值
    - 嵌套字典递归合并

    参数：
        base: 基础字典
        override: 覆盖字典

    返回：
        合并后的字典
    """
    result = dict(base)
    for key, value in override.items():
        if value is None:
            continue
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


# ============================================================
# 模型身份层（2026-10-02——inherits / name / aliases）
# 与"参数层"（resolve_model_config 的能力键）正交：
#   节名 = API 契约名（唯一主键）· name = 展示名 · aliases = 输入简称
#   inherits = 配置复用（省写配置；与 aliases 完全无关维度）
# ============================================================

_INHERITS_KEY = "inherits"
_IDENTITY_KEYS = ("inherits", "name", "aliases")


def expand_model_section(models_cfg: dict, model: str) -> dict:
    """展开 `inherits` 继承（**单层禁链**——fail-visible）。

    语义（用户定稿 2026-10-02）：**默认全部继承、在场即覆盖（含空值）、数组整替**。
    子节未写的键 ⇒ 父节值；子节写了（即使 `[]` / `""`）⇒ 覆盖（= "手动制空"）。

    Raises:
        ValueError: 自引用 / 父节未定义 / 父节自身有 `inherits`（链式禁）
    """
    section = dict(models_cfg.get(model) or {})
    parent_ref = section.get(_INHERITS_KEY)
    if parent_ref is None:
        return section
    if not isinstance(parent_ref, str) or not parent_ref:
        raise ValueError(
            f'[models."{model}"].inherits 无效: {parent_ref!r}（期望模型节名字符串）')
    if parent_ref == model:
        raise ValueError(f'[models."{model}"].inherits 不得自引用')
    parent = models_cfg.get(parent_ref)
    if not isinstance(parent, dict):
        raise ValueError(
            f'[models."{model}"].inherits 指向未定义的节: {parent_ref!r}')
    if _INHERITS_KEY in parent:
        raise ValueError(
            f'[models."{model}"].inherits 禁止链式：父节 {parent_ref!r} 自身也有 '
            f'inherits（单层——flatten 后再引用）')
    merged = {k: v for k, v in parent.items() if k != _INHERITS_KEY}
    for key, val in section.items():          # 子节键在场即覆盖（含空值）
        if key == _INHERITS_KEY:
            continue
        merged[key] = val
    return merged


def model_identity(models_cfg: dict, model: str) -> dict:
    """模型身份解析（继承展开后）：{"name": 展示名（缺省=节名）, "aliases": [...]}。"""
    section = expand_model_section(models_cfg, model)
    name = section.get("name")
    aliases = section.get("aliases")
    return {
        "name": str(name) if name else model,
        "aliases": tuple(str(a) for a in aliases) if aliases else (),
    }


def resolve_model_ref(ref: str, models_cfg: dict, candidates) -> str | None:
    """模型引用解析（**别名功能按需开启**——未配 aliases 时行为与精确匹配一致）。

    优先级（用户直觉：所见即所打）：
      节名精确 > alias（casefold）> name（casefold）
    歧义（多个候选同名/同别名）⇒ **可见拒绝**（ValueError 列候选 +
    "子节 aliases = [] 制空"提示——不静默择一）。

    Returns:
        命中的节名（candidates 内）；无命中 → None（调用方列可用）
    """
    ref = (ref or "").strip()
    if not ref:
        return None
    candidates = list(candidates or [])
    if ref in candidates:
        return ref
    key = ref.casefold()
    alias_hits: list[str] = []
    name_hits: list[str] = []
    for model in candidates:
        ident = model_identity(models_cfg, model)
        if any(a.casefold() == key for a in ident["aliases"]):
            alias_hits.append(model)
        elif ident["name"].casefold() == key:
            name_hits.append(model)
    hits = alias_hits or name_hits      # 别名优先于展示名
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        kind = "别名" if alias_hits else "名称"
        raise ValueError(
            f"{kind} {ref!r} 歧义: {', '.join(hits)}"
            "（继承别名撞车时可子节 `aliases = []` 制空；或用节名/改别名）")
    return None


# ============================================================
# 模型能力表（默认值单源；对齐 models.dev limit——Kilo 上下文上限即模型能力）
# 用途：context_window 默认值（未显式配置时）；用户可在 toml/CLI 覆盖
# 维护纪律（0.8.0 审计 B6）：硬编码数据带来源与核对日期；官方调整后更新
# 并同步日期（当前核对：2026-09）
# ============================================================

MODEL_LIMITS: dict[str, dict[str, int]] = {
    # MiMo 官方（Codex 参考配置 model_context_window = 1048576）
    # 2026-10-19：补录 v2.6 系列（2.6 全模态三型同能力面——此前表内无条目，
    #   未显式配置的用户会落到 DEFAULT_CONTEXT_WINDOW=262144 且 modalities 回退纯文本）
    "mimo-v2.6-pro": {"context": 1048576, "output": 131072},
    "mimo-v2.6-flash": {"context": 1048576, "output": 131072},
    "mimo-v2.6-pro-ultraspeed": {"context": 1048576, "output": 131072},
    "mimo-v2.5-pro": {"context": 1048576, "output": 131072},
    "mimo-v2.5": {"context": 1048576, "output": 131072},
    # DeepSeek 官方（V4 文档：上下文 1M，输出最大 384K）
    "deepseek-v4-pro": {"context": 1048576, "output": 393216},
    "deepseek-flash": {"context": 1048576, "output": 393216},
}

# 模型官方可用档位（模型级 thinking_efforts 的内置默认；用户可在 [models.<name>] 覆盖）
MODEL_EFFORTS: dict[str, tuple[str, ...]] = {
    "mimo-v2.6-pro": ("low", "medium", "high"),
    "mimo-v2.6-flash": ("low", "medium", "high"),
    "mimo-v2.6-pro-ultraspeed": ("low", "medium", "high"),
    "mimo-v2.5-pro": ("low", "medium", "high"),
    "mimo-v2.5": ("low", "medium", "high"),
    "deepseek-v4-pro": ("low", "medium", "high", "max"),
    "deepseek-flash": ("low", "medium", "high", "max"),
}

# 模型输入模态（内置默认；用户可在 [models.<name>] / [models."*"] 的 modalities 覆盖）
# 依据（2026-08-01 真实端点实测 + 官方文档；2026-10-19 补 v2.6 全模态系列）：
# - mimo-v2.6 系列：全模态（text/image/audio/video）——2.6 三型同能力面
# - mimo-v2.5：全模态；mimo-v2.5-pro：纯文本
# - deepseek 系列：纯文本（官方 responses 文档明示 input_image 替换为占位）
MODEL_MODALITIES: dict[str, tuple[str, ...]] = {
    "mimo-v2.6-pro": ("text", "image", "audio", "video"),
    "mimo-v2.6-flash": ("text", "image", "audio", "video"),
    "mimo-v2.6-pro-ultraspeed": ("text", "image", "audio", "video"),
    "mimo-v2.5": ("text", "image", "audio", "video"),
    "mimo-v2.5-pro": ("text",),
    "deepseek-v4-pro": ("text",),
    "deepseek-flash": ("text",),
}

# 视频参数默认（MiMo 官方：fps 默认 2 范围 [0.1,10]；resolution default|max）
# VIDEO_FPS_DEFAULT 单源在 core.media（2026-09-13——消除 llm/orch 双声明）
VIDEO_RESOLUTION_DEFAULT = "default"

#: **未收录模型的上下文窗口兜底**（2026-10-19 用户裁定）——取 256k：主流 harness
#: 的常见默认值。此前未收录即 0 ⇒ **压缩判定整体暂停**（`CompactionPolicy.
#: max_tokens=0` 直接 return None），长会话只能靠厂商硬限兜底。现在改为按 256k
#: 估算并**保留可见告警**（提醒用户按真实模型配 `[models.<模型>].context_window`）。
DEFAULT_CONTEXT_WINDOW = 262144


def resolve_model_config(
    model: str,
    toml_config: dict | None,
    cli: dict,
    *,
    model_map: Mapping[str, str] | None = None,
) -> dict:
    """解析模型级配置（对齐 opencode ModelOptions；方案 A：模型参数只在模型域）。

    `model_map` 是供应商的 **wire model ID → profile ID** 精确指针：
    `profile = model_map.get(model, model)`；所有能力查找使用 profile，
    但调用方仍把 wire ID 发给供应商 API。无 map 时行为与既有完全一致。

    优先级（每项独立）：
    1. cli 显式值（非 None——用户临时意图最高）
    2. [models."<profile>"] 具体模型节（含 `inherits` 继承展开——2026-10-02）
    3. [models."*"] 通配节（所有模型默认参数）
    4. 内置官方（MODEL_LIMITS 能力表 / MODEL_EFFORTS 官方档位 / THINKING_EFFORTS）

    `inherits` 继承规则（2026-10-02 用户定稿）：
    - **默认全部继承**：子节未写的键 ⇒ 继承父节值（含 name/aliases）；
    - **在场即覆盖（含空值）**：子节写了的键 ⇒ 覆盖父节；空值 = "手动制空"
      （`aliases = []` / `name = ""`——数组**整替**不拼接）；
    - **单层禁链**：父节自身不得再有 `inherits`（fail-visible 拒绝）。

    支持键：thinking / thinking_effort / thinking_efforts / max_output_tokens / context_window
    / modalities / video_fps / video_resolution / sampling（2026-08-19 注释修正——
    sampling 未列入；[agent] 不再承载模型参数——旧配置键不再读取）
    身份键（不进生效配置——identity 层）：name / aliases / inherits

    Args:
        model: wire 模型名（发给供应商 API 的身份）
        toml_config: 合并后的配置字典（含 [models] 节）
        cli: CLI 参数值（None = 未显式指定）
        model_map: 供应商 wire ID → [models] profile ID 的精确映射

    Returns:
        模型级生效配置字典（含全部键）

    Raises:
        ValueError: `inherits` 链式/自引用/指向未定义节（配置错误 fail-visible）
    """
    toml_config = toml_config or {}
    models_cfg = toml_config.get("models") or {}
    profile = (model_map or {}).get(model, model)
    m = expand_model_section(models_cfg, profile)  # 具体 profile 节（含继承展开）
    wild = models_cfg.get("*") or {}  # 通配默认节

    def pick(key: str):
        """具体模型 > 通配 > None。"""
        if key in m:
            return m[key]
        if key in wild:
            return wild[key]
        return None

    limits = MODEL_LIMITS.get(profile, {})
    official = MODEL_EFFORTS.get(profile)

    # 思考开关：CLI > 模型配置（具体 > 通配）> 默认开启
    thinking = cli.get("thinking")
    if thinking is None:
        thinking = pick("thinking")
    if thinking is None:
        thinking = True

    # 可用档位：CLI > 模型配置（用户显式全权）> 官方档位 > 内置五档
    efforts_cfg = cli.get("thinking_efforts") or pick("thinking_efforts")
    if efforts_cfg:
        efforts = tuple(efforts_cfg)
    else:
        efforts = official or THINKING_EFFORTS

    # 档位：CLI > 模型配置 > 默认 high；不在可用档位时降级（模型配置值 > 列表首项）
    effort = cli.get("thinking_effort") or pick("thinking_effort") or DEFAULT_EFFORT
    if effort not in efforts:
        effort = pick("thinking_effort") or efforts[0]

    # 输出上限：CLI > 模型配置 > 能力表
    max_output_tokens = cli.get("max_output_tokens") or pick("max_output_tokens")
    if max_output_tokens is None:
        max_output_tokens = limits.get("output")

    # 上下文窗口：CLI > 模型配置 > 能力表 > 兜底 256k（2026-10-19 用户裁定；
    # 未收录模型不再退化为 0——否则压缩判定整体暂停）
    context_window = cli.get("context_window") or pick("context_window") or 0
    if not context_window:
        context_window = limits.get("context") or DEFAULT_CONTEXT_WINDOW

    # 输入模态：CLI（--modalities）> 模型配置（具体 > 通配）> 内置能力表 > 纯文本
    modalities = cli.get("modalities")
    if not modalities:
        modalities = pick("modalities")
    if not modalities:
        modalities = MODEL_MODALITIES.get(profile, ("text",))

    # 视频参数：CLI > 模型配置 > 官方默认
    video_fps = cli.get("video_fps") or pick("video_fps") or VIDEO_FPS_DEFAULT
    video_resolution = cli.get("video_resolution") or pick("video_resolution") or VIDEO_RESOLUTION_DEFAULT

    # 采样参数（2026-08-16 A3）：具体模型 > 通配 > None（不发送=provider 默认；
    # 透传通道 extra_body/extra_kwargs 同源解析）
    from deeparche.llm.adapter import SamplingConfig

    def _list(v):
        return list(v) if v else None

    sampling = SamplingConfig(
        temperature=pick("temperature"),
        top_p=pick("top_p"),
        stop=_list(pick("stop")),
        frequency_penalty=pick("frequency_penalty"),
        presence_penalty=pick("presence_penalty"),
        extra_body=dict(pick("extra_body")) if pick("extra_body") else None,
        extra_kwargs=dict(pick("extra_kwargs")) if pick("extra_kwargs") else None,
    )

    return {
        "thinking": thinking,
        "thinking_effort": effort,
        "thinking_efforts": efforts,
        "max_output_tokens": max_output_tokens,
        "context_window": context_window,
        "modalities": tuple(modalities),
        "video_fps": float(video_fps),
        "video_resolution": video_resolution,
        "sampling": sampling,
    }


def model_context_limit(model: str) -> int:
    """模型上下文上限（未收录模型返回 0 = 由调用方回退自动估算）。"""
    limits = MODEL_LIMITS.get(model)
    return limits["context"] if limits else 0
