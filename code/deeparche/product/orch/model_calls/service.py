"""
SystemModelCallService —— 通道 C 唯一入口（批 S1 2026-09-23）。

定位：**产品替系统问模型**（审批决策 / 命名 / 摘要…）——单次、无状态、
输出契约按 Spec（`output_mode`：`json` 默认 / `text`）、独立成本行。
`json` 模式非法输出 → Spec fallback；`text` 模式直接消费文本，**不**解析
JSON、不做 JSON fallback。**不是工具**：不进 ToolRegistry / `list_schemas`
（模型不可见；守卫有测试）；主模型不得「调用 reviewer 工具」。

配置（S0 §配置可发现性）：

    真源：`[model_calls.<name>]`（deeparche.toml 域——产品配置）
    旧别名：`[approval.reviewer]`（permissions.toml）已删除（0.45.9）——
    出现即 SpecError（含迁移路径 `[model_calls.reviewer]`；不双读/不静默忽略）

    [model_calls.reviewer]
    enabled = true                 # 默认 false（不介入）
    provider = "deepseek"          # 缺省 = 当前会话供应商（与 model 成对）
    model = "deepseek-flash"       # 缺省 = 当前会话模型（与 provider 成对）
    api_key = "${DEEPSEEK_API_KEY}"   # 缺省 = 该供应商 api_key
    fallback = ["mimo"]            # 备用**供应商** id 列表（旧语义保留——注意
                                   #   与 Spec.fallback（失败返回值）同名不同域）
    prompt_system / prompt_system_file   # system 层覆盖（二选一；静态策略/契约，
                                         #   禁止数据占位符）
    prompt_user / prompt_user_file       # user 层覆盖（二选一；占位符 = input_map 键）
    no_response_timeout_s = 180 / max_tokens = 256
    # no_response_timeout_s = 供应商无响应/挂起 **inactivity** 秒
    #   （每收到任意 token/数据块重置；不累计总时长；默认 180）

错误信息一律含**完整键路径**（如 `model_calls.reviewer.provider`）+ 示例文件名
（`deeparche.example.toml`）——可发现性硬要求。

成本：`cost_policy=independent_line`（默认）——`cost_lines()` 独立记账，
**不并入**主会话成本串。
"""

from __future__ import annotations

import os
import re
import string
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deeparche.core.context import (
    BackgroundOperationToken,
    SessionMutationBusy,
    SessionWriteFenced,
)
from deeparche.orch.providers import (
    api_key_env_name,
    api_key_hint,
    resolve_api_key,
)
from deeparche.orch.session_lock import SessionLeaseLost
from deeparche.product.orch.model_calls.parsers import (
    fallback_value,
    parse_json_output,
)
from deeparche.product.orch.model_calls.spec import (
    DATA_PLACEHOLDER_NAMES,
    ModelCallSpec,
    SpecError,
    default_specs,
)

#: 供应商无响应/连接挂起 inactivity 单源（0.44.4 CMP-2B）。
#: 摘要 / 标题 / 审批 reviewer 统一同一语义；不是总 wall-clock。
from deeparche.core.compaction import (  # noqa: E402
    DEFAULT_NO_RESPONSE_TIMEOUT_S,
    collect_stream,
    summary_output_budget,
)

#: system 模板的数据占位符扫描（**不通** `string.Formatter`——system 不执行
#: `.format()`，JSON/代码/文档花括号及未知静态 `{foo}` 都是合法静态文本）。
#: 只识别已知数据占位符：`{tool}`、`{ tool }`、`{tool.x}`、`{turns:>10}` 等；
#: 未配对/未知花括号不命中（按静态文本接受）。
_DATA_PLACEHOLDER_RE = re.compile(
    r"\{\s*(" + "|".join(sorted(DATA_PLACEHOLDER_NAMES))
    + r")(?:\s*[.:!\[]|\s*\})"
)


@dataclass
class InvokeResult:
    """一次通道 C 调用的结果（`invoke()` 只返回 value——诊断用本结构）。"""

    name: str
    value: Any
    ok: bool = False                  # 是否模型真实返回且解析成功
    fallback_used: bool = False       # 走了 Spec.fallback（失败路径）
    provider: str = ""
    model: str = ""
    usage: Any = None
    error: str = ""                   # 失败原因（可见——不回显密钥）
    #: 本次流式调用的完成原因（PLAN-000428 C3：text 输出必须能识别截断）。
    finish_reason: str = ""
    #: 流中出现的工具调用（text 契约不接受；摘要输出验证用）。
    tool_calls: Any = None


@dataclass
class _SpecRuntime:
    """一个 Spec 的装配结果（惰性——首次 invoke 时构建）。"""

    targets: list = field(default_factory=list)
    unavailable: str = ""
    no_response_timeout_s: float = DEFAULT_NO_RESPONSE_TIMEOUT_S


class SystemModelCallService:
    """通道 C 服务（**单源**——所有系统侧模型调用经此）。

    Args:
        work_dir: 工作目录（配置链基准）
        specs: 覆盖内置 Spec 表（测试/派生用）
        include_user: 是否读用户级配置（默认 True——与权限链同语义）
        fallback_provider: 未配 provider 时继承的**当前会话供应商**——可传
            `str`（装配期定值）或 `Callable[[], str]`（**live 取值**：会话内
            切供应商后自动跟随）。两态在 `fallback_id()` 统一解析。
    """

    def __init__(self, work_dir: str, *, specs: dict | None = None,
                 include_user: bool = True,
                 overrides: dict | None = None,
                 fallback_provider: Any = "",
                 fallback_model: Any = "",
                 session_id: Any = "",
                 event_context: Any = None,
                 config_override: dict | None = None) -> None:
        self.work_dir = str(work_dir)
        # 智能体级 effective `[model_calls]`（D25 修正：调用方已按 section
        # 合并；None = 回退读磁盘全局节）。运行期 /agent 切换经
        # `set_config_override` 更新。
        self._config_override: dict | None = (
            dict(config_override) if config_override is not None else None)
        self._include_user = bool(include_user)
        # 会话 id（2026-10-21 affinity）：定值或 live Callable；用于计算
        # 本次系统调用的 affinity_key（conversation / task）。
        self._session_id = session_id
        # M1.1：side call 的 sys_request/sys_model_result 事件上下文
        # （定值或 live Callable；None = 未接入——仍可调用但无事件事实）
        self._event_context = event_context
        self._step = 0
        # **未配 provider 的 Spec → 继承当前会话供应商**（用户 2026-09-30 语义）：
        # 这是**最弱层**——`[model_calls.<name>].provider` 显式配置优先
        # （该键的用途 = "指定别的运营商"）。与 assembly 的装配期注入同规则，
        # 但集中在服务层，避免多处各写一套（路径单一/语义一致）。
        #
        # 允许**可调用**（2026-10-03 T7 修复）：CLI/服务面的会话供应商可在运行期
        # 变化（`/provider` 会话零重建）——定值会让"继承"在切换后失效；传 lambda
        # 即跟随 live 取值。取值为空/异常一律视为"无会话供应商"（该 Spec 不可用
        # ⇒ fail-visible 由 validate/invoke 报错，不静默换目标）。
        self._fallback_provider = fallback_provider
        # **未配 model 的 Spec → 继承当前会话模型**（2026-10-16 用户裁定：
        # "如果调用的是默认对话模型…对话状态模型配置就是加载 llm 的配置"）。
        # 与 `fallback_provider` 同规则：定值或 live `Callable`（`/model` 可
        # 运行期切换 ⇒ 传 lambda 才跟随）。**模型名与供应商必须成对继承**——
        # 只继承供应商会让"会话在 A 模型上、系统调用跑 A 的 default_model"。
        self._fallback_model = fallback_model
        # 注入覆盖（测试/派生——**最后合并**；正常路径不传）
        self._overrides: dict = dict(overrides or {})
        self._specs: dict[str, ModelCallSpec] = dict(specs or default_specs())
        self._warned: set[tuple[str, str]] = set()
        # 独立成本行（cost_policy=independent_line——不并入主会话）
        self._cost_lines: dict[str, dict] = {}
        self._cost_lock = __import__("threading").Lock()

    # ------------------------------------------------------------------
    # Spec / 配置
    # ------------------------------------------------------------------

    def fallback_id(self) -> str:
        """**继承供应商 id**（最弱层）——支持定值与 live 取值两种形态。

        `fallback_provider` 传 `Callable[[], str]` 时**每次调用重新取值**
        （装配期定值则恒返回它）；取值抛错/返回空 ⇒ `""`（= 无可继承会话供应商，
        该 Spec 不可用——由 `validate` / `invoke` 可见报错）。
        """
        return self._inherit(self._fallback_provider)

    def fallback_model_id(self) -> str:
        """**继承模型名**（最弱层）——与 `fallback_id` 同规则（定值 / live Callable）。"""
        return self._inherit(self._fallback_model)

    @staticmethod
    def _inherit(raw: Any) -> str:
        """继承值取值（定值或 live `Callable`）——`fallback_provider/model` 共用单源。"""
        if callable(raw):
            try:
                raw = raw()
            except Exception:                 # noqa: BLE001 —— 取值失败=无继承源
                raw = ""
        return str(raw or "").strip()

    def _session_key(self) -> str:
        """当前会话 id（定值/live Callable；空 = 无主会话上下文）。"""
        raw = self._session_id
        if callable(raw):
            try:
                raw = raw()
            except Exception:                 # noqa: BLE001
                raw = ""
        return str(raw or "").strip()

    def _affinity_key(self, spec: ModelCallSpec, prefix_shared: bool) -> str:
        """按**实际请求前缀**计算 affinity key（不按任务名硬编码）。

        - 共享主前缀（summarize 注入式）→ 主会话 id；
        - 独立 prompt（title/reviewer/未注入 summarize）→
          `f"{session_id}:{spec.name}"`（稳定隔离桶）；
        - 无 session id → spec.name（仍不落主桶）。
        """
        sid = self._session_key()
        if prefix_shared:
            return sid
        return f"{sid}:{spec.name}" if sid else spec.name

    def spec(self, name: str) -> ModelCallSpec:
        """取 Spec（未知 → SpecError——错误含可用名与配置键路径）。"""
        spec = self._specs.get(str(name or "").strip())
        if spec is None:
            raise SpecError(
                f"未知 SystemModelCall Spec: {name!r}——可用: "
                f"{sorted(self._specs)}（配置节 [model_calls.<name>]）")
        return spec

    def set_config_override(self, model_calls: dict | None) -> None:
        """设置/清除智能体级 effective `[model_calls]`（None = 读磁盘全局节）。

        调用方负责先与全局基线做 section 级合并；本服务只消费 full effective 表。
        """
        self._config_override = (dict(model_calls)
                                 if model_calls is not None else None)

    def call_config(self, name: str) -> dict:
        """合并配置（唯一真源 `[model_calls.<name>]` + overrides）。

        智能体级 effective 覆盖（`config_override` 非 None）时不读磁盘的
        `[model_calls]`——section 合并已在调用方完成（缺失 section 不单独
        回读磁盘）。
        """
        spec = self.spec(name)
        if self._config_override is not None:
            product_cfg = {"model_calls": self._config_override}
        else:
            from deeparche.product.orch.config import load_config
            product_cfg = load_config(self.work_dir)
        section = product_cfg.get("model_calls") or {}
        if not isinstance(section, dict):
            raise SpecError(
                "model_calls 必须是配置节（[model_calls.<name>]）——见 "
                "deeparche.example.toml")
        primary = section.get(spec.name) or {}
        if not isinstance(primary, dict):
            raise SpecError(
                f"model_calls.{spec.name} 必须是配置节——见 "
                f"deeparche.example.toml")
        if spec.name == "reviewer":
            # 旧别名检测（0.45.9）：[approval.reviewer] 已删除——fail-visible，
            # 不双读/不合并（配置是安全边界：静默忽略会让用户误以为 reviewer
            # 已启用，实际走 ask/默认路径）。
            from deeparche.orch.approval import load_permission_config
            from deeparche.product.orch.approval import permission_sources
            perm = load_permission_config(
                permission_sources(self.work_dir,
                                   include_user=self._include_user))
            if "reviewer" in (perm.get("approval") or {}):
                raise SpecError(
                    "[approval.reviewer]（permissions.toml）已删除——"
                    "请迁移到 [model_calls.reviewer]（deeparche.toml）")
        merged = {**primary, **(self._overrides.get(spec.name) or {})}
        # 旧 prompt 键已删除（DEC-000153/PLAN-000480，0 兼容）：不 alias、不双读、
        # 不自动迁移——出现即装配期 fail-visible，并给出新键。
        for old, new in (("prompt", "prompt_user"),
                         ("prompt_file", "prompt_user_file")):
            if old in merged:
                raise SpecError(
                    f"model_calls.{spec.name}.{old} 已删除（0 兼容）——请改用 "
                    f"model_calls.{spec.name}.{new}；system/user 分层键："
                    f"prompt_system / prompt_user / prompt_system_file / "
                    f"prompt_user_file（见 deeparche.example.toml）")
        return merged

    def _warn_once(self, spec_name: str, key: str, message: str) -> None:
        token = (spec_name, key)
        if token in self._warned:
            return
        self._warned.add(token)
        warnings.warn(message, RuntimeWarning, stacklevel=3)

    def is_enabled(self, name: str) -> bool:
        """Spec 是否启用（`enabled`；缺省 = Spec.enabled_default——title 默认开）。"""
        spec = self.spec(name)
        return bool(self.call_config(name).get("enabled", spec.enabled_default))

    # ------------------------------------------------------------------
    # 调用
    # ------------------------------------------------------------------

    def invoke(self, name: str, *,
               background_token: BackgroundOperationToken | None = None,
               **fields: Any) -> Any:
        """通道 C 调用（json 模式返回解析后的 JSON；text 模式返回文本）。

        失败 → Spec.fallback 保守返回。
        `background_token`（PLAN-000455 T2）：仅生命周期可能超出回合的
        后台派生 sidecall（auto-title）传入；主回合/同步 sidecall 不传。
        """
        return self.invoke_detailed(name, background_token=background_token,
                                    **fields).value

    def invoke_detailed(self, name: str, *, session: dict | None = None,
                        background_token: BackgroundOperationToken | None = None,
                        **fields: Any) -> InvokeResult:
        """同 `invoke`——附带诊断（ok/fallback/provider/usage/error）。

        `session`（D1 2026-10-16）：**会话真前缀**——仅 `session_prefixed`
        的 Spec 使用。提供时请求 = `session["messages"]`（逐字节不变）
        + 本 Spec 的 user 层（追加为最后一条 user）+ `session["tools"]`
        ⇒ 折叠内容落在**已缓存前缀**里（修 B1 的隔离请求零命中）。

        prompt 分层（DEC-000153/PLAN-000480）：隔离请求构造为
        `[system?, user]`——system = Spec 内置 `prompt_system`（配置
        `prompt_system` / `prompt_system_file` 可覆盖；禁止数据占位符），
        user = `prompt_user` 模板按 `input_map` 渲染（配置
        `prompt_user` / `prompt_user_file` 可覆盖）。两层都不配置 = 内置
        system + user；未配置的层各自用内置默认，不互相推断。

        `background_token`（PLAN-000455 T2）：sidecall 的 sys_request /
        sys_model_result 携带同一 token；fence 使其失效时 title 按 D2
        丢弃（不发送/不写结果事件/不重试），其它 Spec fail-visible。
        """
        spec = self.spec(name)
        cfg = self.call_config(name)
        fallback = fallback_value(spec)

        def _fail(reason: str) -> InvokeResult:
            warnings.warn(f"[model_calls.{spec.name}] {reason}——按 Spec "
                          f"fallback（{spec.kind}）", RuntimeWarning, stacklevel=3)
            return InvokeResult(name=spec.name, value=fallback, ok=False,
                                fallback_used=True, error=reason)

        # D1：注入式（有会话前缀）只追加 user 层；隔离式回退可用
        # `prompt_isolated`（含 {turns} 的完整 user 模板）。
        # 2026-10-21：affinity 必须按**实际** `_inject` 决定，故先判定再建
        # 客户端——否则 summarize 无前缀回退时会被错绑到主会话。
        _inject = bool(spec.session_prefixed and session
                       and session.get("messages"))
        affinity_key = self._affinity_key(spec, _inject)

        try:
            system_text, user_text = self._render_layers(
                spec, cfg, fields, isolated=not _inject)
        except SpecError as exc:
            return _fail(str(exc))
        input_text = (f"{system_text}\n\n{user_text}" if system_text
                      else user_text)
        # 传输层重试（PLAN-000428 C1）：仅 `retry_transport=True` 的 Spec 把
        # 有效 `max_retries` 下发给本次流式请求。既有调用（title/reviewer）
        # 保持"带 inactivity timeout ⇒ SDK 请求级重试 0"的原语义。
        # `_build_clients` 已校验过同一配置，这里复用同一解析函数取值。
        _retry_override = (
            self._resolve_limits(spec, cfg)[2] if spec.retry_transport else None)
        # PLAN-000428 C3：text 输出（摘要）的输出预算按**实际输入**与
        # 目标模型 context_window 推导（core 单源，product 不自算 token）；
        # json 契约不改变。
        runtime = self._runtime_for(
            spec, cfg, affinity_key=affinity_key, input_text=input_text)
        if runtime.unavailable:
            return _fail(runtime.unavailable)
        if _inject:
            # D1：注入式——复用会话真前缀（**不得**把历史渲染成单块文本）；
            # 会话前缀本身已是 system，本 Spec 只追加 user 层。
            messages = list(session["messages"]) + [
                {"role": "user", "content": user_text}]
            tools = session.get("tools") or None
        else:
            # 无会话前缀 ⇒ **回退隔离式**（不 `_fail`）：`session_prefixed`
            # 是**声明偏好**而非硬要求——取不到前缀时宁可多花缓存钱，
            # 也不能丢摘要（压缩失败会退化成机械折叠，信息质量骤降）。
            if spec.session_prefixed:
                self._warn_once(spec.name, "no-session",
                                f"[model_calls.{spec.name}] 未提供会话前缀"
                                "——回退隔离式请求（前缀缓存不命中）")
            # DEC-000153/PLAN-000480：统一 [system?, user] 分层——
            # system = 身份/策略/输出契约（静态，无数据占位符）；
            # user = 数据模板渲染。未配置的层各自使用 Spec 内置默认。
            messages: list[dict] = []
            if system_text:
                messages.append(
                    {"role": "system", "content": system_text})
            messages.append({"role": "user", "content": user_text})
            # 隔离请求**不暴露任何工具**（PLAN-000428 C1）：显式 `[]` 与
            # `None` 在协议层等价（`if tools:`），但 `[]` 让"无工具"成为
            # 可断言契约（摘要器不得看到主会话工具面）。
            tools = []

        last_error = ""
        for target, llm in runtime.targets:
            ctx = (self._event_context() if callable(self._event_context)
                   else self._event_context)
            req = None
            if ctx is not None:
                try:
                    req = ctx.append_request_intent(
                        messages, tools, model=str(target.get("model") or ""),
                        step_index=self._step,
                        generation={
                            "provider": str(target.get("id") or ""),
                            "spec": spec.name,
                            "max_tokens": getattr(spec, "max_tokens", None),
                        },
                        background_token=background_token)
                except SessionLeaseLost as exc:
                    # title 是 best-effort 派生：旧会话 lease 已释放时连请求事实
                    # 都无法落盘 ⇒ 静默跳过（保留旧 title/名，不跨会话写）。
                    if spec.name == "title":
                        return InvokeResult(
                            name=spec.name, value=fallback, ok=False,
                            fallback_used=True,
                            error=f"旧写者跳过: {exc}")
                    return _fail(f"请求意图落盘失败，已中止发送: {exc}")
                except (SessionWriteFenced, SessionMutationBusy) as exc:
                    # PLAN-000455 T2 D2：后台 token 已失效（fence 推进了
                    # generation / Context 已替换）⇒ title 丢弃：不发送、
                    # 不记成本、不重试；主回合不受影响。
                    if spec.name == "title":
                        return InvokeResult(
                            name=spec.name, value=fallback, ok=False,
                            fallback_used=True,
                            error=f"会话已变更，丢弃后台 sidecall: {exc}")
                    return _fail(f"请求意图落盘失败，已中止发送: {exc}")
                except Exception as exc:  # noqa: BLE001
                    return _fail(f"请求意图落盘失败，已中止发送: {exc}")
            self._step += 1
            try:
                # 0.44.4 CMP-2B：侧调用统一走流式 + inactivity 门槛
                # （每收到任意 token/数据块重置；传输层同值 read timeout）。
                # 无 detached future：异常在调用线程传播，finally 关闭流。
                # C1：`_retry_override` 仅 summarize 有值——无输出/网络失败
                # 由传输层按 Spec.max_retries 重试；其余 Spec 不传此参数，
                # 保持既有"timeout ⇒ 0 重试"语义。
                _stream_kwargs: dict[str, Any] = {
                    "no_response_timeout_s": runtime.no_response_timeout_s}
                if _retry_override is not None:
                    _stream_kwargs["max_retries"] = _retry_override
                if spec.output_mode == "text":
                    # C3：未知 adapter 事件不静默吞掉（摘要 text 契约）。
                    _stream_kwargs["strict_events"] = True
                _unknown_types: list[str] = []
                text, _calls, usage, _reasoning, _finish = collect_stream(
                    llm.stream(messages, tools=tools, **_stream_kwargs),
                    reject_unknown_types=(spec.output_mode == "text"),
                    unknown_types=(_unknown_types
                                   if spec.output_mode == "text" else None))
            except Exception as exc:  # noqa: BLE001 —— 失败可见 + 保守返回
                last_error = f"{target['id']}: {type(exc).__name__}: {exc}"
                warnings.warn(f"[model_calls.{spec.name}] 调用失败（{last_error}）",
                              RuntimeWarning, stacklevel=3)
                continue
            _cost_line = self._record_cost(spec, usage)
            if ctx is not None and req is not None:
                try:
                    ctx.append_model_result(
                        request_id=str(req.get("call_id") or ""),
                        name=spec.name, model=str(target.get("model") or ""),
                        provider=str(target.get("id") or ""), usage=usage,
                        cost_line=_cost_line,
                        background_token=background_token)
                except SessionLeaseLost as exc:
                    # F3（PLAN-000422 T3）：title / 辅助模型结果是 best-effort
                    # 派生——旧会话收口/切换后 lease 已释放 ⇒ 不写旧 journal、
                    # 不 RuntimeWarning。title 直接按 Spec fallback 跳过（保留
                    # 旧 title/名；绝不跨会话写）；其他 Spec 的结果仍可消费，
                    # 仅结果事实事件跳过。critical 命令审计不走本分支。
                    if spec.name == "title":
                        return InvokeResult(
                            name=spec.name, value=fallback, ok=False,
                            fallback_used=True, provider=target["id"],
                            model=target["model"], usage=usage,
                            error=f"旧写者跳过: {exc}")
                except (SessionWriteFenced, SessionMutationBusy) as exc:
                    # PLAN-000455 T2 D2：sidecall 期间会话结构操作已推进
                    # generation ⇒ title 结果事实不写旧 timeline，按 Spec
                    # fallback 丢弃（不重试、不 queue）；其它 Spec 仅跳过
                    # 结果事件并可见告警（不写第二路径）。
                    if spec.name == "title":
                        return InvokeResult(
                            name=spec.name, value=fallback, ok=False,
                            fallback_used=True, provider=target["id"],
                            model=target["model"], usage=usage,
                            error=f"会话已变更，丢弃后台 sidecall: {exc}")
                    warnings.warn(
                        f"[model_calls.{spec.name}] 结果事件被会话栅栏拒绝"
                        f"（已跳过结果事实）: {exc}",
                        RuntimeWarning, stacklevel=3)
                except Exception as exc:  # noqa: BLE001
                    warnings.warn(
                        f"[model_calls.{spec.name}] 结果事件落盘失败: {exc}",
                        RuntimeWarning, stacklevel=3)
            # 输出契约（`output_mode`）：
            # - text：直接返回文本（压缩摘要）。不 parse JSON、不做 JSON
            #   fallback、不做语义重试——空/纯空白即语义失败，返回 fallback
            #   并立即结束（不会向同一目标再发一次请求）。
            # - json：既有契约（title/reviewer 不改变）。
            if spec.output_mode == "text":
                value = text.strip()
                if not value:
                    return _fail(
                        f"输出为空（text 契约；{target['id']}）")
                # PLAN-000428 C3：toolCall/未知流内容不属于 text 摘要契约；
                # 截断/过滤不冒充完整输出（不截断、不切换备用目标——语义失败）。
                if _unknown_types:
                    return _fail(
                        "输出包含未知流事件类型 "
                        f"{_unknown_types!r}（text 契约不接受；"
                        f"{target['id']}）")
                if _calls:
                    return _fail(
                        f"输出包含 toolCall（text 契约不接受；{target['id']}）")
                reason = str(_finish or "").strip().lower()
                # PLAN-000478 C1：length/max_tokens 是正常长度终止
                # （DEC-000150）——结构质量由 core 的 exact/soft 分类决定；
                # content_filter/toolCall 仍是 text 契约的 hard invalid。
                if reason in ("content_filter", "tool_calls", "tool_use"):
                    return _fail(
                        f"输出未完整结束（finish_reason={reason!r}；"
                        f"{target['id']}）——不截断冒充成功")
                self._audit(spec, cfg, fields, value, target["id"])
                return InvokeResult(name=spec.name, value=value, ok=True,
                                    provider=target["id"],
                                    model=target["model"], usage=usage,
                                    finish_reason=str(_finish or ""),
                                    tool_calls=_calls)
            parsed = parse_json_output(spec, text)
            if parsed is None:
                return _fail(
                    f"输出不符合 JSON 契约（{target['id']}；原文片段: "
                    f"{text[:60]!r}）")
            self._audit(spec, cfg, fields, parsed, target["id"])
            return InvokeResult(name=spec.name, value=parsed, ok=True,
                                provider=target["id"], model=target["model"],
                                usage=usage,
                                finish_reason=str(_finish or ""),
                                tool_calls=_calls)
        return _fail(f"全部目标失败（{last_error or '无可用目标'}）")

    # ------------------------------------------------------------------
    # 装配（惰性——fail-visible）
    # ------------------------------------------------------------------

    def effective_provider(self, name: str) -> str:
        """该 Spec **实际会使用**的供应商 id（"" = 未解析）。

        解析链（与 `_resolve_targets` 同一顺序，**单一规则**）：
        `[model_calls.<name>].provider` → Spec 默认 → **当前会话供应商**（fallback）。
        展示面/测试用（不建客户端、不碰网络）。
        """
        spec = self._specs.get(name)
        if spec is None:
            return ""
        cfg = self.call_config(name) or {}
        return str(cfg.get("provider") or spec.provider
                   or self.fallback_id()).strip()

    def model_limits(self, name: str) -> dict:
        """该 Spec 目标模型的预算配置（`context_window`/`max_output_tokens`）。

        PLAN-000428 C2：摘要输入预算由目标模型上下文决定（不是固定字符
        截断）。本方法只读配置链（不建客户端、不碰网络/凭证）；解析失败
        返回 `{}`——预算推导失败不得阻断摘要调用本身。
        """
        spec = self.spec(name)
        cfg = self.call_config(name)
        try:
            targets = self._resolve_targets(spec, cfg)
        except Exception:  # noqa: BLE001 —— 预算推导是可选诊断
            return {}
        if not targets:
            return {}
        return dict(targets[0].get("mcfg") or {})

    def _runtime_for(self, spec: ModelCallSpec, cfg: dict,
                     *, affinity_key: str = "",
                     input_text: str = "") -> _SpecRuntime:
        """构造本次调用的目标与客户端——**每次重新解析，不缓存**。

        2026-10-20 装配链审计 **F8**：此前按 spec 名缓存 `_SpecRuntime`（`_runtimes`），
        且**全仓无任何失效点**（只在 `__init__` 与首次构建时写）⇒ 首次 `invoke` 之后
        目标模型 / 凭证 / SDK 客户端全部**冻结**：`/model` `/provider` 切模型后，
        通道 C（title / summarize / reviewer）仍打**旧模型**——连 reviewer 的 live
        `fallback_model` getter 都被这层缓存吞掉（`resolve_targets` 只跑一次）。

        为什么直接删缓存（而不是加失效点）：缓存省下的只是「构造 SDK client」这点
        开销（不发网络请求），而通道 C 是**稀疏调用**（标题一次/会话、摘要每次压缩、
        reviewer 仅未命中的 ask）；加失效点则是又一次「手写散点」——每个切换路径都得
        记得调它，正是本族缺陷的根因形态。删除后**自愈**：配置改了，下次调用即跟随。
        """
        runtime = _SpecRuntime()
        try:
            targets = self._resolve_targets(spec, cfg)
        except SpecError as exc:
            runtime.unavailable = str(exc)
            return runtime
        (runtime.targets, runtime.unavailable,
         runtime.no_response_timeout_s) = self._build_clients(
            spec, cfg, targets, affinity_key=affinity_key,
            input_text=input_text)
        return runtime

    def _resolve_targets(self, spec: ModelCallSpec, cfg: dict) -> list[dict]:
        from deeparche.orch.model_config import resolve_model_config
        from deeparche.orch.providers import load_providers
        from deeparche.product.orch.config import load_config
        toml_config = load_config(self.work_dir)
        providers = load_providers(toml_config)
        ids = [str(cfg.get("provider") or spec.provider
                   or self.fallback_id()).strip()]
        if not ids[0]:
            raise SpecError(
                f"model_calls.{spec.name}.provider 未解析：既未在 "
                f"[model_calls.{spec.name}] 显式配置，也没有可继承的当前会话供应商"
                f"（配置节 [providers.<id>] id；示例见 deeparche.example.toml）")
        fb = cfg.get("fallback")
        if fb is not None:
            if (not isinstance(fb, list)
                    or not all(isinstance(x, str) and x.strip() for x in fb)):
                raise SpecError(
                    f"model_calls.{spec.name}.fallback 必须是供应商 id 字符串"
                    f"列表（备用供应商——注意与 Spec.fallback 失败策略同名不同域）")
            ids.extend(x.strip() for x in fb)
        seen: set[str] = set()
        targets: list[dict] = []
        for pid in ids:
            if pid in seen:
                continue
            seen.add(pid)
            p = providers.get(pid)
            if p is None:
                raise SpecError(
                    f"model_calls.{spec.name}.provider 引用未配置供应商: {pid!r}"
                    f"（已配置: {sorted(providers) or '无'}——见 "
                    f"deeparche.example.toml [providers.<id>]）")
            # **模型名解析**（2026-10-16 用户裁定）：显式 > Spec 显式 >
            # **继承当前会话模型**（`fallback_model`——live 取值）> 供应商默认。
            # 此前缺了"继承会话模型"这一层：会话在 A 模型上、系统调用却跑 A 的
            # `default_model`——供应商继承与模型继承**必须成对**才叫"继承会话"。
            model_name = (str(cfg.get("model") or spec.model or "").strip()
                          or self.fallback_model_id()
                          or getattr(p, "default_model", "") or "")
            targets.append({
                "id": pid,
                "spec": p,
                "model": model_name,
                # **目标模型的配置**（思考档位/输出上限/采样）——单源
                # `resolve_model_config`（cli 显式 ← `[models.<名>]` ←
                # `[models."*"]` ← 内置官方表）。2026-10-16：此前完全不解析它
                # ⇒ 通道 C 只能"发明"预算与思考；这正是"瞎搞隐含配置"的来源。
                "mcfg": resolve_model_config(
                    model_name, toml_config, {},
                    model_map=getattr(p, "model_map", None)),
                # 凭证：`spec.api_key` 经统一解析（配置加载出口）**已是终值**，
                # 故取用点直接用 `resolve_api_key`（对已解析值幂等——见其 docstring）；
                # `key_env` 仅留作错误提示（显式写环境变量名的旧用法）。
                "api_key": resolve_api_key(p).strip(),
                "key_env": api_key_env_name(cfg.get("api_key") or "") or api_key_env_name(p.api_key),
            })
        return targets

    def _resolve_limits(self, spec: ModelCallSpec,
                        cfg: dict) -> tuple[float | None, int | None, int]:
        """显式 `no_response_timeout_s` / `max_tokens` / `max_retries` 的校验。

        2026-10-16：语义从"取默认值"改为"取显式值"——**只在显式写了的时候校验**
        （非法值仍 fail-visible，含键路径）。缺省不再是 30/256 这类无背书常量，
        而是由 `_build_clients` 取**目标模型配置**与无响应单源（180s）。

        2026-10-19（用户裁定）：`max_retries` 提配置面——此前硬编码 0（失败即
        fallback）；Spec 默认改 3，配置可显式收紧（`0` = 不重试）。
        """
        timeout = cfg.get("no_response_timeout_s", spec.no_response_timeout_s)
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                    or timeout <= 0:
                raise SpecError(
                    f"model_calls.{spec.name}.no_response_timeout_s 必须是正数"
                    f"（秒）——实际: {timeout!r}")
            timeout = float(timeout)
        max_tokens = cfg.get("max_tokens", spec.max_tokens)
        if max_tokens is not None:
            if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) \
                    or max_tokens <= 0:
                raise SpecError(
                    f"model_calls.{spec.name}.max_tokens 必须是正整数——"
                    f"实际: {max_tokens!r}")
            max_tokens = int(max_tokens)
        max_retries = cfg.get("max_retries", spec.max_retries)
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) \
                or max_retries < 0:
            raise SpecError(
                f"model_calls.{spec.name}.max_retries 必须是非负整数（0 = 不重试）"
                f"——实际: {max_retries!r}")
        return timeout, max_tokens, int(max_retries)

    def _build_clients(self, spec: ModelCallSpec, cfg: dict,
                       targets: list[dict], *,
                       affinity_key: str = "",
                       input_text: str = "") -> tuple[list, str, float]:
        from deeparche.orch.providers import (
            ThinkingConfig, build_llm_client, resolve_headers,
            resolve_request_extensions)
        from deeparche.product.orch.template import (
            RenderContext, make_headers_renderer)
        timeout, max_tokens, max_retries = self._resolve_limits(spec, cfg)
        # 无响应阈值：显式 > 180s 单源（不是总 wall-clock）
        no_response = float(timeout if timeout is not None
                            else DEFAULT_NO_RESPONSE_TIMEOUT_S)
        clients: list = []
        missing: list[str] = []
        budget_error = ""
        for t in targets:
            # 凭证：`spec.api_key` 经统一解析（配置加载出口）**已是终值**——
            # 直接取用，不再经"环境变量名"中介（2026-10-15）。
            key = str(t.get("api_key") or "").strip()
            if not key:
                missing.append(api_key_hint(t.get("api_key"),
                                            where=f"[providers.{t.get('id')}]"))
                continue
            p = t["spec"]
            mcfg = t.get("mcfg") or {}
            # ── 预算与思考：**取自配置真源**（2026-10-16 用户裁定）──────────
            # 与子代理同规则（`orch/subagent_models.py`："目标模型配置决定
            # max_output_tokens/sampling/thinking；连接细节继承当前 llm 权威存储"）。
            # ① 输出上限：显式 `max_tokens` > **目标模型配置** > 不传（端点默认）
            out_limit = (max_tokens if max_tokens is not None
                         else mcfg.get("max_output_tokens"))
            # PLAN-000428 C3：text 输出（摘要）预算 =
            #   min(model_max_output, context_window - estimated_input
            #       - 安全余量)
            # 不设固定 4K、不做生成后截断；上下文放不下即 fail-closed。
            # json 契约（title/reviewer）保持原输出上限语义。
            if spec.output_mode == "text" and input_text:
                out_limit = summary_output_budget(
                    context_window=int(mcfg.get("context_window") or 0),
                    output_cap=out_limit,
                    input_text=input_text)
                if out_limit == 0:
                    budget_error = (
                        "上下文预算不足：输入 + 安全余量 >= context_window"
                        f"（model_calls.{spec.name}）——不截断摘要，fail-closed")
                    continue
            # ② 思考：显式 > Spec 显式 > **目标模型配置**（与对话同源——不再发明）
            think = cfg.get("thinking")
            if think is None:
                think = spec.thinking
            if think is None:
                think = bool(mcfg.get("thinking", True))
            effort = (str(cfg.get("thinking_effort") or "").strip()
                      or spec.thinking_effort
                      or str(mcfg.get("thinking_effort") or "") or None)
            # 2026-10-21 affinity：每个目标用本次请求的 affinity_key 建
            # 独立渲染上下文；headers/request_extensions 共用同一渲染器。
            _ctx = RenderContext(
                session_id=self._session_key(),
                affinity_key=affinity_key,
                provider_id=str(t.get("id") or ""),
                model=str(t.get("model") or ""),
            )
            _render = make_headers_renderer(
                _ctx, where=f"[providers.{t.get('id')}] "
                            "headers/request_extensions")
            clients.append((t, build_llm_client(
                protocol=p.protocol,
                base_url=p.base_url,
                api_key=key,
                model=t["model"],
                thinking=ThinkingConfig(enabled=bool(think), effort=effort),
                max_output_tokens=out_limit,
                sampling=mcfg.get("sampling"),
                append_suffix=p.append_suffix,
                headers=resolve_headers(p, render=_render) or None,
                headers_render=_render,
                request_extensions=(
                    resolve_request_extensions(p, render=_render) or None
                ),
                request_extensions_render=_render,
                prompt_cache=getattr(p, "prompt_cache", None),
                # ③ 无响应阈值：显式 > 180s 单源（inactivity；不是总 wall-clock）
                timeout=no_response,
                max_retries=max_retries,      # 请求级重试；no-response 流会覆盖为 0
            )))
        if not clients:
            if budget_error:
                return [], budget_error, no_response
            return [], (f"缺少凭证（环境变量: {', '.join(missing) or '无目标'}）"
                        f"——见 model_calls.{spec.name}.api_key"), no_response
        if budget_error:
            # 部分目标因预算被跳过（如主目标上下文不足）：可见告警；其余目标
            # 仍可正常调用（不把一处配置问题扩大成全部失败）。
            self._warn_once(spec.name, "output-budget", budget_error)
        return clients, "", no_response

    def validate(self, name: str) -> None:
        """装配期校验（配置非法 → SpecError——fail-visible；**不建连/不读密钥**）。

        调用方（如 ApprovalReviewer.__init__）用于构造期失败可见；运行期仍会
        在首次 invoke 时再校验一次（幂等）。
        """
        spec = self.spec(name)
        cfg = self.call_config(name)
        self._resolve_targets(spec, cfg)          # provider/fallback 校验
        self._resolve_limits(spec, cfg)          # timeout/max_tokens
        self._render_layers(spec, cfg,            # 分层/占位符校验
                            {k: "" for k in spec.input_fields()})

    def _layer_template(self, spec: ModelCallSpec, cfg: dict, *,
                        inline_key: str, file_key: str,
                        default: str) -> str:
        """一层模板的解析（inline/file 二选一；缺省 = 内置默认）。

        每层独立：system 与 user 各自 inline/file 二选一，互不影响。
        """
        inline = cfg.get(inline_key)
        file_rel = cfg.get(file_key)
        if inline and file_rel:
            raise SpecError(
                f"model_calls.{spec.name}.{inline_key} / {file_key} 只能二选一"
                f"（配置节 [model_calls.{spec.name}]）")
        if file_rel:
            path = Path(str(file_rel)).expanduser()
            if not path.is_absolute():
                path = Path(self.work_dir) / path
            try:
                return path.read_text(encoding="utf-8")
            except OSError as exc:
                raise SpecError(
                    f"model_calls.{spec.name}.{file_key} 读取失败: "
                    f"{path}: {exc}")
        if inline:
            return str(inline)              # 用户显式配置恒优先（无论模式）
        return default

    @staticmethod
    def _template_fields(template: str, *, where: str) -> set[str]:
        """**user** 模板占位符集合（花括号不合法 → SpecError，带完整键路径）。

        system 不执行 `.format()`，不走本解析——只由 `_DATA_PLACEHOLDER_RE`
        扫描已知数据占位符（静态 JSON/代码花括号必须合法）。
        """
        try:
            return {fname for _, fname, _, _ in string.Formatter().parse(template)
                    if fname}
        except ValueError as exc:
            raise SpecError(f"{where} 模板花括号不合法: {exc}")

    def _render_layers(self, spec: ModelCallSpec, cfg: dict, fields: dict,
                       *, isolated: bool = False) -> tuple[str, str]:
        """解析 system/user 两层并渲染 user（内部 selector——不对外暴露）。

        存在性规则（DEC-000153/PLAN-000480）：
        - 两层都配置 → 同时替换 system + user；
        - 只配置一层 → 只替换该层，另一层用 Spec 内置默认；
        - 都不配置 → 内置 system + user。

        `system` 只允许静态策略/输出契约——只扫描已知数据占位符
        （`DATA_PLACEHOLDER_NAMES`），不做格式化模板解析；出现即 fail-visible。
        `user` 只允许该 Spec `input_map` 键，且必须包含 `required_user_fields`。
        """
        user_default = (spec.prompt_isolated if isolated and spec.prompt_isolated
                        else spec.prompt_user)
        system_template = self._layer_template(
            spec, cfg, inline_key="prompt_system",
            file_key="prompt_system_file", default=spec.prompt_system)
        user_template = self._layer_template(
            spec, cfg, inline_key="prompt_user",
            file_key="prompt_user_file", default=user_default)
        # system 不执行 .format()：只扫描已知数据占位符。JSON 花括号、未知
        # 静态 `{foo}`、未配对 `{` 都是合法静态文本（不得按 Formatter 解析）。
        bad_system = {
            match.group(1)
            for match in _DATA_PLACEHOLDER_RE.finditer(system_template)}
        if bad_system:
            raise SpecError(
                f"model_calls.{spec.name}.prompt_system 不得包含数据占位符 "
                f"{sorted(bad_system)}——system 只承载静态策略/输出契约；"
                f"数据放 prompt_user（允许: {sorted(spec.input_fields())}）")
        allowed = set(spec.input_fields())
        names = self._template_fields(
            user_template, where=f"model_calls.{spec.name}.prompt_user")
        bad = names - allowed
        if bad:
            raise SpecError(
                f"model_calls.{spec.name}.prompt_user 含未知占位符 {sorted(bad)}"
                f"（允许: {sorted(allowed)}）")
        missing = [name for name in spec.required_user_fields
                   if name not in names]
        if missing:
            raise SpecError(
                f"model_calls.{spec.name}.prompt_user 缺少必需占位符 "
                f"{sorted(missing)}——摘要 user 模板必须包含 {{turns}}"
                f"（见 deeparche.example.toml）")
        return system_template, user_template.format(**spec.map_inputs(fields))

    # ------------------------------------------------------------------
    # 审计 / 成本
    # ------------------------------------------------------------------

    def _audit(self, spec: ModelCallSpec, cfg: dict, fields: dict,
               value: Any, provider_id: str) -> None:
        """审计单点（audited_decision；approver=model_calls.<name>）。"""
        if not spec.audit_source:
            return
        from deeparche.product.orch.approval import audited_decision
        action = str(fields.get("tool") or spec.name)
        decision = str((value or {}).get("decision") or "") if isinstance(
            value, dict) else ""
        if decision and decision in (spec.audit_skip_values or ()):
            return                                # 声明式跳过（如 ask 不落审）
        # T3-P1（2026-10-10）：**落审词表归一**——本 spec（reviewer）的判定词是
        # `allow/deny/ask`（checker 契约词表，`reviewer.decide` 的返回值不可改），
        # 而审计统一契约的枚举是 `{approve,deny,remember,timeout}`。此前直接落
        # `allow` 字面 ⇒ audit.log 里同一件事有两种写法（下游按 decision 过滤会
        # 撞两套词表）。跳过判定仍用**原词**（`audit_skip_values` 是配置面，语义
        # 不变），归一只作用于落审。未知名原样返回（不编造）。
        from deeparche.product.orch.approval_api import normalize_decision
        decision = normalize_decision(decision)
        summary = (f"{spec.audit_source}({provider_id})："
                   f"未命中规则之自动决策")
        try:
            audited_decision(self.work_dir, action, decision,
                             summary=summary,
                             approver=f"model_calls.{spec.name}")
        except Exception:  # noqa: BLE001 —— 审计失败不阻断决策
            pass

    def record_external_usage(self, name: str, usage: Any) -> None:
        """记一次**外部**调用的用量到该 Spec 的独立成本行（**单源**）。

        供**判别型审阅后端**（走 TypeSafe 官方 SDK，不经本服务的 LLM 调用路径）
        复用同一成本行——避免"两条路径各记一份"（路径单一）。未知 name 静默返回
        （成本记账失败不得中断决策）。
        """
        spec = self._specs.get(str(name or "").strip())
        if spec is None:
            return
        self._record_cost(spec, usage)

    def _record_cost(self, spec: ModelCallSpec, usage: Any) -> dict:
        """独立成本行（cost_policy=independent_line——不并入主会话；线程安全）。"""
        with self._cost_lock:
            line = self._cost_lines.setdefault(spec.name, {
                "policy": spec.cost_policy, "calls": 0,
                "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            })
            line["calls"] += 1
            for attr, key in (("input_tokens", "input_tokens"),
                              ("output_tokens", "output_tokens"),
                              ("cache_read_tokens", "cache_read_tokens")):
                try:
                    line[key] += int(getattr(usage, attr, 0) or 0)
                except Exception:  # noqa: BLE001 —— usage 形状异常不影响调用
                    continue
            return dict(line)

    def cost_lines(self) -> dict:
        """各 Spec 的独立成本行（只读快照——展示层可用）。"""
        return {k: dict(v) for k, v in self._cost_lines.items()}
