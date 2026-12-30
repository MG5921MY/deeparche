"""
产品审批接线（S3 2026-09-12——平台闭包评估 + 产品路径约定）。

平台 `deeparche.orch.approval` 只做"给定路径/规则 → 策略闭包"的纯编排；
本模块提供产品的约定部分：
- permissions.toml **跟随配置来源同一工作区**（本地级 ./.deeparche/ 或
  用户级 ~/.deeparche/——2026-10-03 两级来源：只读来源层那一个文件）
- permissions.local.toml 旧设计不存在；不探测、不读取、不提示
- 审计落盘路径（<work_dir>/.deeparche/audit.log）

本模块的 `make_checker/build_rules/log_audit/log_auth` 与旧
orch/approval.py 的公开签名一致（include_user 隔离开关保留——测试用）。
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any, Callable, Sequence

from deeparche.core.permission import Rule
from deeparche.orch.approval import (
    build_rules as _platform_build_rules,
    log_audit as _platform_log_audit,
    log_auth as _platform_log_auth,
    make_checker as _platform_make_checker,
)
from deeparche.product.orch import paths


def permission_paths(work_dir: str | Path, include_user: bool = True) -> list[Path]:
    """permissions.toml 的**诊断候选**路径（低 → 高优先级）——仅展示/诊断。

    加载与写入都只走 `permission_write_target()`（**来源唯一**，见
    `config-authority.md` §S2.2）；本函数不参与加载。展示调用方须标注：
    仅生效配置真源被加载，未生效层（被 local 遮蔽）不加载。

    项目仓库级（`{work_dir}/permissions.toml`）已于 2026-10-03 移除。
    """
    from deeparche.product.orch.config import (
        PERMISSIONS_FILENAME,
        layer_candidates,
    )
    return [directory / PERMISSIONS_FILENAME
            for _layer, _label, directory in
            reversed(layer_candidates(str(work_dir), include_user=include_user))]


def permission_sources(work_dir: str | Path, *,
                       include_user: bool) -> list[Path]:
    """**加载用**的 permissions 路径序列——只有来源层那一个（来源唯一）。

    与写入同址（`permission_write_target`）⇒ "读的就是写的那份"。
    """
    from deeparche.product.orch.config import permission_write_target
    return [permission_write_target(str(work_dir), include_user=include_user)]


def audit_path(work_dir: str | Path) -> Path:
    """审计日志路径（<work_dir>/.deeparche/audit.log）。"""
    return paths.local_path(work_dir, paths.AUDIT_FILENAME)


def _effective_env(work_dir: str | Path, include_user: bool) -> dict[str, str]:
    """有效 env = 当前来源层 `.env` 覆盖 `os.environ`（纯读取）。"""
    from deeparche.product.orch.env import effective_env
    return effective_env(str(work_dir or "."), include_user=include_user)


def tool_confirmation_enabled(work_dir: str | Path, *,
                              include_user: bool = True) -> bool:
    """`[approval].tool_confirmation` 的**唯一读取点**（缺省 False）。

    - 缺省 false：工具权限未命中规则 → allow；显式 deny 仍拒绝；
    - true：未命中规则 → ask；
    - 旧键 `[approval].enabled` 已移除：作为未知键忽略——不读取、不警告、
      不报错、不 alias/双读/映射；
    - 非法值（非布尔）/ `[approval]` 非表 → ValueError（fail-visible）。

    `approval.py` / `approval_modes.py` / `reviewer.py` 共用本函数；
    不得各自解析 permissions.toml。
    """
    from deeparche.orch.approval import load_permission_config
    from deeparche.product.orch.config import PERMISSION_FIELD_TYPES
    cfg = load_permission_config(
        permission_sources(str(work_dir or "."), include_user=include_user),
        env=_effective_env(work_dir, include_user),
        typed=PERMISSION_FIELD_TYPES)
    approval_cfg = cfg.get("approval") or {}
    if not isinstance(approval_cfg, dict):
        raise ValueError("[权限] [approval] 必须是表（table）")
    raw = approval_cfg.get("tool_confirmation", False)
    if not isinstance(raw, bool):
        raise ValueError(
            "[权限] [approval].tool_confirmation 期望 true/false，"
            f"实际 {raw!r}")
    return raw


def command_confirmation_enabled(work_dir: str | Path, *,
                                 include_user: bool = True) -> bool:
    """`[approval].command_confirmation` 的**唯一读取点**（缺省 True）。

    - 缺省 true：命令确认照常（`CommandContext.confirm` → 展示实现）；
    - false：命令确认全局关闭——`CommandContext.confirm` 直接放行，
      不调用展示实现、不发布审批总线、不等待（TTY / 非 TTY / `--exec` /
      `--task` / 服务面 / 渠道一致）；
    - 非法值（非布尔）/ `[approval]` 非表 → **可见告警**并保持 true
      （配置写错不得静默关闭命令确认）；
    - 只控制命令确认；工具权限审批仍按 `[approval].tool_confirmation`。

    `actions/base.py::CommandContext.confirm` 是唯一门禁调用点；渠道只提供
    展示实现，不得各自读取本配置。
    """
    from deeparche.orch.approval import load_permission_config
    from deeparche.product.orch.config import PERMISSION_FIELD_TYPES
    cfg = load_permission_config(
        permission_sources(str(work_dir or "."), include_user=include_user),
        env=_effective_env(work_dir, include_user),
        typed=PERMISSION_FIELD_TYPES)
    approval_cfg = cfg.get("approval") or {}
    if not isinstance(approval_cfg, dict):
        warnings.warn(
            "[权限] [approval] 必须是表（table）——命令确认按默认 true 处理",
            RuntimeWarning, stacklevel=2)
        return True
    raw = approval_cfg.get("command_confirmation", True)
    if not isinstance(raw, bool):
        warnings.warn(
            "[权限] [approval].command_confirmation 期望 true/false，"
            f"实际 {raw!r}——按默认 true 处理（命令确认保持开启）",
            RuntimeWarning, stacklevel=2)
        return True
    return raw


def build_rules(work_dir: str, *,
                require_approval: bool | None = None,
                extra_rules: list[Rule] | None = None,
                include_user: bool = True) -> dict:
    """构建规则集（产品约定路径注入平台 build_rules）。

    Args:
        work_dir: 工作目录（来源层基准——`resolve_config_source`）
        include_user: 是否加载用户级（默认 True——生产语义全局兜底；
            False = 测试/沙箱隔离——不受本机用户配置影响）
    """
    from deeparche.product.orch.config import PERMISSION_FIELD_TYPES
    need = (require_approval if require_approval is not None
            else tool_confirmation_enabled(work_dir, include_user=include_user))
    return _platform_build_rules(
        work_dir, require_approval=need,
        extra_rules=extra_rules,
        permission_paths=permission_sources(work_dir, include_user=include_user),
        env=_effective_env(work_dir, include_user),
        typed=PERMISSION_FIELD_TYPES)


def make_checker(work_dir: str, *,
                 require_approval: bool | None = None,
                 extra_rules: list[Rule] | None = None,
                 include_user: bool = True,
                 provider_getter: Callable[[], str] | None = None,
                 model_getter: Callable[[], str] | None = None,
                 tool_getter: Callable[[str], Any] | None = None,
                 effective_mode: str | None = None,
                 model_calls_service: Any = None) -> Callable:
    """策略闭包（产品约定路径——注入 loop.safety_checker）。

    checker(tool_name, resources) -> (decision: "allow"|"deny"|"ask", reason)
    决策语义见平台 orch.approval.make_checker。

    **reviewer（批2 2026-09-21）**：`[model_calls.reviewer].enabled=true` 时在
    "未命中 rules 的 ask" 之外包一层 reviewer 决策器——deny/allow 永不进入
    （仅 ask 结果转交）；reviewer 不可用/失败 → 原样 ask。见
    `product/orch/reviewer.py`。

    Args:
        provider_getter: **当前会话供应商**的 live 取值（未配 provider 的
            reviewer 继承它——与通道 C 服务层**同一规则**）。2026-10-03 T7 修复：
            此前本函数构造 reviewer 时**漏传**继承源 ⇒ 配了 reviewer 模式又没写
            `provider` 时，**装配期直接 SpecError**（"落盘成功却不可用"的根因）。
            `None` = 无可继承源（仅显式 `provider` 可用）。
        model_getter: **当前会话模型**的 live 取值——与 `provider_getter` **成对**
            （2026-10-16 裁定「供应商继承与模型继承必须成对才叫继承会话」；
            2026-10-19 补齐 reviewer 路径）。`None` = 不继承（落供应商
            `default_model`——旧行为）。
        tool_getter: `工具名 -> ToolDef`（决策时取风险元数据给 reviewer——只读/
            写本地/网络/执行代码 + 风险等级）。`None` = 风险未知（模型只能凭工具名
            判断——用户实测会把只读的 `file_read ..` 也拒掉）。
        model_calls_service: **当前作用域**的通道 C 服务（0.50.0 Phase 2
            closeout）。传入时 reviewer 的 enabled/配置/invoke/fallback 全部走
             它——agent 提供 `[model_calls]` section 覆盖即在此生效，`/agent` 切换经
            `set_config_override` 自动跟随（同一实例，不新建第二服务）。
            不传 = 旧行为（reviewer 自建服务，读磁盘全局节）。也可传零参
            **callable**（子代理装配器先建 checker、后建 child 服务：决策时取）。
    """
    # 信任工作区根（2026-10-02 统一信任清单——D5 定稿：roots 键废除，
    # fs:** 展开根 = work_dir ∪ [workspace] 登记条目——信任与展开同集，
    # 一个概念一份清单；平台侧经显式参数注入（平台零产品约定））
    from deeparche.product.orch.workspaces import entries_for
    roots = [str(work_dir)] + [e.path for e in
                               entries_for(str(work_dir), include_user=include_user)]
    # 命令面 parser 只做资源展开；规则仍是同一 [permissions].rules。
    from deeparche.builtin.command_surface import evaluate_command_surface
    from deeparche.core.environment import detect_shell_name
    from deeparche.core.permission import CommandVerdict
    from deeparche.product.orch.config import PERMISSION_FIELD_TYPES
    _env = _effective_env(work_dir, include_user)
    _initial_need = (require_approval if require_approval is not None
                     else tool_confirmation_enabled(
                         work_dir, include_user=include_user))
    _rules_cfg = _platform_build_rules(
        work_dir, require_approval=_initial_need,
        extra_rules=extra_rules,
        permission_paths=permission_sources(work_dir, include_user=include_user),
        workspace_roots=roots, env=_env, typed=PERMISSION_FIELD_TYPES)
    _rules = tuple(_rules_cfg["rules"])

    def _configured_need() -> bool:
        """无覆盖时的当前配置值（B1：不能使用装配期快照）。

        `/approval mode reset` 会删除会话覆盖并回到配置文件语义；若这里继续读
        `_rules_cfg`，就会把启动时的 `tool_confirmation=false` 当成永久事实。
        配置文件本身是来源层唯一真源，决策时读取才能让 config 清除覆盖立即生效。
        """
        if require_approval is not None:
            return bool(require_approval)
        return tool_confirmation_enabled(work_dir, include_user=include_user)

    def _command_evaluator(action: str, command: str) -> CommandVerdict:
        try:
            return evaluate_command_surface(
                action, command, detect_shell_name(), _rules,
                base_dir=work_dir)
        except Exception as exc:  # noqa: BLE001 —— 平台 checker 会可见告警
            return CommandVerdict(
                "unobservable", f"命令解析器不可用：{exc}",
                observation="unavailable")

    from deeparche.product.orch import approval_modes as modes
    from deeparche.product.orch.reviewer import ApprovalReviewer
    # 继承源：**可调用**（live 取值——会话内切供应商后跟随）。`_provider()`
    # 只做"取值 + 兜空"，不吞其它异常；真的没有继承源时由服务层 validate 报错。
    def _provider() -> str:
        if provider_getter is None:
            return ""
        try:
            return str(provider_getter() or "")
        except Exception:                     # noqa: BLE001 —— 取值失败=无继承源
            return ""

    # 模型继承源（2026-10-19）：与 `_provider()` 同款 live getter——
    # 两者**成对**才有"继承会话"的语义（2026-10-16 用户裁定）。
    def _model() -> str:
        if model_getter is None:
            return ""
        try:
            return str(model_getter() or "")
        except Exception:                     # noqa: BLE001 —— 取值失败=无继承源
            return ""

    # 当前作用域的共享 service（0.50.0 Phase 2 closeout）：
    # - **对象** = 主代理装配期单例（start / `/agent` 切换共用；同一实例）；
    # - **零参 callable** = 子代理路径（装配器先建 checker、后建 child 服务）；
    # - None = 旧路径（reviewer 自建服务——行为不变）。取值失败/未就绪 ⇒
    #   **不构造第二服务**（reviewer 不介入 → ask；fail-closed）。
    _service_shared = model_calls_service is not None
    _service: Any = model_calls_service
    if callable(_service):
        try:
            _service = _service()
        except Exception:                     # noqa: BLE001 —— 未就绪=不介入
            _service = None

    def _configured_reviewer() -> ApprovalReviewer | None:
        """按**当前生效** `[model_calls]` 取配置语义的 reviewer（共享服务跟随）。

        - 旧路径（无共享服务）：装配期构造结果，运行期不重读——行为不变；
        - 共享路径：`enabled` 实时读取（`/agent` 切换可关闭/开启）；初始
          未启用时按需**懒构造**（切换后才启用也生效；失败可见并退回 ask）。
          未启用时 `from_config` 返回 None（不构造、不缓存——之后可再启用）。
        """
        if not _service_shared:
            return reviewer
        live = reviewer if reviewer is not None else _lazy_reviewer["value"]
        if live is not None:
            try:
                return live if live.is_enabled() else None
            except Exception:                 # noqa: BLE001 —— 配置不可读=不介入
                return None
        if _lazy_reviewer["failed"] or _service is None:
            return None                       # 共享服务未绑定/已失败——不建新服务
        try:
            value = ApprovalReviewer.from_config(
                work_dir, require_approval=require_approval,
                include_user=include_user, fallback_provider=_provider,
                fallback_model=_model, tool_getter=tool_getter,
                model_calls_service=_service)
        except Exception as exc:              # noqa: BLE001 —— 可见 + 退回人工
            warnings.warn(
                f"[审批] reviewer 配置不可用（{exc}）——未命中决策退回 ask"
                f"（不静默放行）", RuntimeWarning, stacklevel=2)
            _lazy_reviewer["failed"] = True
            return None
        _lazy_reviewer["value"] = value
        return value

    # 配置语义的 reviewer（None = 不介入——与历史行为一致）。
    # **装配期直接构造、不吞异常**：配置非法 ⇒ 抛（fail-visible 契约，
    # test_approval_reviewer 据此断言）；`fallback_provider=_provider` 使
    # "未配 provider ⇒ 继承会话供应商"在运行期同样成立（T7）。
    # 共享服务已提供但尚未绑定（子代理装配顺序）⇒ 不构造（禁止第二服务）。
    if _service_shared and _service is None:
        reviewer = None
    else:
        reviewer = ApprovalReviewer.from_config(
            work_dir, require_approval=require_approval,
            include_user=include_user,
            fallback_provider=_provider, fallback_model=_model,
            tool_getter=tool_getter, model_calls_service=_service)
    _lazy_reviewer: dict[str, Any] = {"value": None, "failed": False}
    # 懒构建：仅当 `/approval` 用到相应模式时才付代价（装配零额外开销）
    _lazy: dict[str, Any] = {}
    # OUT-397：base 不再是装配期冻结值；按决策时 effective mode 选 on/off。
    # 同一 rules/evaluator/roots 的两个 base 共享缓存——deny 在两者都保留。
    _base_cache: dict[bool, Callable] = {}

    def _base_for(need: bool) -> Callable:
        key = bool(need)
        if key not in _base_cache:
            _base_cache[key] = _platform_make_checker(
                work_dir, require_approval=key, extra_rules=extra_rules,
                permission_paths=permission_sources(
                    work_dir, include_user=include_user),
                workspace_roots=roots, command_evaluator=_command_evaluator,
                rules=_rules, require_approval_value=key,
                env=_env, typed=PERMISSION_FIELD_TYPES)
        return _base_cache[key]

    def _reviewer_forced() -> ApprovalReviewer | None:
        """`reviewer` 模式的决策器（配置未启用也构造）。

        失败**可见且不中断**（与 reviewer 既有语义一致）：配置非法/缺 provider
        → RuntimeWarning + None → 调用方退回 ask（**永不默认放行**）。
        """
        if "reviewer" not in _lazy:
            if _service_shared and _service is None:
                # 共享服务尚未绑定：禁止自建第二服务（退回人工，可见）
                warnings.warn(
                    "[审批] /approval mode reviewer 的共享 model_calls 服务"
                    "尚未就绪——本次退回人工确认（不静默放行）",
                    RuntimeWarning, stacklevel=2)
                _lazy["reviewer"] = None
                return _lazy["reviewer"]
            try:
                _lazy["reviewer"] = ApprovalReviewer.from_config(
                    work_dir, require_approval=True, include_user=include_user,
                    enabled_override=True, fallback_provider=_provider,
                    fallback_model=_model, tool_getter=tool_getter,
                    model_calls_service=_service)
            except Exception as exc:      # noqa: BLE001 —— 装配不可用 → 退回人工
                import warnings
                warnings.warn(
                    f"[审批] /approval mode reviewer 不可用（{exc}）——本次退回人工确认"
                    f"（不静默放行）", RuntimeWarning, stacklevel=2)
                _lazy["reviewer"] = None
        return _lazy["reviewer"]

    def checker(action: str, resources: list) -> tuple[str, str]:
        # 会话级覆盖**调用时读**（loop 在 resume/新回合可能重建——覆盖表穿透）
        cur = (effective_mode if effective_mode is not None
               else modes.get_mode(work_dir))
        # base 不能捕获装配期 require_approval：false 启动后切 manual/reviewer
        # 必须立即变 on。no override 才使用配置值；有效 full 才 off。
        need = (_configured_need()
                if cur is None else cur != modes.MODE_FULL)
        if cur == modes.MODE_FULL:
            decision, reason = _base_for(False)(action, resources)
            # 决策原因带上模式（审计/排障可回答"为什么放行了"）
            return decision, f"审批模式 {cur}（{modes.label(cur)}）——{reason}"
        decision, reason = _base_for(need)(action, resources)
        if decision != "ask":
            return decision, reason      # deny/allow 永不进入 reviewer
        if cur == modes.MODE_MANUAL:
            rev = None                    # 人工模式不得被配置 reviewer 接管
        elif cur == modes.MODE_REVIEWER:
            rev = _reviewer_forced()
        else:
            rev = _configured_reviewer()  # no override：配置语义的 reviewer
        if rev is None:
            return decision, reason      # 人工审批（或无 reviewer）→ 原样 ask
        return rev.decide(action, resources, base_reason=reason)

    return checker


def make_child_checker(work_dir: str, effective_mode: str | None,
                       *,
                       parent_policy_getter: (
                           Callable[[], tuple[str | None, str]] | None) = None,
                       include_user: bool = True,
                       provider_getter: Callable[[], str] | None = None,
                       model_getter: Callable[[], str] | None = None,
                       tool_getter: Callable[[str], Any] | None = None,
                       model_calls_service: Any = None) -> Callable:
    """子代理 checker：实时组合父/子 workdir 策略（P7.7b）。

    严格度 full < reviewer < manual；unknown = manual。
    - 父 full + 子 manual → manual（ask）；
    - 父 manual + 子 full → manual（不放宽）；
    - 父/子策略均在每次决策时读取，运行期 /approval 变化生效；
    - 子 workdir 的 permissions/runtime rules 是基础规则根；
    - 0.50.0 Phase 4：invocation 只是视图收窄，不传 granted、不 force-ask；
      审批由子代理自身 permissions.toml（叠加父会话 effective mode）决定。

    `model_calls_service`（0.50.0 Phase 2 closeout）：**子代理自己的**
    `SystemModelCallService`（对象或零参 callable）——子 reviewer 使用子
    `[model_calls]`，不读父/全局。子 checker 的 `make_checker` 在首次决策时
    才构造（此时装配器已绑定 child 服务）。
    """
    from deeparche.product.orch import approval_modes as modes

    def _parent_policy() -> tuple[str | None, str]:
        if parent_policy_getter is not None:
            try:
                return parent_policy_getter()
            except Exception:  # noqa: BLE001 —— fail-closed
                return None, "unknown"
        return effective_mode, "config"

    cache: dict[str, Callable] = {}

    def checker(action: str, resources: list) -> tuple[str, str]:
        parent_mode, parent_source = _parent_policy()
        child_mode, child_source = modes.session_policy(
            work_dir, include_user=include_user,
            provider=(provider_getter() if provider_getter is not None else None))
        mode, _source = modes.combine_policy(
            parent_mode, parent_source, child_mode, child_source)
        if mode not in modes.MODES:
            mode = modes.MODE_MANUAL
        if mode not in cache:
            cache[mode] = make_checker(
                work_dir,
                require_approval=(mode != modes.MODE_FULL),
                include_user=include_user,
                provider_getter=provider_getter,
                model_getter=model_getter,
                tool_getter=tool_getter,
                effective_mode=mode,
                model_calls_service=model_calls_service,
            )
        return cache[mode](action, resources)

    return checker


def default_safety_checker(work_dir: str | None = None,
                           require_approval: bool | None = None,
                           provider_getter: Callable[[], str] | None = None,
                           model_getter: Callable[[], str] | None = None,
                           tool_getter: Callable[[str], Any] | None = None,
                           model_calls_service: Any = None) -> Any:
    """产品级默认安全决策回调（product 装配注入）。

    - 来源层 permissions.toml 规则 + 内置高危拒绝
    - 审批开关缺省来自 [approval] tool_confirmation（缺省 False——最小语义）

    Args:
        work_dir: 工作目录（permissions 发现 + fs 越界判定基准）
        require_approval: 显式覆盖审批开关（None = 读配置）
        provider_getter: 当前会话供应商 live 取值（reviewer 继承——见 make_checker）
        model_getter: 当前会话模型 live 取值（与 provider 成对——见 make_checker）
        tool_getter: 工具名 → ToolDef（reviewer 的风险元数据输入——见 make_checker）
        model_calls_service: 当前作用域的通道 C 服务（reviewer 用——见 make_checker）

    Returns:
        checker 回调（work_dir None 时返回 None——最小语义全放行）
    """
    if work_dir is None:
        return None
    return make_checker(work_dir,
                        require_approval=require_approval,
                        provider_getter=provider_getter,
                        model_getter=model_getter,
                        tool_getter=tool_getter,
                        model_calls_service=model_calls_service)


def log_audit(work_dir: str, tool_name: str, decision: str,
              summary: str, approver: str = "user", *,
              session_id: str = "", request_id: str = "",
              actor: str = "", root_session_id: str = "",
              lineage: list[str] | tuple[str, ...] = ()) -> None:
    """审批审计——记录：时间/工具/决策/参数摘要/审批人（产品默认路径）。

    S3：可选 root/origin/lineage（origin = session_id；子代理树审批审计
    必须可回答"root 是谁、origin 在树何处"）。
    """
    _platform_log_audit(tool_name, decision, summary, approver=approver,
                        audit_path=audit_path(work_dir),
                        session_id=session_id, request_id=request_id,
                        actor=actor, root_session_id=root_session_id,
                        lineage=lineage)


_AUDIT_SUMMARY_LIMIT = 120


def _audit_summary(summary: str, limit: int = _AUDIT_SUMMARY_LIMIT) -> str:
    """审计摘要截断：保留**首尾**（长路径尾段是排查锚点，不得整段丢失）。"""
    text = str(summary or "")
    if len(text) <= limit:
        return text
    keep = limit - 1
    head = keep // 2
    tail = keep - head
    return f"{text[:head]}…{text[-tail:]}"


def audited_decision(work_dir: str, tool_name: str, decision: str, *,
                     summary: str = "", approver: str = "user",
                     basis: str = "", session_id: str = "",
                     request_id: str = "", actor: str = "",
                     root_session_id: str = "",
                     lineage: list[str] | tuple[str, ...] = ()) -> str:
    """决策落审计并原样返回（U3 2026-09-16——审批面唯一决策落盘入口）。

    各审批面（CLI 主线弹窗 / 子代理弹窗 / 服务面决策适配）只负责"怎么
    决策"；审计策略（摘要首尾截断 120 / 失败不阻断）收在此单点——防"新增
    审批面忘审计"的回潮。守卫：
    tests/test_product_api.py::test_approval_audit_callpoint_single_source。

    Args:
        basis: 决策依据（调用方给；空 ⇒ 不落该字段——不编造依据）
    """
    _summary = _audit_summary(summary)
    try:
        log_audit(work_dir, tool_name or "", decision,
                  _summary, approver=approver,
                  session_id=session_id, request_id=request_id,
                  actor=actor, root_session_id=root_session_id,
                  lineage=lineage)
    except Exception:
        pass  # 审计失败不阻断决策（log_audit 自身容错——此处双保险）
    # 结构化双写（W3-3）：与 audit.log 同一份字段语义（摘要同为截断 120），
    # 差异只是形状（结构化 vs 自由文本）；失败不阻断决策（record_event 容错）。
    _decision_fields: dict[str, Any] = {
        "who": approver or "", "what": tool_name or "",
        "decision": decision, "summary": _summary,
    }
    if basis:
        _decision_fields["basis"] = str(basis)
    # 2026-10-17（存储 role 体系）：**审批结果进转录**（用户可见、模型不可见）。
    # 判据 = "**产生了决策**"：本函数是审批面**唯一决策落盘入口** ⇒ 只有真发生
    # 决策才会到这里；"审批关闭 / 全部允许（无决策）"**不会**调用本函数 ⇒
    # 天然不产生"把未决策伪造成决策"的噪声记录。
    # `approver` 区分决策方（user / rule / reviewer / model_calls.xxx）⇒ 审计
    # 能回答"**为什么没问我**"。落盘/展示由回合边界单点做（产生点拿不到
    # `messages_log`——本函数有 10 个调用面）。
    return decision


def log_auth(work_dir: str, target: str, provider_id: str, key_env: str,
             *, mode: str = "new") -> None:
    """auth 写入审计（产品默认路径——不含密钥值）。"""
    _platform_log_auth(target, provider_id, key_env, mode=mode,
                       audit_path=audit_path(work_dir))


def subagent_approval_audit(work_dir: str) -> Callable[[Any, str], None]:
    """子代理审批审计回调工厂（T3-P1——注入平台 `SubAgentDeps.approval_audit`）。

    为什么需要：平台层 `_wait_approval` 超时返回 `"timeout"`，而 loop 的三值契约
    只能收 `approve/deny/remember`（`orch/subagent.py::_drive_handle_confirm`
    把它降级为 `deny`）⇒ 不区分时 audit.log 里"父侧无人应答（超时）"与"用户
    明确拒绝"**同形**，下游按 decision 过滤会漏。平台层**零路径约定**
    （`orch/approval.py::write_audit_line` 明示"平台零约定——产品传本地级目录下
    审计文件路径"）⇒ 由**产品层**提供本回调（与 `hooks_loader`/`workspace_loader`
    同族：约定由产品实现、orch 只调用）。

    签名 `hook(event, decision) -> None`；审计经**同一单源** `audited_decision`
    （截断 / 结构化双写 / 失败不阻断策略与 CLI、服务面一致）。

    Args:
        work_dir: 审计落点基准（`<work_dir>/.deeparche/audit.log`）。

    Returns:
        `(event, decision) -> None` 回调；`approver="system"`（决策方是超时机制，
        不是人——与 `api`/`user` 区分）。
    """
    def _hook(event: Any, decision: str) -> None:
        audited_decision(
            work_dir, getattr(event, "tool_name", "") or "", decision,
            summary=str(getattr(event, "tool_arguments", "") or ""),
            approver="system", basis="subagent_approval")

    return _hook
