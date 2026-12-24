"""模型派生状态的**单点解析与应用**（2026-10-20 装配链审计 · S1）。

## 为什么需要本模块

一次"模型变更"（`/provider` `/model` `/agent` 带 model、`/sessions resume`、`--task` 续接、
服务面恢复）必须让 **8 组持有者**同时指向目标模型：

| # | 持有者 | 内容 |
|---|---|---|
| H1 | `components.llm.adapter` / `components.adapter` / `cost_tracker.pricing` / 连接层 timeout·retries | `rebuild_llm` |
| H2 | `components.compaction.max_tokens` | 目标模型 `context_window` |
| H3 | `loop.capabilities` | 目标模型媒体能力（序列化门控） |
| H4 | `ctx.model` / `thinking` / `thinking_effort` / `max_output_tokens` / `context_window` | 命令面真源 |
| H5 | `ctx.active_spec` | 供应商 spec（reviewer 供应商继承 / 子代理供应商解析与计费 / `/config` 显示） |
| H6 | `session.checkpoint["provider"/"model"]` | 会话级持久化 |
| H7 | `components.model_ref["spec"/"model"]` | 系统调用（title / summarize / reviewer）的「继承当前会话」可变锚 |
| H8 | `subagent_mgr.active_spec`（显式 manager） | 子代理供应商基准（白黑名单 / 模型列表校验 / 继承父模型定价） |

审计实测：**H1 有单点实现（`rebuild_llm`），H2–H6 靠每个变更点手抄** ⇒ 抄漏即静默
不一致（当时查出 5 处活缺口：`/agent` 缺 H3/H6、`/sessions resume` 缺 H3/H4/H5）。
H7/H8 同理（OUT-000826）：API/WebUI `session.resume` 只经 `apply_to_components`
恢复 H1–H3 ⇒ `components.model_ref` 与子代理 `active_spec` 仍指启动模型，
summarize / title / reviewer 实际请求继承旧模型。
本模块把这件事收成四个**单职责**函数，变更点只允许调它们：

    st = resolve_model_state(model, toml, spec=spec, explicit_effort=...)  # 纯：解析
    apply_to_components(components, st, presets=..., media_exts=...)       # 副作用 H1–H3 + H7
    write_command_state(ctx, st, persist=True)                             # 副作用 H4–H6 + H8
    sync_model_anchors(components, st, subagent_mgr=...)                   # 副作用 H7–H8（幂等复用）

**解析只能有一个入口**：`resolve_model_config(model, toml, {}, model_map=...)`
—— 第三个参数（显式覆盖）恒为 `{}`，因为"把上一个模型解析出来的值当显式覆盖"
是本族缺陷的根因（`d26ac9f`）。`model_map` 来自目标供应商 spec，只用于选择
能力 profile；用户显式选过的思考档位走 `explicit_effort`（来自
`checkpoint["thinking_effort"]`，只有 `/thinking` 会写它）。

**缓存稳定性**：本模块只改运行期对象引用与字段，不触碰 `system` / `tools` 字节，
不改变模型可见文本。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ModelState:
    """目标模型的**全部派生状态**（解析结果，不可变）。

    `cfg` 是 `resolve_model_config` 的完整返回（媒体能力、sampling 等都要用它）；
    其余字段是"已定稿"的值，避免调用方各自再算一遍。
    """

    provider: str
    model: str
    cfg: dict
    thinking: bool
    effort: str
    max_output_tokens: Any
    context_window: Any
    spec: Any = None
    sampling: Any = None
    restored: bool = False
    #: 恢复失败时的**可见原因**（restored=False 且会话确有快照时非空；
    #: 旧会话无快照 / 正常恢复 = 空串）。调用方据此显式 fallback，不静默冒充。
    fallback_reason: str = ""
    #: 解析期收集的**可见提示**（如档位不在可用列表被忽略），由调用方决定打印方式
    notes: tuple[str, ...] = field(default_factory=tuple)


def resolve_model_state(model: str, toml_config: dict | None, *, spec: Any = None,
                        explicit_effort: Any = None, sampling: Any = None,
                        restored: bool = False,
                        fallback_reason: str = "") -> ModelState:
    """解析目标模型的派生状态（**纯函数，无副作用**）。

    Args:
        model: 目标模型名。
        toml_config: 合并后的配置（`[models.*]`）。
        spec: 目标供应商 spec（未知时传 None —— 只解析模型参数）。
        explicit_effort: **用户显式选过的**思考档位（会话级持久化值）；
            不在目标模型可用档位内时**忽略并记录提示**（模型配置生效）。
        sampling: 覆盖 sampling（智能体级预设用）；None = 取模型配置值。
        restored: 标记"这是恢复出来的状态"（只影响调用方语义，不影响解析）。
    """
    from deeparche.orch.model_config import resolve_model_config

    cfg = resolve_model_config(
        model, toml_config or {}, {},
        model_map=getattr(spec, "model_map", None))
    efforts = cfg["thinking_efforts"] or ()
    thinking = cfg["thinking"]
    effort = cfg["thinking_effort"]
    notes: list[str] = []
    if explicit_effort:
        if explicit_effort in efforts:
            thinking, effort = True, explicit_effort
        else:
            notes.append(
                f"档位 {explicit_effort} 不在 {model} 的可用档位 "
                f"{'/'.join(efforts)} 内——按模型配置 {effort} 生效")
    return ModelState(
        provider=str(getattr(spec, "id", "") or ""),
        model=model,
        cfg=cfg,
        thinking=thinking,
        effort=effort,
        max_output_tokens=cfg["max_output_tokens"],
        context_window=cfg["context_window"],
        spec=spec,
        sampling=cfg["sampling"] if sampling is None else sampling,
        restored=restored,
        fallback_reason=fallback_reason,
        notes=tuple(notes),
    )


def snapshot_active_config(checkpoint: Any, *, provider: str = "",
                           model: str = "", agent: str = "") -> None:
    """首次落盘时补写**会话 active 配置快照**（只补缺失字段——单点）。

    语义（PLAN-000418 T1 / ASSESSMENT-000058）：

    - 进入 checkpoint 的只有 `provider` / `model` / `agent`；
    - `thinking_effort` 是**用户显式选择**字段（只有 `/thinking` 写它），
      本 helper **不写默认档位**；
    - `agent_type` 是结构类型（primary/subagent，由生命周期维护）——
      本 helper 不覆盖；
    - `max_output_tokens` / `context_window` / `active_spec` / `model_ref` /
      API key / base_url / system_spec identity 都是派生或运行时对象，
      不持久化为会话 active 配置。

    只在已有值缺失时写入：`/provider` `/model` `/agent` 的显式切换
    （persist=True 先写 checkpoint）不被覆盖。空值不写空快照。
    """
    if not isinstance(checkpoint, dict):
        return
    _p = str(provider or "")
    _m = str(model or "")
    _a = str(agent or "")
    if _p and not checkpoint.get("provider"):
        checkpoint["provider"] = _p
    if _m and not checkpoint.get("model"):
        checkpoint["model"] = _m
    if _a and not checkpoint.get("agent"):
        checkpoint["agent"] = _a


def snapshot_session_config(ctx: Any) -> None:
    """命令面包装：从 `CommandContext` 取当前有效配置写入会话快照。

    唯一调用点 = 产品层首次 materialize/save（`save_session` → pending 会话）。
    非 pending 的后续保存不补写（不改变既有会话的配置快照）。
    """
    session = getattr(ctx, "session", None)
    checkpoint = getattr(session, "checkpoint", None)
    preset = getattr(ctx, "start_preset", None)
    snapshot_active_config(
        checkpoint,
        provider=str(getattr(ctx, "provider", "") or ""),
        model=str(getattr(ctx, "model", "") or ""),
        agent=str(getattr(preset, "name", "") or ""),
    )


def sync_model_anchors(components: Any, st: ModelState, *,
                       subagent_mgr: Any = None) -> None:
    """把状态同步到**系统调用继承源与子代理基准**（H7–H8，单点）。

    - H7 `components.model_ref["spec"/"model"]`：title / summarize / reviewer
      的「继承当前会话」读这个可变锚（`assembly.py` 的 live getter）；
    - H8 显式 `subagent_mgr.set_active_spec`：子代理供应商基准（白黑名单判定 /
      单段模型列表校验 / 继承父模型时的定价都读它）。

    `st.spec is None` 时**不写**：未知供应商不能污染锚（否则系统调用会指向
    一个不存在的 spec、子代理按空基准算策略）。调用方（`apply_to_components`
    / `write_command_state` / `restore_llm_settings`）共用本函数——幂等。
    """
    if st.spec is None:
        return
    ref = getattr(components, "model_ref", None)
    if isinstance(ref, dict):
        ref["spec"] = st.spec
        ref["model"] = st.model
    if subagent_mgr is not None and hasattr(subagent_mgr, "set_active_spec"):
        subagent_mgr.set_active_spec(st.spec)


def apply_to_components(components: Any, st: ModelState, *,
                        presets: Any = None, media_exts: Any = None) -> None:
    """把状态应用到**组件层**（H1–H3 + H7，单点）。

    - H1 `rebuild_llm`（adapter / 组件引用 / 定价 / 连接层；FallbackLLM 整链重建）；
    - H2 `compaction.max_tokens`（目标模型窗口——压缩判定基准）；
    - H3 `loop.capabilities`（媒体门控——切换/恢复后历史媒体按新模型重新门控）；
    - H7 `components.model_ref`（系统调用继承源锚——与重建同步，防止
      恢复路径只换 adapter、title/summarize/reviewer 仍打启动模型）。

    `spec` 缺失（`ModelState.spec is None`）时**不重建**：不知道目标供应商就无法
    重建连接层，静默沿用当前 adapter 比乱建更安全；调用方应保证 spec 在场
    （H7 同步同样跳过——不写未知供应商）。
    """
    from deeparche.core.media import media_capabilities
    from deeparche.llm.adapter import ThinkingConfig
    from deeparche.orch.providers import rebuild_llm
    from deeparche.product.orch.template import (
        make_headers_renderer, needs_render)

    if st.spec is not None:
        # 从静态供应商切到含 {affinity_key}/{session_id} 的供应商时，
        # 旧 adapter 没有渲染器；用装配期保存的 RenderContext 重建。
        renderer = None
        ctx = getattr(components, "render_ctx", None)
        if ctx is not None and (
                needs_render(getattr(st.spec, "headers", None))
                or needs_render(getattr(st.spec, "request_extensions", None))):
            renderer = make_headers_renderer(
                ctx, where="[providers] headers/request_extensions")
        rebuild_llm(components, st.spec, st.model,
                    thinking=ThinkingConfig(enabled=st.thinking, effort=st.effort),
                    max_output_tokens=st.max_output_tokens,
                    presets=presets, sampling=st.sampling,
                    headers_render=renderer)
        keeper = getattr(components, "cache_keeper", None)
        if keeper is not None:
            try:
                keeper.reconfigure_provider(st.spec.id)
            except Exception:              # noqa: BLE001
                keeper.stop()
    if st.context_window:
        components.compaction.max_tokens = st.context_window
    components.loop.capabilities = media_capabilities(st.cfg, media_exts)
    # H7：系统调用通道（title / summarize / reviewer）的继承源锚——组件层
    # 重建后必须同步；此前恢复路径漏写 ⇒ 通道 C 仍打启动模型（OUT-000826）。
    sync_model_anchors(components, st)


def write_command_state(ctx: Any, st: ModelState, *, persist: bool = False) -> None:
    """把状态写到**命令面真源与会话**（H4–H6 + H8，单点）。

    Args:
        ctx: 命令上下文（`CommandContext`——需有 `model` / `thinking` /
            `thinking_effort` / `max_output_tokens` / `context_window` /
            `active_spec` / `session` 字段）。
        st: 已解析并已应用到组件的状态。
        persist: 是否写 `checkpoint` 并立即落盘（`/model` `/agent` 切换 = True；
            `/sessions resume` 的值本来就从 checkpoint 来 = False，避免无意义重写）。
    """
    ctx.model = st.model
    ctx.thinking = st.thinking
    ctx.thinking_effort = st.effort
    ctx.max_output_tokens = st.max_output_tokens
    ctx.context_window = st.context_window
    if st.spec is None:
        return
    ctx.active_spec = st.spec
    # H7/H8：系统调用继承源锚 + 子代理供应商基准——与 `apply_to_components`
    # 复用同一单点（此前两处手抄，抄漏即静默不一致）。
    sync_model_anchors(getattr(ctx, "components", None), st,
                       subagent_mgr=getattr(ctx, "subagent_mgr", None))
    if not persist:
        return
    ctx.session.checkpoint["provider"] = st.provider
    ctx.session.checkpoint["model"] = st.model
    from deeparche.product.orch.actions.base import save_session
    save_session(ctx)
