"""subagent_models —— subagent.py 拆分（批 A，纯搬运）。

由 subagent.py 提取的 SubAgentModelService（Phase 5 组合化）：方法与实现零改动；
SubAgentManager 通过多继承组合本 mixin（对外符号与行为不变）。

pytest/回归锚点：tests/test_subagent.py、test_subagent_persistence.py。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from deeparche.llm.constants import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_S
from deeparche.orch import providers as _providers
from deeparche.orch.providers import api_key_env_name, resolve_api_key, resolve_headers, select_model
def _effective_parent_loop(deps: Any) -> Any:
    getter = getattr(deps, "parent_loop_getter", None)
    if callable(getter):
        loop = getter()
        if loop is not None:
            return loop
    return deps.parent_loop


def _effective_parent_session_id(deps: Any) -> str:
    getter = getattr(deps, "session_id_getter", None)
    if callable(getter):
        sid = getter()
        if sid:
            return str(sid)
    return str(getattr(deps, "session_id", "")
               or getattr(deps, "parent_session_id", "") or "")


from deeparche.orch.subagent_config import (
    SubAgentConfig,
    SubAgentResult,
)

# ============================================================
# 统一片段生成器（F9 / T8——**单源**，2026-10-06）
# ============================================================

# 片段前缀（**唯一**出现处——两类消费方共用，见下）
PASTE_PREFIX = "可粘贴配置：\n"


def toml_literal(value: Any) -> str:
    """Python 值 → TOML 字面量（bool/int/float/str/数组/内联表）。

    未支持类型 ⇒ ValueError（**不静默降级**成 repr 之类的非法 TOML）。
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_literal(v) for v in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "{ " + ", ".join(f"{k} = {toml_literal(v)}"
                                for k, v in value.items()) + " }"
    raise ValueError(
        f"不支持的配置值类型：{type(value).__name__}（{value!r}）")


def render_config_snippet(section: str, values: Mapping[str, Any] | None = None,
                          *, array: bool = False) -> str:
    """**统一片段生成器**（拒绝提示与 `config_info` 说明书**同一函数**）。

    两个消费方（不得各自拼片段）：
    1. 拒绝分支（F9）：模型更换/嵌套/名单越界被拒 ⇒ 提示里带**可直接粘贴**
       的配置片段；
    2. `config_info` 工具（T8）：查"某功能该怎样配" ⇒ 返回同款片段。

    机械可验属性（守卫断言）：
    - 以 `PASTE_PREFIX` 开头；
    - **去掉前缀后是合法 TOML**（`tomllib.loads` 可解析）；
    - 正文只含一个 `[section]` 头 + 若干 `key = <literal>` 行。

    Args:
        section: 节名（如 "subagent" / "agents.reviewer"——支持点号与引号分段）
        values: 键 → Python 值（`toml_literal` 格式化；保序）
        array: True 时生成 `[[section]]`（MCP 等数组表）

    Returns:
        "可粘贴配置：\\n[section]\\nkey = value..." ——可直接贴进配置文件
    """
    header = f"[[{section}]]" if array else f"[{section}]"
    lines = [header]
    for name, value in (values or {}).items():
        lines.append(f"{name} = {toml_literal(value)}")
    return PASTE_PREFIX + "\n".join(lines)


class SubAgentModelService:
    def __init__(self, manager):
        self._manager = manager

    def __getattr__(self, name):
        if name == "_manager":
            raise AttributeError(name)
        manager = object.__getattribute__(self, "_manager")
        try:
            return object.__getattribute__(manager, name)
        except AttributeError:
            return manager.__getattr__(name)

    def __setattr__(self, name, value):
        if name == "_manager":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_manager"), name, value)

    def _parse_model_selection(self, provider, model):
        """provider/model 双轨解析（原 736-795 逐字搬移；含凭证与列表校验）。

        Returns:
            (_parsed_spec, _parsed_model) 元组。
        """
        _parsed_spec = None
        _parsed_model = None
        if provider:
            _pid = provider
            _mname = model or ""
            _spec = self._deps.providers.get(_pid)
            if _spec is None:
                self._raise_deny(
                    "denied",
                    f"已拒绝：未找到供应商: {_pid}"
                    f"（可用: {'/'.join(self._deps.providers) or '无'}）"
                    f"——请先 model_info 查询目录")
            if not resolve_api_key(_spec):
                self._raise_deny(
                    "denied",
                    f"已拒绝：供应商 {_pid} 凭证缺失"
                    f"——需设置环境变量 {api_key_env_name(_spec.api_key)}")
            if _mname:
                try:
                    _mname = select_model(_spec, _mname)
                except ValueError as exc:
                    self._raise_deny("denied", f"已拒绝：{exc}")
            else:
                _mname = getattr(_spec, "default_model", "") or ""
            if not _mname:
                self._raise_deny(
                    "denied",
                    f"已拒绝：供应商 {_pid} 未声明默认模型"
                    f"——请传 model 参数指定")
            _parsed_spec, _parsed_model = _spec, _mname
        elif model and "/" in model:
            _pid, _mname = model.split("/", 1)
            _spec = self._deps.providers.get(_pid)
            if _spec is None:
                self._raise_deny(
                    "denied",
                    f"已拒绝：未找到供应商: {_pid}"
                    f"（可用: {'/'.join(self._deps.providers) or '无'}）"
                    f"——请先 model_info 查询目录")
            if not resolve_api_key(_spec):
                self._raise_deny(
                    "denied",
                    f"已拒绝：供应商 {_pid} 凭证缺失"
                    f"——需设置环境变量 {api_key_env_name(_spec.api_key)}")
            try:
                _mname = select_model(_spec, _mname)
            except ValueError as exc:
                self._raise_deny("denied", f"已拒绝：{exc}")
            _parsed_spec, _parsed_model = _spec, _mname
        return _parsed_spec, _parsed_model

    # ---- T3：provider/model 白黑名单（2026-10-05）------------------------

    def _model_lists(self) -> tuple[tuple, tuple]:
        """读 `[subagent]` 白/黑名单（缺省空 = 全开放）。

        **消费侧读配置**（而非 `SubAgentPolicy` 字段）——避免改动
        `product/orch/assembly.py`（在声明文件范围之外）。

        F1（2026-10-05）：**复用** `subagent_config._parse_model_list`——
        **单一实现 + 同样的 fail-visible 语义**（非法形状在**运行期路径**
        同样抛 ValueError，**不静默清空成"全开放"**）。
        """
        from deeparche.orch.subagent_config import _parse_model_list
        cfg = getattr(self._deps, "toml_config", None) or {}
        sec = cfg.get("subagent") if isinstance(cfg, dict) else None
        sec = sec if isinstance(sec, dict) else {}
        return (tuple(_parse_model_list(sec, "model_allowlist")),
                tuple(_parse_model_list(sec, "model_denylist")))

    def _check_model_allowed(self, provider: str, model: str) -> str | None:
        """白/黑名单校验——返回**拒绝原因**（含可粘贴 toml 片段）或 None。

        放行条件（缺省行为逐字节不变）：未配名单 / 无法判定 / **继承父模型**。
        通配符：`provider/*`（该供应商全部）、`*/model`（任意供应商该模型）、
        精确 `provider/model`。
        """
        allow, deny = self._model_lists()
        if not allow and not deny:
            return None
        pid, mname = str(provider or "").strip(), str(model or "").strip()
        if not pid or not mname:
            return None
        # 继承父免检（父自身用着的模型不被误拒）
        _pa = getattr(getattr(_effective_parent_loop(self._deps), "llm", None),
                      "adapter", None)
        _pm = getattr(_pa, "model", None)
        if _pm and mname == _pm:
            return None
        full = f"{pid}/{mname}"

        def _hit(pat: str) -> bool:
            if pat == full:
                return True
            if pat.endswith("/*") and pid == pat[:-2]:
                return True
            if pat.startswith("*/") and mname == pat[2:]:
                return True
            return False

        if allow and not any(_hit(p) for p in allow):
            # T8（2026-10-06）：片段经**统一生成器**（与 config_info 同一函数）
            return (f"已拒绝：模型 {full} 不在允许范围"
                    f"（[subagent] model_allowlist）\n"
                    + render_config_snippet(
                        "subagent", {"model_allowlist": [f"{pid}/*"]}))
        if deny and any(_hit(p) for p in deny):
            return (f"已拒绝：模型 {full} 在禁止范围"
                    f"（[subagent] model_denylist）\n"
                    + render_config_snippet(
                        "subagent", {"model_denylist": []}))
        return None

    def _check_model_allowed_for(self, _provider, model, _cfg,
                                 parsed_spec, parsed_model) -> str | None:
        """解析**生效** (provider_id, model) 后过名单（优先级链**末尾**）。

        链（0.50.0）：工具 provider+model > **继承父**（类型配置不再指定模型）。
        无任何显式选择 ⇒ 继承父 ⇒ **免检**。
        """
        _cur_id = str(getattr(self._deps.active_spec, "id", "") or "")
        if parsed_spec is not None:
            return self._check_model_allowed(
                str(getattr(parsed_spec, "id", "") or ""),
                str(parsed_model or ""))
        if model:
            return self._check_model_allowed(
                _cur_id, model.split("/", 1)[1] if "/" in model else model)
        return None

    def _reject_single_model_mismatch(self, model) -> SubAgentResult | None:
        """单段模型列表校验（当前供应商内换模型——不在列表可感知拒绝）。"""
        if not (model and "/" not in model):
            return None
        _cur = self._deps.active_spec
        if _cur is not None and getattr(_cur, "models", ()):
            _names = tuple(getattr(_cur, "models", ()) or ())
            if model not in _names:
                return SubAgentResult(
                    status="denied",
                    output=(
                        f"已拒绝：模型 {model} 不在当前供应商"
                        f"（{getattr(_cur, 'id', '?')}）可用列表"
                        f"（可用: {'/'.join(_names)}）"
                        f"——跨供应商请传 provider 参数"
                        f"（如 provider=\"mimo\" + model=\"mimo-v2.5\"）"),
                    subagent_id="", depth=0)
        return None

    def _model_cfg(self, model_name: str | None, spec: Any = None) -> dict:
        """模型配置解析（2026-08-19 #4——三处调用收敛——配置键新增单点维护）。

        子代理的模型配置解析唯一入口（capabilities 构建/档位校验/覆盖参数
        三处共用）——resolve_model_config(model, self._deps.toml_config, {},
        model_map=spec.model_map)——无 CLI 覆盖（子代理配置链语义——覆盖只
        来自类型配置/工具参数——不来自 CLI 启动参数）。

        Args:
            model_name: 模型名（None/空 = 返回空配置）
            spec: 目标供应商 spec（None = 不使用 model_map）

        Returns:
            解析后的模型配置 dict（[models.*] → 通配 → 内置）
        """
        if not model_name:
            return {}
        from deeparche.orch.model_config import resolve_model_config
        return resolve_model_config(
            model_name, self._deps.toml_config, {},
            model_map=getattr(spec, "model_map", None))

    def _resolve_target_model(self, model: str | None, _cfg: SubAgentConfig,
                              provider: str | None = None) -> str | None:
        """目标模型名（thinking_effort 档位校验基准）：
        工具 provider+model（显式供应商解析后模型名/双段/单段）→ 父当前模型。
        """
        if provider:
            _spec = self._deps.providers.get(provider)
            if _spec is not None:
                return model or getattr(_spec, "default_model", "") or None
        if model:
            return model.split("/", 1)[1] if "/" in model else model
        _pa = getattr(getattr(_effective_parent_loop(self._deps), "llm", None),
                      "adapter", None)
        return getattr(_pa, "model", None) if _pa else None

    def _validate_effort(self, target_model: str | None,
                         effort: str | None,
                         spec: Any = None) -> str | None:
        """thinking_effort 档位校验（2026-08-19 P3'——**拒绝+提示重选**——
        非降级——避免不可控——用户明确）：无效返回拒绝文本（可感知——
        模型自行重试正确档位）；有效/未传返回 None。"""
        if effort is None or not target_model:
            return None
        # 2026-08-19 #4：统一经 _model_cfg 解析（三处收敛）
        mcfg = self._model_cfg(target_model, spec=spec)
        efforts = tuple(mcfg.get("thinking_efforts") or ())
        if efforts and effort not in efforts:
            return (
                f"已拒绝：thinking_effort={effort} 对模型 {target_model} 无效"
                f"——可用档位：{'/'.join(efforts)}——请重新选择")
        return None

    def _apply_model_override(
        self, llm: Any, pa: Any, model: str | None, cfg: SubAgentConfig,
        effort: str | None, parsed_spec: Any = None,
        parsed_model: str | None = None, provider: str | None = None,
        child_session_id: str | None = None,
    ) -> Any:
        """应用模型覆盖（0.50.0）：工具 model（双段跨供应商/单段当前供应商）
        > 继承父运行值（类型配置不再指定模型）。
        双段已预解析（供应商/凭证/列表校验——run_subagent 拒绝语义）；
        此处只按解析结果构建 LLM（继承供应商协议/端点/凭证——与 /model
        同语义）。

        2026-08-19 修复（真实测试暴露——用户"子模型切换测试异常"）：
        **模型覆盖的参数必须来自目标模型配置（resolve_model_config——
        [models.*] → 通配 → 内置）——不得继承父 adapter 运行值**。此前
        max_output_tokens/sampling 取父 adapter——跨供应商时把父模型 max
        （deepseek-v4-pro 393216）传给只支持 131072 的 mimo-v2.5——API
        400 拒绝（"max_tokens is too large"——稳定复现）。实例默认走配置
        链——目标模型配置是唯一正确来源。"""

        # 目标模型配置（覆盖路径恒有目标——通配兜底——max_output_tokens/
        # sampling/thinking 全部来自目标模型而非父——2026-08-19 #4：统一
        # 经 _model_cfg 解析（三处收敛））
        target = parsed_model or model
        target_spec = parsed_spec or self._deps.active_spec
        mcfg = self._model_cfg(target, spec=target_spec)
        # W0-2（2026-10-06）：智能体级 sampling 覆盖（三通道同构——预设
        # agent.toml `[agent]` / 内联 `[agents.<name>]` 采样字段）。显式声明
        # 优先于目标模型配置；未声明（None）⇒ 零影响（既有路径不变）。
        if cfg.sampling is not None:
            mcfg = {**mcfg, "sampling": cfg.sampling}
        # H1 2026-09-25（统一模板占位符）：子代理渲染器（{session_id}=自身 id）
        _render, _factory = self._child_headers(pa, child_session_id)

        if parsed_spec is not None:
            return self._build_override_llm(
                llm,
                protocol=parsed_spec.protocol, base_url=parsed_spec.base_url,
                api_key=resolve_api_key(parsed_spec), model=parsed_model,
                thinking=self._effort_thinking(pa, effort, mcfg), mcfg=mcfg,
                append_suffix=parsed_spec.append_suffix,
                headers=resolve_headers(parsed_spec, render=_render),
                headers_render=_render, headers_render_child=_factory)
        if model and pa is not None:
            # 单段：当前供应商内换模型（父 adapter 同源——max_tokens 用
            # 目标模型配置——同供应商不同 max 亦不继承父）
            return self._build_override_llm(
                llm,
                protocol=pa.protocol, base_url=pa.base_url, api_key=pa.api_key,
                model=model, thinking=self._effort_thinking(pa, effort, mcfg),
                mcfg=mcfg, append_suffix=getattr(pa, "append_suffix", True),
                headers=getattr(pa, "headers", None),
                headers_render=_render, headers_render_child=_factory)
        if cfg.sampling is not None and pa is not None:
            # W0-2：**仅 sampling 覆盖**（无模型覆盖）——构建独立子实例
            # LLM：父 adapter 零触碰（model/max_output_tokens/thinking 沿用
            # 父运行值，只替换 sampling；与 `_bind_child_headers` 同模式）。
            return self._build_override_llm(
                llm,
                protocol=pa.protocol, base_url=pa.base_url, api_key=pa.api_key,
                model=getattr(pa, "model", ""),
                thinking=getattr(pa, "thinking", None),
                mcfg={"max_output_tokens": getattr(pa, "max_output_tokens", None),
                      "sampling": cfg.sampling},
                append_suffix=getattr(pa, "append_suffix", True),
                headers=getattr(pa, "headers", None),
                headers_render=_render, headers_render_child=_factory)
        return llm  # LLM 连接继承（协议/端点/凭证环境级——用户确认——

    def _child_headers(self, pa: Any, child_session_id: str | None):
        """子代理请求头渲染器（H1 2026-09-25）：`{session_id}`=自身 id。

        父 adapter 未注入工厂（未启用占位符头）→ (None, None)——沿用现有
        继承路径（平台零变化）。
        """
        factory = getattr(pa, "headers_render_child", None)
        if factory is None or not child_session_id:
            return None, None
        return (factory(child_session_id,
                        _effective_parent_session_id(self._deps)), factory)

    def _bind_child_headers(self, llm: Any, pa: Any,
                            child_session_id: str | None) -> Any:
        """**无模型覆盖**的继承路径：克隆父 adapter 为子代理绑定（H1）。

        仅当父 adapter 带重绑工厂时发生（产品启用占位符头——否则原对象返回，
        零变化）；FallbackLLM 链为父会话共享对象——不克隆（文档边界：
        链成员头渲染沿用父上下文）。
        """
        factory = getattr(pa, "headers_render_child", None)
        if factory is None or not child_session_id or pa is None:
            return llm
        if getattr(llm, "providers", None) is not None:   # FallbackLLM——不克隆
            return llm
        render = factory(child_session_id,
                         _effective_parent_session_id(self._deps))
        return self._build_override_llm(
            llm,
            protocol=pa.protocol, base_url=pa.base_url, api_key=pa.api_key,
            model=getattr(pa, "model", ""),
            thinking=getattr(pa, "thinking", None),
            mcfg={"max_output_tokens": getattr(pa, "max_output_tokens", None),
                  "sampling": getattr(pa, "sampling", None)},
            append_suffix=getattr(pa, "append_suffix", True),
            headers=getattr(pa, "headers", None),
            headers_render=render, headers_render_child=factory,
            request_extensions=getattr(pa, "request_extensions", None),
            request_extensions_render=render,
            prompt_cache=getattr(pa, "prompt_cache", None))

    def _build_override_llm(self, llm: Any, *, protocol: str, base_url: str,
                            api_key: str, model: str, thinking: Any,
                            mcfg: dict, append_suffix: bool,
                            headers: dict | None,
                            headers_render: Any = None,
                            headers_render_child: Any = None,
                            request_extensions: dict | None = None,
                            request_extensions_render: Any = None,
                            prompt_cache: dict | None = None):
        """覆盖路径 LLM 构建单点（P4 2026-09-16——可读性抽取）。

        单源不变：仍经 `providers.build_llm_client`（R1 构造单源）；
        连接细节（timeout/max_retries）继承当前 llm 的权威存储
        （read_timeout/max_retries——2026-09-13 单源不变量；目标模型配置
        决定 max_output_tokens/sampling/thinking——2026-08-19 修复语义）。
        """
        return _providers.build_llm_client(
            protocol=protocol, base_url=base_url, api_key=api_key, model=model,
            thinking=thinking,
            max_output_tokens=mcfg.get("max_output_tokens"),
            sampling=mcfg.get("sampling"),
            append_suffix=append_suffix,
            headers=headers,
            headers_render=headers_render,
            headers_render_child=headers_render_child,
            request_extensions=request_extensions,
            request_extensions_render=request_extensions_render,
            prompt_cache=prompt_cache,
            timeout=getattr(llm, "read_timeout", DEFAULT_TIMEOUT_S),
            max_retries=getattr(llm, "max_retries", DEFAULT_MAX_RETRIES),
        )

    def _effort_thinking(self, pa: Any, effort: str | None,
                         mcfg: dict | None = None) -> Any:
        """思考配置（2026-08-19 修复——目标模型配置为基准）：
        - 覆盖路径（mcfg 提供）：目标模型 thinking 开关/默认档位——effort
          参数显式覆盖档位；非思考模型（thinking=false）→ None（不传）
        - 继承路径（mcfg 空）：父 adapter 的 thinking 原样（现状行为）"""
        if mcfg is None:
            return getattr(pa, "thinking", None) if pa else None
        from deeparche.llm.adapter import ThinkingConfig
        if not bool(mcfg.get("thinking", True)):
            return None  # 目标模型非思考——不构造思考配置
        if effort is None:
            effort = mcfg.get("thinking_effort") or "high"
        return ThinkingConfig(enabled=True, effort=effort)
