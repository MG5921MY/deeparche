"""
产品应用装配层（B3 2026-09-12——自 cli/main.py 下沉）。

职责：产品"应用级"编排——供应商/模型解析、工具/技能/MCP 注册接线、
热重载源、全局 hooks、用户工具（[tools] paths）、启动预设发现、子代理
审批接线。展示层（cli）只做终端渲染/输入；服务/无头同理复用本层。
"""

from __future__ import annotations

import os
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deeparche.orch.model_config import resolve_model_config
from deeparche.orch.providers import (
    api_key_env_name, 
    load_cost_presets,
    load_providers,
    pricing_for,
    resolve_api_key,
    resolve_pricing,
    select_model,
)
from deeparche.product.orch.config import find_user_config, local_config_path, resolve_work_dir


def _make_emitter(emit: Any) -> Any:
    """反馈回调（None → 纯文本 stdout——无展示层注入时的安全默认）。

    B3 2026-09-12：应用层不直接着色/print——展示层（CLI 传 _cli_emit 等）
    注入 (text, level) 回调；服务端可注入 logger。
    """
    if emit is not None:
        return emit

    def _default(text: str, level: str = "info") -> None:
        sys.stdout.write(f"{text}\n")
        sys.stdout.flush()

    return _default


def register_subagent_tool(registry, manager, providers, toml_config: dict,
                            cost_presets: dict, *, state_getter=None,
                            work_dir=None) -> None:
    """subagent 工具注册回调（2026-08-05——展示层注入：
    orch/assembly 零依赖 builtin——builtin 注册由展示层提供）。

    2026-08-19 P3'：追加 model_info 工具注册（模型选择能力——始终注册
    ——目录由回调每次查询生成（2026-09-11 v2：时变定价——now 为查询
    时刻生效价；计费按调用完成时刻快照）；allow_model_change 开关从
    manager 读取（duck-typing——嵌套 manager 同属性——统一语义）——
    关闭时返回可感知提示（申请模式））。
    （2026-08-26 任务B：模块级化——providers/toml_config/cost_presets 显式入参）
    """
    from deeparche.builtin.model_info_tool import register_model_info_tool
    from deeparche.builtin.subagent_tool import register_subagent_tool
    from deeparche.orch.providers import build_model_catalog
    # F12 2026-09-16：工具默认值经 ToolLimits 单源（[tools] 键映射；
    # session_info/list 默认条数此前硬编码在工具实现内）
    from deeparche.product.tools.policy import PolicySpec
    from deeparche.product.tools.registry import build_tool_limits
    _lim = build_tool_limits((toml_config or {}).get("tools"))
    # T8 2026-10-06（F9）：拒绝提示里的配置片段经**统一生成器**注入
    # （单源在 orch/subagent_models.py；builtin 只依赖 core ⇒ 由本层注入）
    from deeparche.orch.subagent import render_config_snippet
    # D2（2026-10-16）：注入文案表**从 manager 取**（`SubAgentManager.inject_messages`
    # ——装配期把 `[prompts].inject_messages` 生效表交给了 `SubAgentPolicy`，
    # 与相邻 `allow_model_change` 同一 duck-typing 读取面）。
    # **为什么不读 `toml_config["prompts"]`**：那是**原始全局节**，而装配用的是
    # `resolve_agent_prompts(全局, 启动预设)` 的**并层结果**（智能体级覆盖也生效）
    # ⇒ 自读 = 第二条读取路径 + 口径不一致（"智能体预设里配了却不生效"）。
    # 嵌套 manager 经 `_dc_replace(policy, depth=+1)` 自动继承同表。
    _policy = PolicySpec.from_tools_config((toml_config or {}).get("tools"))
    _inject_messages = getattr(manager, "inject_messages", None)
    if _policy.admit_package("builtin:subagent"):
        # 阶段2：产品 backend/持久化 StateStore 注入（per-scoped-registry
        # late-bound；根 manager 复用同一 backend 实例供工具/命令/补全共享；
        # 子 scope（SubAgentManagerRef）每次按当前子 manager/session 解析）。
        from deeparche.product.orch.subagent_backend import (
            build_product_subagent_backend,
        )
        from deeparche.product.tools._state import register_tool_state
        _is_ref = False
        try:
            _is_ref = callable(getattr(manager, "_bound", None))
        except Exception:                                      # noqa: BLE001
            _is_ref = False
        if _is_ref:
            _backend = build_product_subagent_backend(
                manager, work_dir=work_dir)
        else:
            _backend = getattr(manager, "_product_subagent_backend", None)
            if _backend is None:
                _backend = build_product_subagent_backend(
                    manager, work_dir=work_dir)
                try:
                    manager._product_subagent_backend = _backend
                except Exception:                              # noqa: BLE001
                    pass
        if not _is_ref:
            # P1-2：root manager 注册期立即绑定持久化 state_getter（不等首次工具/
            # backend 调用；直接 manager 名单读取也命中产品 StateStore，不落底座
            # 默认 InMemory）。child/ref 保持调用期 per-scoped 解析绑定。
            _binder = getattr(manager, "bind_state_getter", None)
            if callable(_binder):
                _binder(_backend.state_getter)
        register_tool_state(registry, "subagent", _backend.state_getter)
        _effective_state_getter = state_getter or _backend.state_getter
        register_subagent_tool(
            registry, _backend, state_getter=_effective_state_getter,
            limits=_lim, snippet_fn=render_config_snippet,
            inject_messages=_inject_messages)
    _allow_change = bool(getattr(manager, "allow_model_change", False))

    def _catalog_provider(provider: str = "", top: int | None = None,
                          offset: int = 0) -> str:
        # JSONL 完整能力 + 成本（时段规则与查询时刻生效价——2026-09-11 v2）
        # 2026-11-13（OUT-000233）：provider 过滤与分页在数据层一次完成。
        return build_model_catalog(
            providers, toml_config, cost_presets,
            provider=provider, top=top, offset=offset)

    if _policy.admit_package("builtin:model_info"):
        register_model_info_tool(
            registry, _catalog_provider, _allow_change,
            page_size=int(_lim.model_info_page_size))

def _register_skill_tools(registry, manager) -> None:
    """skill 工具注册回调（2026-08-24——展示层注入：orch/assembly 零
    依赖 builtin——同 subagent_tool 模式——技能工具族
    list/search/get/count——无注入——技能可见性 = 工具描述常驻）。"""
    from deeparche.builtin.skills import register_skill_tools
    register_skill_tools(registry, manager)

def make_skill_manager(work_dir, toml_config) -> Any:
    """创建 SkillManager 实例（产品约定默认目录 + toml [skills] 追加——
    平台零约定：目录显式传入——builtin 不内置任何约定目录）。

    2026-09-13：注入 [tools] → ToolLimits（技能资源清单上限等单源默认）。

    2026-10-16（扫描深度显式化）：读 `[skills] scan_depth` 传给底座——
    `1`（默认）= 只扫**第一层**（`<技能目录>/<名>/SKILL.md`——合集包算
    **一个**技能）；`0` = 不限（递归全树）；`N` = 最多 N 层。
    非法值**可见报错**（不静默回退——与"配置错误必须可见"同纪律）。
    """
    from deeparche.builtin.skills import DEFAULT_SCAN_DEPTH, SkillManager
    from deeparche.product.orch import paths
    from deeparche.product.orch.config_compose import resolve_skill_directories
    from deeparche.product.tools.registry import (
        build_tool_limits, resolve_text_encodings,
    )
    _skills_cfg = (toml_config or {}).get("skills") or {}
    tools_cfg = (toml_config or {}).get("tools") or {}
    # 兜底值单源 = builtin/skills.py 的 DEFAULT_SCAN_DEPTH（A2⑪ 2026-10-16）
    raw_depth = _skills_cfg.get("scan_depth", DEFAULT_SCAN_DEPTH)
    try:
        scan_depth = int(raw_depth)
    except (TypeError, ValueError):
        raise ValueError(
            "[skills].scan_depth 必须是整数（1=只扫第一层；0=不限；N=最多 N 层）"
            f"，实际 {raw_depth!r}") from None
    return SkillManager(
        directories=resolve_skill_directories(
            toml_config, defaults=paths.SKILL_DIRS),
        work_dir=work_dir,
        limits=build_tool_limits(tools_cfg),
        scan_depth=scan_depth,
        # `[tools.file].text_encodings` 单源：product 解析后显式注入。
        text_encodings=resolve_text_encodings(tools_cfg),
    )

def make_mcp_manager(registry, tools_config: dict | None = None,
                      work_dir: str = ".",
                      mcp_config: dict | None = None) -> Any:
    """MCP 管理器工厂（2026-08-24 独立化——builtin.mcp——展示层创建——
    参数注入 bootstrap——orch 零 import builtin）。

    2026-08-25（分离注册重建）：管理器创建后立即注册 mcp 管理工具族
    （mcp_list/mcp_restart——模型通道）+ /mcp 命令（用户通道）——
    合一注册——bootstrap 工厂只调用一次（重复装配安全——add_command
    幂等替换）。

    2026-09-13：注入落盘目录 + ToolLimits（MCP 工具超预算结果落盘——
    第三方工具结果不再只能被内核截断丢弃）。
    """
    from deeparche.builtin.mcp import (
        DEFAULT_RECONNECT_BACKOFF_MAX,
        MCPManager,
        register_mcp_tools,
    )
    from deeparche.product.tools.registry import build_tool_limits, resolve_dump_dir
    cfg = tools_config or {}
    limits = build_tool_limits(cfg)
    # 工具限制从 [tools.mcp] 读取；[mcp] 只保留 servers/连接生命周期。
    _mcp_cfg = mcp_config or {}
    # 自动重连（2026-09-15——连接态专项）：默认开（韧性类）；退避封顶可配
    _auto_reconnect = bool(_mcp_cfg.get("auto_reconnect", True))
    # 退避封顶（A2⑧ 2026-10-16）：未配置 ⇒ **不在这里带字面量默认**——传 None
    # 让底座回退单源 `builtin.mcp.DEFAULT_RECONNECT_BACKOFF_MAX`（60.0；此前
    # 本处 `or 60` 与底座默认参数双源）。显式 0/falsy 仍按默认值处理（同旧口径）。
    _backoff_raw = _mcp_cfg.get("reconnect_backoff_max")
    _backoff = (None if _backoff_raw is None
                else float(_backoff_raw) or DEFAULT_RECONNECT_BACKOFF_MAX)
    manager = MCPManager(
        registry=registry,
        output_dump_dir=resolve_dump_dir(cfg, work_dir),
        default_cwd=work_dir,
        limits=limits,
        auto_reconnect=_auto_reconnect,
        reconnect_backoff_max=_backoff,
    )
    register_mcp_tools(registry, manager)
    return manager

def _hot_reload_sources(tool_sources, mcp_ref: dict, tools_cfg: dict,
                        work_dir: str, extra_dirs, *,
                        policy: Any = None,
                        agent_ref: dict | None = None,
                        preset: Any = None) -> dict:
    """构造 manager 级热重载源（P2b 2026-11-30）：只返回 `tools` / `mcp`。

    - **tools**：P2a `ToolSourceManager` 聚合 user / active agent / channel
      roots；本函数注入 user 与 active-agent 的签名/刷新回调，channel 的
      install/uninstall 生命周期仍归 `ProductRuntime`（只做聚合镜像）。
    - **mcp**：`MCPManager.aggregate_configs` 聚合全局 `[mcp].servers` +
      当前 active preset 的 MCP（失活 agent scope 清理由 manager 负责）。

    **不再是源**（DEC-000104）：`skills`（独立懒刷新）、`hooks`（显式重装配）、
    `agent` / `user_tools`（并入 tools manager）。静态内置包不是可变根。

    Args:
        tool_sources: 装配期创建的唯一 `ToolSourceManager`（不持有第二张注册表）
        mcp_ref: MCP 活引用容器（`{"mgr": MCPManager|None}`——延迟取）
        tools_cfg: 根 `[tools]` 配置（user 工具目录/policy）
        work_dir: 工作目录（相对路径解析基准）
        extra_dirs: 额外工具发现目录（用户工具与预设目录）
        policy: effective `[tools.policy]`（None = 按 tools_cfg 重新解析）
        agent_ref: 运行期句柄容器（components/loop/catalog——active agent 解析）
        preset: 启动 active preset（装配传入；None = 从 agent_ref 现取）
    """
    import json as _json
    from pathlib import Path as _Path

    from deeparche.product.orch.config_compose import resolve_tool_paths
    from deeparche.product.tools.capability_set import resolve_preset_tool_roots
    from deeparche.product.tools.registry import tool_root_signature

    sources: dict = {}
    ref = agent_ref if isinstance(agent_ref, dict) else {}
    mcp_live = mcp_ref if isinstance(mcp_ref, dict) else {}

    def _spec_paths(spec):
        """spec 候选文件（解析链对齐 tools_loader：work_dir 基准 +
        extra_dirs 层 + 绝对/~ 展开）——签名用（变化检测）。"""
        p = _Path(spec).expanduser()
        if p.is_absolute():
            return [p] if p.is_file() else []
        cands = [_Path(work_dir) / spec]
        cands += [_Path(d) / spec for d in (extra_dirs or [])]
        return [c for c in cands if c.is_file()]

    def _current_preset():
        """当前 active preset（账本唯一入口；catalog 只做定位）。"""
        comps = ref.get("components")
        if comps is None:
            return None
        from deeparche.product.orch.agents import get_agent_state

        state = get_agent_state(comps)
        current = state.preset
        if current is None and state.scope:
            catalog = ref.get("catalog")
            if catalog is not None:
                current = catalog.resolve(state.scope)
        return current

    def _fresh_preset():
        """从磁盘重读当前 active preset（agent.toml 变化后的新声明）。"""
        current = _current_preset()
        if current is None:
            return None
        path = getattr(current, "path", None)
        if path is not None and _Path(str(path)).is_dir():
            from deeparche.product.orch.agents import load_preset

            fresh = load_preset(_Path(str(path)))
            if fresh is not None:
                return fresh
        return current

    # 1. user tools：[tools] paths 指向的 tool.toml 变化 → tools_loader 重载
    user_specs = resolve_tool_paths(tools_cfg)

    def _user_sig():
        """用户工具签名 = spec 文件 + **工具包目录内 *.py** 的 (路径, mtime)。

        0.15.0 现场冒烟暴露：签名只看 tool.toml（改 entry 不触发）；注销
        恒不匹配（改名/删除残留旧定义）。rglob 不解析 manifest（零额外
        解析；工具包"包内自包含"定位）；排序保证签名确定性。
        """
        sig = []
        for spec in user_specs:
            for p in _spec_paths(spec):
                try:
                    sig.append((str(p), p.stat().st_mtime))
                except OSError:
                    pass
                try:
                    for f in sorted(p.parent.rglob("*.py")):
                        sig.append((str(f), f.stat().st_mtime))
                except OSError:
                    pass
        return sig

    def _user_refresh(registry):
        from deeparche.product.orch.tools_loader import (
            load_tool_registrars, stamp_user_scope,
        )
        from deeparche.product.tools.policy import PolicySpec
        from deeparche.product.tools.namespace import (
            make_user_registrar_group,
        )
        # 重新加载用户工具：注册器经 stamp_user_scope 包装；包替换/退役
        # 统一走 RegistrationPlan（tools+commands+aliases），不做裸 scope 删除。
        spec_policy = (policy if policy is not None
                       else PolicySpec.from_tools_config(tools_cfg))
        regs = stamp_user_scope(load_tool_registrars(
            user_specs, work_dir, extra_dirs=extra_dirs,
            policy=spec_policy,
            source_prefix="user_tools"))
        make_user_registrar_group(
            regs,
            config_scope=str((tools_cfg or {}).get(
                "config_scope") or "scoped"),
            policy=spec_policy)(
            registry, work_dir=work_dir, tools_config=tools_cfg)

    tool_sources.set_user_roots(
        user_specs, signature_fn=_user_sig, refresh_fn=_user_refresh)

    # 2. active agent tools：agent.toml（manifest）+ 声明的工具根变化
    def _agent_sig():
        current = _current_preset()
        if current is None:
            return ()
        sig = []
        path = getattr(current, "path", None)
        if path is not None:
            manifest = _Path(str(path)) / "agent.toml"
            try:
                st = manifest.stat()
                sig.append((str(manifest), st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((str(manifest), None, None))
        sig.append(tool_root_signature(
            resolve_preset_tool_roots(current, work_dir)))
        return tuple(sig)

    def _agent_refresh(registry):
        comps, loop = ref.get("components"), ref.get("loop")
        if comps is None or loop is None:
            return                  # 容器未挂（装配未完成）⇒ 跳过（下次边界重试）
        from deeparche.product.orch.agents import (
            _load_agent_capabilities,
            _unload_agent_capabilities,
            get_agent_state,
        )
        from deeparche.product.tools.policy import effective_policy

        state = get_agent_state(comps)
        name = state.scope
        if not name:
            return                  # 无激活预设（未切过/已切出）⇒ 无可重载对象
        # Catalog 只提供当前 active preset 的定位；不调用 catalog.refresh()
        # （目录发现属于 /agent 命令边界）。目录刚删除时保留旧面。
        catalog = ref.get("catalog")
        current = state.preset
        if current is None and catalog is not None:
            current = catalog.resolve(name)
        if current is None:
            return
        # 当前 agent.toml 是工具配置的唯一来源；重新加载当前目录（不刷新
        # catalog），使 tools 的增删在工具面生效。
        path = getattr(current, "path", None)
        if path is not None:
            preset_path = _Path(str(path))
            if not preset_path.is_dir():
                return              # 当前预设已从磁盘删除 ⇒ 不动旧面
            from deeparche.product.orch.agents import load_preset

            fresh = load_preset(preset_path)
            if fresh is not None:
                current = fresh
        # 只写 HotReloadManager 传入的 work clone；成功由 manager 一次 restore，
        # 失败丢弃 clone。**不写 master**。
        _unload_agent_capabilities(comps, name, master_tools=registry)
        state.scope = name
        state.preset = current
        _policy = effective_policy(
            tools_cfg, getattr(current, "tool_policy", None),
            agent_source=f"智能体预设 {name!r}")
        _load_agent_capabilities(
            loop, comps, current, master_tools=registry,
            work_dir=work_dir, tools_config=tools_cfg, policy=_policy)
        # 不触碰 system/identity：system.md 的变化只在下一次显式 /agent、
        # /sessions resume、/new、/cd 的重装配中生效。

    active = preset if preset is not None else _current_preset()
    active_name = str(getattr(active, "name", "") or "")
    tool_sources.set_active_agent(
        active_name,
        roots=(resolve_preset_tool_roots(active, work_dir)
               if active is not None else ()),
        signature_fn=_agent_sig, refresh_fn=_agent_refresh)

    # tools 源 = manager 级聚合（user→agent→channel；失败整体回滚工具+命令）
    sources["tools"] = (tool_sources.signature, tool_sources.refresh)

    # 3. mcp：全局 + active agent 聚合（manager 级唯一入口）
    def _reload_mcp_servers() -> list:
        """**实时**读取 `mcp.servers`（改文件即被签名感知——不用内存快照）。"""
        try:
            from deeparche.product.orch.config import load_config

            return list((load_config(work_dir) or {}).get("mcp", {}).get(
                "servers", []) or [])
        except Exception:                                        # noqa: BLE001
            return []       # 读取失败按空配置——签名稳定，不误触发同步

    def _agent_manifest_stat():
        current = _current_preset()
        path = getattr(current, "path", None) if current is not None else None
        if path is None:
            return None
        manifest = _Path(str(path)) / "agent.toml"
        try:
            st = manifest.stat()
            return (str(manifest), st.st_mtime_ns, st.st_size)
        except OSError:
            return (str(manifest), None, None)

    def _mcp_sig():
        current = _current_preset()
        name = str(getattr(current, "name", "") or "")
        return _json.dumps(
            {"global": _reload_mcp_servers(),
             "agent": name,
             "servers": list(getattr(current, "mcp", None) or ()),
             "manifest": _agent_manifest_stat()},
            ensure_ascii=False, sort_keys=True)

    def _mcp_refresh(registry):
        """mcp 源刷新（P4 2026-12-02——prepare/stage/commit/abort 事务）。

        HotReloadManager 传入的是本源的 work clone。MCP 事务：
        - prepare：解析 global + active agent 目标配置（旧运行态快照）；
        - stage：新连接启动并发现工具，但**不发布**；
        - commit：先在 work 上完成全部工具注册，全部成功后才停旧/切 owner/
          发布运行态；
        - 任一失败 ⇒ abort 关闭 staged 连接，原运行态/原注册表**保持不变**
          （不再需要失败后清理 original 的 stale scope）。
        MCPManager 只接收通用 ToolRegistry（`registry` 为 work 目标），不认识
        hot_reload/source/work。
        """
        mgr = mcp_live.get("mgr")
        if mgr is None:
            raise RuntimeError(
                "MCP 管理器未装配（builtin:mcp 未准入或本面未激活）")
        from deeparche.orch.bootstrap import build_mcp_server_config

        current = _fresh_preset()
        name = str(getattr(current, "name", "") or "")
        global_servers = _reload_mcp_servers()
        agent_servers = list(getattr(current, "mcp", None) or ())
        tx = None
        try:
            tx = mgr.prepare_reconcile_configs(
                global_servers, agent_servers,
                agent_scope=f"agent:{name}" if name else "agent:",
                build=build_mcp_server_config)
            tx.stage()
            tx.commit(registry)
        except Exception as exc:                             # noqa: BLE001
            if tx is not None:
                tx.abort()
            raise RuntimeError(
                f"MCP 聚合同步失败（事务）："
                f"{type(exc).__name__}: {exc}") from exc
        except BaseException:
            if tx is not None:
                tx.abort()
            raise

    sources["mcp"] = (_mcp_sig, _mcp_refresh)

    return sources

def load_global_hooks(toml_config: dict, work_dir: str) -> list:
    """配置级 hook 加载（原 main 1788-1795 段——失败显式报错退出）。"""
    hooks_cfg = toml_config.get("hooks", {}) if isinstance(toml_config, dict) else {}
    global_hooks: list = []
    if hooks_cfg.get("paths"):
        from deeparche.product.orch.hooks_loader import load_hooks
        global_hooks = load_hooks(list(hooks_cfg["paths"]), work_dir)
    return global_hooks

def _load_user_tool_registrars(toml_config: dict, work_dir: str,
                               *, policy: Any = None):
    """用户工具加载（原 main 1797-1820 段——[tools] paths 通道）。

    Returns:
        (tool_registrars, extra_dirs)——extra_dirs 供热重载签名闭包复用
        （2026-08-24：无 paths 时为空列表——与原行为一致）。
    """
    tools_cfg = toml_config.get("tools", {}) if isinstance(toml_config, dict) else {}
    tool_registrars: list = []
    extra_dirs: list[str] = []
    from deeparche.product.orch.config_compose import resolve_tool_paths
    tool_paths = resolve_tool_paths(tools_cfg)
    if tool_paths:
        from deeparche.product.orch.tools_loader import load_tool_registrars
        # 2026-08-18（相对 toml 语义修正——用户指出）：paths 相对"写它的
        # toml 所在目录"解析——两级来源（2026-10-03 仓库级已移除）：
        # workflow_dir=项目根 / 本地级=.deeparche/ / 用户级=~/.deeparche/
        # （后两层目录经 extra_dirs 传入）
        local_cfg = local_config_path(work_dir)
        if local_cfg:
            extra_dirs.append(str(local_cfg.parent))
        user_cfg = find_user_config()
        if user_cfg:
            extra_dirs.append(str(user_cfg.parent))
        from deeparche.product.tools.policy import PolicySpec
        spec_policy = (policy if policy is not None
                       else PolicySpec.from_tools_config(tools_cfg))
        tool_registrars = load_tool_registrars(
            tool_paths, work_dir, extra_dirs=extra_dirs,
            policy=spec_policy,
            source_prefix="user_tools")
        # 归属戳记（2026-09-15——热重载"user 注销"死条件修复）：包装后
        # 注册即盖 scope="user"——刷新按此注销（改名/删除不残留旧定义）
        from deeparche.product.orch.tools_loader import stamp_user_scope
        tool_registrars = stamp_user_scope(tool_registrars)
        if tool_registrars:
            from deeparche.product.tools.namespace import (
                make_user_registrar_group,
            )
            tool_registrars = [make_user_registrar_group(
                tool_registrars,
                config_scope=str((toml_config.get("tools") or {}).get(
                    "config_scope") or "scoped"),
                policy=spec_policy)]
    return tool_registrars, extra_dirs


class ProviderResolutionError(ValueError):
    """活动供应商解析失败（2026-09-16 U1——CLI/服务面共用单源）。

    kind 供调用方分派（CLI 引导分支/服务面直接抛）：
      - "no_providers"：未配置任何供应商（CLI 可引导）
      - "unknown_provider"：指定供应商不存在
      - "no_key"：活动供应商缺凭证（api_key 供引导）
      - "model"：模型选择失败（select_model 语义）
    """

    def __init__(self, kind: str, message: str,
                 *, api_key_env: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.api_key_env = api_key_env


@dataclass
class ActiveProvider:
    """活动供应商解析结果（U1 单源——CLI 与服务面共用）。"""

    providers: dict
    spec: Any
    model: str
    api_key: str
    cost_presets: dict
    pricing: Any
    # 定价来源描述（2026-10-02——启动/切换打印"匹配的定价规则"一次；
    # 见 orch.providers.resolve_pricing：精确|match#N|兜底|内置|未定价）
    pricing_source: str = ""


def resolve_active_provider(toml_config: dict, *, provider: str | None = None,
                            default_provider: str | None = None,
                            model: str | None = None,
                            api_key: str | None = None) -> ActiveProvider:
    """活动供应商单源解析（2026-09-16 U1——消除 CLI/服务面双实现）。

    链：load_providers → 缺省供应商（显式 > 会话级默认 > 注册表第一个）
    → 凭证（显式 api_key 优先；否则 resolve_api_key）→ 模型（select_model）
    → 成本预设（坏配置 → warnings.warn + 默认价格）→ 定价（pricing_for）。

    Args:
        provider: 显式供应商 id（None = 会话级默认/注册表第一个）
        default_provider: 会话级默认（CLI 已并入 args.provider——传 None；
            服务面传 session_defaults.agent_provider）
        model: 显式模型（None = 供应商 default_model）
        api_key: 显式密钥（None = 按 `spec.api_key` 解析——`${VAR}` 读环境变量，否则直读明文）

    Raises:
        ProviderResolutionError: kind ∈ no_providers/unknown_provider/no_key/model
    """
    providers = load_providers(toml_config)
    if not providers:
        raise ProviderResolutionError(
            "no_providers", "未配置任何供应商（参考 deeparche.example.toml）")
    active_id = provider or default_provider or next(iter(providers))
    spec = providers.get(active_id)
    if spec is None:
        raise ProviderResolutionError(
            "unknown_provider",
            f"未找到供应商: {active_id}（可用: {', '.join(providers)}）")
    if api_key is None:
        api_key = resolve_api_key(spec)
    if not api_key:
        raise ProviderResolutionError(
            "no_key",
            f"供应商 {active_id} 未配置凭证（环境变量 {api_key_env_name(spec.api_key)}）",
            api_key_env=api_key_env_name(spec.api_key))
    try:
        start_model = select_model(spec, model)
    except ValueError as exc:
        raise ProviderResolutionError("model", str(exc)) from exc
    try:
        cost_presets = load_cost_presets(toml_config)
    except ValueError as exc:
        # 配置错误可见（warnings 单源格式——CLI 经 _install_warning_formatting
        # 显示为 [提示]；服务面原生可见）；继续用默认价格（与 CLI 原行为一致）
        warnings.warn(f"成本预设配置错误（{exc}），使用默认价格", RuntimeWarning)
        cost_presets = {}
    pricing, pricing_source = resolve_pricing(spec, start_model, cost_presets)
    return ActiveProvider(providers=providers, spec=spec, model=start_model,
                          api_key=api_key, cost_presets=cost_presets,
                          pricing=pricing, pricing_source=pricing_source)


def _resolve_providers_and_model(args, toml_config: dict, *, emit: Any = None,
                                 guide: Any = None):
    """CLI 供应商解析（薄包装——单源 `resolve_active_provider`）。

    Args:
        emit: 反馈回调 (text, level)（None = 纯文本 stdout）
        guide: 首次使用引导回调 (api_key_env | None) -> int（CLI 注入
            auth 向导；None = 非交互层——直接报错返回 None。B3 2026-09-12：
            应用层不得 import cli——引导是展示行为，经回调注入）

    Returns:
        (providers, active_spec, start_model, cost_presets, pricing,
         pricing_source)；
        引导分支已退出（sys.exit）或返回 None（静默终止——原 return 语义）。
    """
    em = _make_emitter(emit)
    try:
        r = resolve_active_provider(toml_config, provider=args.provider,
                                    model=args.model)
    except ProviderResolutionError as exc:
        if exc.kind == "no_providers":
            if guide is not None:
                sys.exit(guide(None))
            em("Error: 未配置任何供应商（参考 deeparche.example.toml；"
               "CLI 可运行 --auth 引导配置）", "err")
            return None
        if exc.kind == "no_key" and guide is not None:
            sys.exit(guide(exc.api_key_env))
        em(f"Error: {exc}", "err")
        if exc.kind == "model":
            em("  请在 [providers.<id>] 配置 models 或 default_model，"
               "或在会话内用 /model 切换（启动即用 --exec \"/model <名称>\"）")
        return None
    # 定价规则不再在此打印（item 2 2026-10-20）：数据随 `ProviderResolution`
    # 返回，由启动台（`product/cli/startup.py`）统一呈现；重载期由调用方打印。
    return (r.providers, r.spec, r.model, r.cost_presets, r.pricing,
            r.pricing_source)


def _apply_model_level_config(start_model: str, toml_config: dict,
                              *, spec: Any = None) -> dict:
    """模型级配置解析（配置文件 + 模型能力表——无 CLI 覆盖层）。"""
    # F25B：配置事实只来自配置文件/运行时命令；此处不再读取 CLI override。
    return resolve_model_config(
        start_model, toml_config, {},
        model_map=getattr(spec, "model_map", None))


def _make_register_builtin_tools(toml_config: dict, args, tools_cfg: dict, media_exts,
                                 ctx_ref: dict, *, emit: Any = None,
                                 policy: Any = None):
    """内置工具注册回调工厂（原 main 内闭包 `_register_builtin_tools` 提升为模块级）。

    闭包捕获显式化：toml_config / args(work_dir 锚) / tools_cfg / media_exts / ctx_ref。
    persistent 的 context 经 ctx_ref 容器延迟绑定（装配后填充）——同原实现。
    反馈经 emit 注入（B3——应用层不直接着色；CLI 传 _cli_emit）。

    Returns（2026-10-13 F3——**二元组**）:
        `(register_tools, assemble_child_tools)`：
        - `register_tools(registry)`：主实例工具面注册（原返回值）；
        - `assemble_child_tools(registry, *, session_id, context)`：**子实例**产品
          工具面装配（`SubAgentDeps.child_tools_assembler`）——同一注册路径 + 子实例
          绑定（子代理的会话级工具状态归**自己的会话**，不再落父会话）。
    """
    em = _make_emitter(emit)
    # work_dir 锚（2026-10-11 用户裁定 A）：装配期统一取 `--work-dir`（缺省回退 cwd）。
    # 此前本函数内 4 处 `resolve_work_dir()`（无参 ⇒ cwd）在 cwd ≠ work_dir 时会把
    # **沙箱与工具注册**锚到另一个目录——与配置读取锚的分叉同源（读写不同源）。
    _wd = resolve_work_dir(getattr(args, "work_dir", None))
    # 工具边界与审批共用同一 [permissions].rules。
    from deeparche.product.orch.approval import build_rules as _build_permission_rules
    _permission_cfg = _build_permission_rules(_wd)
    _permission_rules = _permission_cfg["rules"]

    def _ctx_emit(text: str) -> None:
        em(text, "info")

    # **当前会话 id 的活取值**（2026-10-13 修接线——此前读错了对象）：
    # 会话级工具状态（todo/goal）需要"这个回合属于哪个会话"。此前经
    # `ctx_ref["ctx"]`（= ContextManager，供 persistent 用）取 `current_session_id`
    # ⇒ 该属性不存在 ⇒ **恒 None ⇒ 工具永远退回内存**（真实 CLI 实测：todo 调用成功
    # 但 `.state/todo.json` 从未落盘）。
    #
    # 两态（两个容器槽，语义各自明确；**已用红/绿实测证明覆盖全部 CLI 路径**）：
    # - 交互 REPL 与 `--exec` 脚本：`ctx_ref["command_ctx"].current_session_id`
    #   —— **命令唯一真源**（`/new` `/fork` `/sessions resume` 都改它；脚本模式下
    #   `command_ctx` 在进入 `_run_plan` **之前**已创建 ⇒ 同样覆盖，
    #   `/sessions resume all X` 后立即跟随；红证：把它置空 ⇒ `/goal status` 报"（无目标）"
    #   且落点指向装配期会话）；
    # - `--task` 单任务路径：不经 command_ctx（在它之前执行）⇒ 回退装配期值
    #   `ctx_ref["session_id"]`；该路径一次只跑一个回合，装配值即正确值。
    def _live_session_id() -> str | None:
        ctx = ctx_ref.get("command_ctx")
        sid = getattr(ctx, "current_session_id", None) if ctx is not None else None
        return str(sid or ctx_ref.get("session_id") or "") or None

    # 沙箱解析（F25B：只读配置文件 [sandbox].mode；运行期命令可覆盖）
    sandbox_cfg = (toml_config.get("sandbox", {})
                   if isinstance(toml_config, dict) else {})
    sandbox_mode = sandbox_cfg.get("mode", "auto")
    # 失败策略（批 A 2026-09-18——sandbox_policy 单源；CLI 默认 fallback=
    # 可见降级继续可用；显式 [sandbox].failure="raise" 则 fail fast）。
    # 注：max_capability_level/failure 现在**总是**从 toml 读取（此前
    # [sandbox].mode 覆盖时整节被忽略——策略键不应随 mode 开关丢失）
    from deeparche.product.orch.sandbox_policy import (
        build_sandbox as _build_sandbox,
        resolve_sandbox_env_whitelist as _resolve_env_wl,
        resolve_sandbox_failure as _resolve_failure,
        resolve_sandbox_limits as _resolve_sb_limits,
    )
    _sandbox_failure = _resolve_failure(sandbox_cfg, face_default="fallback",
                                        where="CLI [sandbox].failure")
    # 子进程环境变量白名单 + 执行/容器限额（2026-10-19——此前产品路径不可达）
    _sandbox_env_wl = _resolve_env_wl(toml_config)
    _sandbox_limits = _resolve_sb_limits(toml_config)
    from deeparche.product.tools.registry import register_product_tools as _reg_all

    def _make_runner(mode: str):
        return _build_sandbox(
            mode=mode, work_dir=_wd,
            max_capability_level=sandbox_cfg.get("max_capability_level", "write"),
            failure=_sandbox_failure,
            warn=lambda msg: em(f"  {msg}", "warn"),
            env_whitelist=_sandbox_env_wl,
            limits=_sandbox_limits,
        )

    #: 产品工具面**自己的**工具名（F3 2026-10-13）：子实例装配要按子实例重注册，
    #: 而 `ToolRegistry` 同名再注册会打印重复告警 ⇒ 先移除再注册。首次注册时采集
    #: （重建时无新增，并集不会清空）。
    _product_names: set[str] = set()
    # CLI 主实例的进程归属：同一 CLI 进程内 /new /sessions resume 共享（切会话不丢
    # 常驻进程）；子实例用自己的 session_id（B2 2026-10-21）。
    _cli_process_owner = f"cli:{os.getpid()}"

    def _register_into(registry, *, session_id_getter, context_getter,
                       sandbox_runner, process_owner, strict: bool = False,
                       startup_policy: bool = True) -> None:
        """**唯一注册路径**（主实例与子实例共用——只换"实例绑定"取值）。

        F3（2026-10-13）：子实例的产品工具面必须按**子实例**装配（会话 id + 上下文），
        否则会话级工具状态落进父会话。两条路径共用本函数 ⇒ "同一套工具面"是结构保证。
        startup_policy=True = 使用启动 effective policy（global + start agent）；
        False = 仅全局 `[tools.policy]`（子实例由视图层叠自己的类型策略；
        per-state 注册由 Phase 3 统一）。
        """
        _product_names.update(_reg_all(
            registry, work_dir=_wd,
            policy=(policy if startup_policy else None),
            tools_config=tools_cfg, media_exts=media_exts,
            sandbox_runner=sandbox_runner,
            persistent_context_getter=context_getter,
            session_id_getter=session_id_getter,
            process_owner=process_owner,
            permission_rules=_permission_rules,
            emit=_ctx_emit,
            strict=strict))

    def _register_builtin_tools(registry) -> None:
        sandbox_runner = _make_runner(sandbox_mode)
        # `sandbox:` 行不再在此打印（item 2 2026-10-20）：模式经 `ctx_ref` 暴露，
        # 启动台统一呈现；重载期由调用方打印。
        # /sandbox 运行期切换钩子（2026-10-02——与工作区重载 reload_workspace 同构）：
        # 重建沙箱（sandbox_policy 单源）+ 工具面**同名幂等重注册**
        # （ToolRegistry 同名覆盖语义——新定义生效）；状态经 ctx_ref 共享。
        # 子实例装配读同一槽（`sandbox_runner`）⇒ 切换后子实例也用新后端。
        ctx_ref["sandbox_mode"] = sandbox_mode
        ctx_ref["sandbox_runner"] = sandbox_runner
        # 模式来源（OUT-000240 `/sandbox status`）：toml > fallback。
        # 启动装配期唯一可知处（命令层不再猜测来源）。
        ctx_ref["sandbox_source"] = (
            "[sandbox].mode" if sandbox_cfg.get("mode") else "fallback:auto")

        def _rebuild_sandbox(mode: str) -> dict:
            new_runner = _make_runner(mode)
            # S2（OUT-000242）：master 同名重注册 + 视图重建是**一个事务**；
            # 任一失败都恢复旧注册表（view 失败 → 旧 shell 闭包不能留在 master）。
            snapshot = registry.snapshot()
            try:
                _register_into(registry, session_id_getter=_live_session_id,
                               context_getter=lambda: ctx_ref["ctx"],
                               sandbox_runner=new_runner,
                               process_owner=_cli_process_owner,
                               strict=True)
                # **执行视图跟随**（OUT-000240 D）：master 重注册只改了构建源；
                # 当前模型工具视图是 `agent_tools_view` 克隆 ⇒ 必须从 master 重建，
                # 否则 `/sandbox mode` 显示已切换、真实 shell 仍走旧 runner。
                # 不重装配 harness / 不新建会话 / 不触碰 EventLog 与存储。
                # 顺序（OUT-000241）：先重建视图；失败时**不发布** ctx_ref 新状态。
                view = None
                cmd_ctx = ctx_ref.get("command_ctx")
                preset = (getattr(cmd_ctx, "start_preset", None)
                          if cmd_ctx is not None else None)
                if cmd_ctx is not None and preset is not None:
                    from deeparche.product.tools.policy import effective_policy
                    _policy = effective_policy(
                        tools_cfg, getattr(preset, "tool_policy", None),
                        agent_source=f"智能体预设 {preset.name!r}")
                    comps = getattr(cmd_ctx, "components", None)
                    builder = getattr(comps, "capability_builder", None)
                    if builder is not None:
                        # 0.50.0 Phase 3：定义池重注册 -> scoped 重建
                        cap = builder.build(
                            preset, _policy, base=registry,
                            load_preset_tools=False)
                        view = cap.registry
                        try:
                            comps.capability_set = cap
                            comps.tools = view
                            _hr = getattr(comps, "hot_reload_manager", None)
                            if _hr is not None:
                                _hr.bind_registry(view)
                        except Exception:                # noqa: BLE001
                            pass
                    else:
                        from deeparche.product.orch.agents import agent_tools_view
                        view = agent_tools_view(
                            registry, preset, policy=_policy)
            except Exception:
                registry.restore(snapshot)
                raise
            # ---- commit（视图构建成功后才发布）---------------------------
            ctx_ref["sandbox_mode"] = mode
            ctx_ref["sandbox_runner"] = new_runner
            ctx_ref["sandbox_source"] = "运行期命令（已写回 [sandbox].mode）"
            if cmd_ctx is not None and view is not None:
                cmd_ctx.tools = view
                if getattr(cmd_ctx, "loop", None) is not None:
                    cmd_ctx.loop.tools = view
            return {"ok": True, "mode": mode,
                    "runner": type(new_runner).__name__
                              if new_runner is not None else None,
                    # 命令层用它同步 `ctx.sandbox_runner`（status 的 effective 真源）
                    "runner_object": new_runner,
                    # 命令层用它同步 `ctx.tools` / `loop.tools`（服务面同源）
                    "view": view}

        ctx_ref["rebuild_sandbox"] = _rebuild_sandbox
        # 内置工具全集（2026-08-04 单一事实源——product/tools/registry.py：
        # CLI/TUI 共用；shell 单一注册：沙箱可用 → 沙箱版，否则 → 直连版）
        # 2026-09-16（U2 单源）：persistent 工具族不再在本处单独注册——
        # 收归 register_product_tools（persistent_context_getter 注入；
        # 服务面同源注册）；context 经 ctx_ref 容器延迟绑定（装配后填充）
        _register_into(registry, session_id_getter=_live_session_id,
                       context_getter=lambda: ctx_ref["ctx"],
                       sandbox_runner=sandbox_runner,
                       process_owner=_cli_process_owner)

    def _assemble_child_tools(registry, *, session_id: str, context: Any) -> None:
        """**子实例产品工具面装配**（F3/R1——`SubAgentDeps.child_tools_assembler`）。

        与主实例**同一注册路径**，只把"实例绑定"换成子实例：会话 id = 子实例自己的
        （`sub-…`）、上下文 = 子实例的 `ContextManager`（`persistent` 等 agent 级状态
        也归子实例）。沙箱 / 工作区 / 媒体 / limits 与主实例同源（同一工作区）。

        平台已把**父视图全量**克隆进来（MCP / skills / 用户工具都在）⇒ 本处只覆盖
        产品自己那套（先移除同名，避免 `ToolRegistry` 的重复注册告警）。
        """
        for name in _product_names:
            registry.unregister(name)
        _register_into(registry, session_id_getter=lambda: session_id,
                       context_getter=lambda: context,
                       sandbox_runner=ctx_ref.get("sandbox_runner"),
                       process_owner=session_id,
                       startup_policy=False)

    return _register_builtin_tools, _assemble_child_tools


def _discover_start_preset(args, toml_config: dict, *, emit: Any = None):
    """智能体预设发现与启动预设解析（原 main 1822-1857 段）。

    Returns:
        (agent_presets, default_preset, start_preset_name, start_preset)；
        未找到预设时反馈错误并返回 None（原 return 语义）。
    """
    em = _make_emitter(emit)
    from deeparche.product.orch.agents import AgentCatalog
    from deeparche.product.orch.config_compose import (
        resolve_agent_directory_settings,
    )
    _agent_settings = resolve_agent_directory_settings(toml_config)
    agent_presets = AgentCatalog.discover(
        resolve_work_dir(getattr(args, "work_dir", None)),
        # 2026-08-16（发现机制明确化）：toml [agents] directories 显式
        # 声明追加（默认只扫 cwd/.deeparche/agents + 用户级锚定）；
        # replace 时只扫声明目录（include_defaults=False）。
        extra_dirs=list(_agent_settings.values),
        include_defaults=_agent_settings.include_defaults,
    )
    # 0.50.0 D18：Catalog 是唯一权威——内置 code 同样来自 product/agents；
    # 缺失即 fail-visible（不再合成伪预设/菜单项）。
    start_preset_name = args.agent or "code"
    if start_preset_name not in agent_presets:
        _avail = list(agent_presets.keys()) or ["（无可用预设）"]
        em(f"Error: 未找到智能体预设: {start_preset_name}"
           f"（可用: {', '.join(_avail)}）", "err")
        return None
    start_preset = agent_presets[start_preset_name]
    default_preset = agent_presets.get("code") or start_preset
    return agent_presets, default_preset, start_preset_name, start_preset
