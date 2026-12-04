"""scoped registry 构建（0.50.0 Phase 3——DEC-000099 D19/D20a/D26）。

职责边界：
- 每个 agent 状态（startup / switch / resume / subagent / hot reload）用
  effective policy 构建**一份 scoped registry**；
- master 只作定义池/诊断面：scoped 从定义池复制静态包，再按包级准入过滤；
- 运行时包（mcp/skills/subagent/model_info）走同一 `RuntimePackage` 契约
  物化：拒绝 -> 整包不注册/不物化；准入 -> 完整工具 + 命令；
- always-on 命令层（/tools /notices + 业务命令）不参与 [tools.policy]，与
  包命令同属**同一个** scoped registry，不新开第二命令表。

本模块是 product/tools 层的唯一 scoped 构建入口；调用方不得自行 clone +
拼命令（那会形成第二 resolver）。
"""
from __future__ import annotations

import dataclasses
import os
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from deeparche.core.tools import ToolRegistry
from deeparche.product.tools.namespace import (
    PackageCatalog,
    PackageEntry,
    PackageRef,
    PackageFilterRegistry,
    attach_package_catalog,
    package_catalog,
)
from deeparche.product.tools.policy import (
    PolicySpec,
    resolve_tool_view,
    warn_unknown_tools,
)

#: 运行时包（依赖运行期 manager/回调；不复制定义池里的同名工具）
RUNTIME_PACKAGE_REFS: tuple[str, ...] = (
    "builtin:skills", "builtin:subagent", "builtin:mcp", "builtin:model_info")


def _builtin_specs() -> dict[str, Any]:
    from deeparche.builtin.registry import BUILTIN_PACKAGE_BY_NAME
    return BUILTIN_PACKAGE_BY_NAME


def resolve_preset_tool_roots(preset: Any, work_dir: str, *,
                              base_dir: str | None = None
                              ) -> tuple[str, ...]:
    """active preset 的 `tools` 清单 → 绝对路径（唯一解析实现）。

    基准：`preset.path` > `preset.base_dir` > `base_dir` > `work_dir`
    （与 `_load_preset_tools` 的装配解析同源）。返回空元组 = 该 preset
    未声明 agent 工具根。
    """
    specs = list(getattr(preset, "tools", None) or ())
    if not specs:
        return ()
    base = (getattr(preset, "path", None)
            or getattr(preset, "base_dir", None)
            or base_dir
            or work_dir)
    base_str = str(base or work_dir)
    return tuple(
        spec if os.path.isabs(str(spec)) else str(Path(base_str) / str(spec))
        for spec in specs)


def runtime_package_specs() -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """运行期包的声明工具/命令（policy 拒绝时整包剔除的判据）。"""
    specs = _builtin_specs()
    return {
        ref.split(":", 1)[1]: (tuple(specs[ref.split(":", 1)[1]].tools),
                               tuple(specs[ref.split(":", 1)[1]].commands))
        for ref in RUNTIME_PACKAGE_REFS
        if ref.split(":", 1)[1] in specs
    }


def _entry_ref(entry: PackageEntry) -> PackageRef:
    return PackageRef.parse(entry.package_ref)


def _denied_names(
        policy: PolicySpec,
        entries: Iterable[PackageEntry],
) -> tuple[set[str], set[str], set[str]]:
    """策略拒绝的包 -> (tools, commands, package refs)。"""
    denied_tools: set[str] = set()
    denied_commands: set[str] = set()
    denied_refs: set[str] = set()
    for entry in entries:
        ref = _entry_ref(entry)
        if not policy.denial_reason(ref):
            continue
        denied_refs.add(str(ref))
        denied_tools.update(entry.tools)
        denied_commands.update(entry.commands)
    for name, (tools, commands) in runtime_package_specs().items():
        ref = PackageRef.parse(f"builtin:{name}")
        if not policy.denial_reason(ref):
            continue
        denied_refs.add(str(ref))
        denied_tools.update(tools)
        denied_commands.update(commands)
    return denied_tools, denied_commands, denied_refs


def _runtime_names() -> tuple[set[str], set[str]]:
    tools: set[str] = set()
    commands: set[str] = set()
    for pkg_tools, pkg_commands in runtime_package_specs().values():
        tools.update(pkg_tools)
        commands.update(pkg_commands)
    return tools, commands


def _shared_registry_state(source: ToolRegistry, target: ToolRegistry) -> None:
    """scoped registry 与定义池共享的会话级接线（不是工具内容）。"""
    for attr in ("grant_registry", "lease_registry", "process_host",
                 "context_getter", "inject_messages", "cost_getter"):
        if hasattr(source, attr):
            try:
                setattr(target, attr, getattr(source, attr))
            except Exception:                               # noqa: BLE001
                pass
    try:
        target.runtime_notices = list(
            getattr(source, "runtime_notices", []) or [])
    except Exception:                                       # noqa: BLE001
        pass


@dataclass
class RuntimeScope:
    """运行时包物化上下文（registry + effective policy + 当前 agent）。"""

    registry: ToolRegistry
    policy: PolicySpec
    preset: Any = None
    session_id: str = ""
    context: Any = None
    builder: Any = None


@dataclass
class RuntimePackage:
    """运行时包契约（DEC-000099 D20a）。

    register: 工具/命令注册（注册到 scope.registry）
    activate: 运行期资源物化（MCP connect / manager）；返回值由 builder 保存
    teardown: 运行期资源回收（MCP disconnect）
    """

    package_ref: PackageRef
    tools: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    register: Callable[[RuntimeScope], None] | None = None
    activate: Callable[[RuntimeScope], Any] | None = None
    teardown: Callable[[RuntimeScope], None] | None = None


@dataclass
class CapabilitySet:
    """一个 agent 状态的能力集（scoped registry 单源）。"""

    registry: ToolRegistry
    policy: PolicySpec
    preset: Any = None
    denied_packages: tuple[str, ...] = ()
    catalog: PackageCatalog = field(default_factory=PackageCatalog)
    activations: dict[str, Any] = field(default_factory=dict)
    mcp_manager: Any = None
    mcp_results: tuple[tuple[str, bool, str], ...] = ()


class CapabilitySetBuilder:
    """按 effective config + effective policy 构建 scoped registry。

    `definition_pool` 只提供**定义**（全量工具/包命令）；本类按包级准入
    剔除整包，再按工具级 only/exclude 收窄，并把运行时包物化进同一张表。
    """

    def __init__(
        self,
        definition_pool: ToolRegistry,
        *,
        work_dir: str,
        tools_config: dict | None = None,
        base_dir: str | None = None,
        always_on_commands: Iterable[Callable[[ToolRegistry], None]] = (),
        skill_tool_register: Callable[[Any, Any], None] | None = None,
        skill_manager: Any = None,
        subagent_tool_register: Callable[[Any, Any], None] | None = None,
        subagent_manager: Any = None,
        mcp_factory: Callable[[Any], Any] | None = None,
        mcp_servers: Iterable[dict] | None = None,
        mcp_server_builder: Callable[[dict], Any] | None = None,
        mcp_state: dict | None = None,
        runtime_packages: Iterable[RuntimePackage] = (),
        source: str = "[tools.policy]",
        tool_source_manager: Any = None,
    ) -> None:
        self.definition_pool = definition_pool
        self.work_dir = str(work_dir)
        self.tools_config = tools_config or {}
        self.base_dir = str(base_dir or work_dir)
        self.always_on_commands = tuple(always_on_commands or ())
        self.skill_tool_register = skill_tool_register
        self.skill_manager = skill_manager
        self.subagent_tool_register = subagent_tool_register
        self.subagent_manager = subagent_manager
        self.mcp_factory = mcp_factory
        self.mcp_servers = list(mcp_servers or [])
        self.mcp_server_builder = mcp_server_builder
        self.mcp_state = mcp_state if mcp_state is not None else {}
        self._mcp_results: list[tuple[str, bool, str]] = []
        self.runtime_packages = list(runtime_packages or ())
        self.source = source
        # P2a：tools manager 的 active agent 根聚合（master 只作定义池；
        # 这里不持有/不新建 registry，只登记 owner/scope）。
        self.tool_source_manager = tool_source_manager
        self._packages = self._build_runtime_packages()

    # ------------------------------------------------------------ packages
    def _build_runtime_packages(self) -> list[RuntimePackage]:
        specs = _builtin_specs()
        packages: list[RuntimePackage] = []
        seen = set()

        def add(name: str, *, register=None, activate=None, teardown=None):
            spec = specs.get(name)
            if spec is None:
                return
            ref = PackageRef.parse(f"builtin:{name}")
            packages.append(RuntimePackage(
                package_ref=ref, tools=tuple(spec.tools),
                commands=tuple(spec.commands),
                register=register, activate=activate, teardown=teardown))
            seen.add(name)

        # skills：工具族由展示层回调注册（manager 由调用方持有）
        if self.skill_manager is not None and self.skill_tool_register is not None:
            add("skills",
                register=lambda scope: self._register_skills(scope))

        # subagent / model_info：各自包只注册**自己**的工具（同一产品回调
        # 内部会注册两族——这里按包用策略代理隔离，避免 subagent 包把
        # model_info 误注册；child scope 的 late-bound provider 同理）。
        if self.subagent_manager is not None and self.subagent_tool_register:
            add("subagent", register=lambda scope: self._register_runtime_package(
                scope, "subagent"))
            add("model_info", register=lambda scope: self._register_runtime_package(
                scope, "model_info"))

        # mcp：连接/注册随包；拒绝 -> 不连接
        if self.mcp_factory is not None or self.mcp_state.get("manager") is not None:
            add("mcp",
                activate=lambda scope: self._materialize_mcp(scope),
                teardown=lambda scope: self._teardown_mcp(scope))

        for pkg in self.runtime_packages:
            if pkg.package_ref.locator in seen:
                continue
            packages.append(pkg)
        return packages

    def _register_skills(self, scope: RuntimeScope) -> None:
        if self.skill_tool_register is None or self.skill_manager is None:
            return
        self.skill_tool_register(scope.registry, self.skill_manager)

    def _register_runtime_package(self, scope: RuntimeScope,
                                  package: str) -> None:
        """按包注册 subagent/model_info（各自包只得到自己的工具/命令）。

        产品回调 `subagent_tool_register` 是同族回调（内部注册两族）；这里
        用 PackageFilterRegistry 把**非本包**的注册副作用挡掉——包级准入
        已在 build 循环判定；本方法只负责"这个包注册面 == 这个包的工具"。
        """
        if self.subagent_tool_register is None or self.subagent_manager is None:
            return
        flag = f"_subagent_registered_{package}"
        if getattr(scope, flag, False):
            return
        setattr(scope, flag, True)
        specs = _builtin_specs()
        allowed_tools: set[str] = set()
        allowed_commands: set[str] = set()
        for spec in specs.values():
            allowed_tools.update(spec.tools)
            allowed_commands.update(spec.commands)
        blocked_tools: set[str] = set()
        blocked_commands: set[str] = set()
        for name in ("subagent", "model_info"):
            if name == package:
                continue
            spec = specs.get(name)
            if spec is None:
                continue
            blocked_tools.update(spec.tools)
            blocked_commands.update(spec.commands)
        proxy = PackageFilterRegistry(
            scope.registry,
            blocked_tools=blocked_tools,
            blocked_commands=blocked_commands,
            strict=True,
            allowed_tools=allowed_tools,
            allowed_commands=allowed_commands,
        )
        self.subagent_tool_register(proxy, self.subagent_manager)

    def _materialize_mcp(self, scope: RuntimeScope) -> Any:
        ref = PackageRef.parse("builtin:mcp")
        if not scope.policy.admit_package(ref):
            self._teardown_mcp(scope)
            return None
        self._mcp_results = []
        mgr = self.mcp_state.get("manager")
        if mgr is None:
            if self.mcp_factory is None:
                return None
            mgr = self.mcp_factory(scope.registry)
            self.mcp_state["manager"] = mgr
        else:
            rebind = getattr(mgr, "rebind_registry", None)
            if callable(rebind):
                rebind(scope.registry)
            from deeparche.builtin.mcp import register_mcp_tools
            register_mcp_tools(scope.registry, mgr)
        self._sync_mcp_servers(scope, mgr)
        return mgr

    def _sync_mcp_servers(self, scope: RuntimeScope, mgr: Any) -> None:
        """MCP manager 聚合入口：global + active agent（失活 agent scope 清理）。

        P2a：聚合逻辑归属 `MCPManager.aggregate_configs`（manager 级唯一入口），
        builder 只提供"本次 global 是否已同步 + 当前 active scope"；不再在
        builder 里维护第二份 scope 清理循环。
        """
        build = self.mcp_server_builder
        if build is None:
            from deeparche.orch.bootstrap import build_mcp_server_config as build
        preset = scope.preset
        name = str(getattr(preset, "name", "") or "")
        current = f"agent:{name}" if name else "agent:"
        preset_servers = list(getattr(preset, "mcp", None) or ())
        try:
            results = mgr.aggregate_configs(
                self.mcp_servers, preset_servers,
                agent_scope=current, build=build,
                sync_global=not self.mcp_state.get("global_synced"))
            self.mcp_state["global_synced"] = True
            for item in results or ():
                self._mcp_results.append(tuple(item))
        except Exception as exc:                             # noqa: BLE001
            warnings.warn(
                f"[MCP] 服务器聚合同步失败（保留既有连接）: "
                f"{type(exc).__name__}: {exc}", RuntimeWarning, stacklevel=3)

    def _teardown_mcp(self, scope: RuntimeScope) -> None:
        mgr = self.mcp_state.pop("manager", None)
        self.mcp_state["global_synced"] = False
        if mgr is None:
            return
        try:
            mgr.stop_all()
        except Exception:                                    # noqa: BLE001
            pass

    # ------------------------------------------------------------ build
    def build(self, preset: Any, policy: PolicySpec | None, *,
              base: ToolRegistry | None = None,
              session_id: str = "", context: Any = None,
              load_preset_tools: bool = True,
              exclude_agent_packages: bool | None = None,
              include_runtime: bool = True,
              copy_runtime_definitions: bool = False,
              warn_missing: bool = True) -> CapabilitySet:
        """构建一个 agent 状态的 scoped registry。"""
        spec_policy = policy if policy is not None else PolicySpec()
        if exclude_agent_packages is None:
            exclude_agent_packages = load_preset_tools
        base_registry = base if base is not None else self.definition_pool
        base_catalog = package_catalog(base_registry)
        entries = list(base_catalog.entries.values())
        denied_tools, denied_commands, denied_refs = _denied_names(
            spec_policy, entries)
        runtime_tools, runtime_commands = (
            (set(), set()) if copy_runtime_definitions
            else _runtime_names())

        agent_entries = [
            entry for entry in entries
            if entry.source.startswith("agent_tools/")]
        agent_tools: set[str] = set()
        agent_commands: set[str] = set()
        if exclude_agent_packages:
            for entry in agent_entries:
                agent_tools.update(entry.tools)
                agent_commands.update(entry.commands)

        base_names = [
            name for name in base_registry.names
            if name not in denied_tools
            and name not in runtime_tools
            and name not in agent_tools
        ]
        allowed = resolve_tool_view(spec_policy, base_names)
        registry = base_registry.clone(allow=allowed)
        _shared_registry_state(base_registry, registry)

        # 派生 catalog：静态包保留；agent/运行时包由本次重建重新记录。
        catalog = PackageCatalog()
        for entry in entries:
            if (exclude_agent_packages
                    and entry.source.startswith("agent_tools/")):
                continue
            if (not copy_runtime_definitions
                    and str(entry.package_ref) in RUNTIME_PACKAGE_REFS):
                continue
            reason = spec_policy.denial_reason(entry.package_ref)
            copied = dataclasses.replace(
                entry,
                status=("disabled" if reason else entry.status),
                reason=(reason or entry.reason),
            )
            catalog.entries[str(copied.package_ref)] = copied
        attach_package_catalog(registry, catalog)

        # 命令：包命令随包；always-on（无包归属）恒在；运行时包命令由物化注册。
        owners: dict[str, list[PackageEntry]] = {}
        for entry in entries:
            for command in entry.commands:
                owners.setdefault(command, []).append(entry)
        for command in base_registry.list_commands():
            if command.name in denied_commands:
                continue
            refs = owners.get(command.name, [])
            if (not copy_runtime_definitions
                    and any(str(entry.package_ref) in RUNTIME_PACKAGE_REFS
                            for entry in refs)):
                continue
            if (exclude_agent_packages
                    and any(entry.source.startswith("agent_tools/")
                            for entry in refs)):
                continue
            registry.add_command(command)

        if load_preset_tools and preset is not None:
            self._load_preset_tools(registry, preset, spec_policy)

        scope = RuntimeScope(
            registry=registry, policy=spec_policy, preset=preset,
            session_id=session_id, context=context, builder=self)
        activations: dict[str, Any] = {}
        denied_packages = set(denied_refs)
        for package in (self._packages if include_runtime else ()):
            ref_text = str(package.package_ref)
            if not spec_policy.admit_package(package.package_ref):
                denied_packages.add(ref_text)
                if package.teardown is not None:
                    try:
                        package.teardown(scope)
                    except Exception:                        # noqa: BLE001
                        pass
                continue
            try:
                if package.activate is not None:
                    value = package.activate(scope)
                    activations[ref_text] = value
                if package.register is not None:
                    package.register(scope)
            except Exception as exc:                         # noqa: BLE001
                raise RuntimeError(
                    f"[能力集] 运行时包 {ref_text} 物化失败（整包准入不得"
                    f"残缺）: {type(exc).__name__}: {exc}") from exc

        # 工具级 only/exclude 是**模型视图**：静态工具已在 clone 时过滤；
        # 运行时包工具在本轮物化后同样必须遵守（only=[] = 空集；
        # exclude 胜出），但包命令不随工具级策略隐藏（I3）。
        if warn_missing:
            from types import SimpleNamespace
            known = set(base_registry.names) | set(registry.names)
            warn_unknown_tools(
                spec_policy, SimpleNamespace(names=known), source=self.source)
        allowed_final = spec_policy.allowed_tool_names(registry.names)
        for name in list(registry.names):
            if name not in allowed_final:
                registry.unregister(name)

        # always-on 命令层：/tools /notices + 业务命令；不参与 policy。
        from deeparche.builtin.registry import register_global_commands
        register_global_commands(registry)
        for callback in self.always_on_commands:
            callback(registry)

        if include_runtime:
            from deeparche.product.tools.namespace import (
                record_runtime_package_catalog,
            )
            record_runtime_package_catalog(
                registry, self.tools_config, policy=spec_policy)
        if self.tool_source_manager is not None:
            # 能力集成功构建后才发布 active agent 聚合（失败保持旧账本）。
            if preset is None:
                self.tool_source_manager.set_active_agent("")
            else:
                self.tool_source_manager.set_active_agent(
                    str(getattr(preset, "name", "") or ""),
                    roots=resolve_preset_tool_roots(
                        preset, self.work_dir, base_dir=self.base_dir))
        mcp_manager = activations.get("builtin:mcp")
        return CapabilitySet(
            registry=registry,
            policy=spec_policy,
            preset=preset,
            denied_packages=tuple(sorted(denied_packages)),
            catalog=package_catalog(registry),
            activations=activations,
            mcp_manager=mcp_manager,
            mcp_results=tuple(self._mcp_results),
        )

    def _load_preset_tools(self, registry: ToolRegistry, preset: Any,
                           policy: PolicySpec) -> None:
        resolved = list(resolve_preset_tool_roots(
            preset, self.work_dir, base_dir=self.base_dir))
        if not resolved:
            return
        name = str(getattr(preset, "name", "") or "")
        base_str = str(
            getattr(preset, "path", None)
            or getattr(preset, "base_dir", None)
            or self.base_dir
            or self.work_dir)
        from deeparche.product.orch.tools_loader import load_tool_registrars
        from deeparche.product.tools.namespace import (
            register_user_tool_registrars,
        )
        prefix = f"agent_tools/{name}"
        registrars = load_tool_registrars(
            resolved, base_str, policy=policy, source_prefix=prefix)
        if not registrars:
            return
        register_user_tool_registrars(
            registry, registrars, work_dir=self.work_dir,
            tools_config=self.tools_config, config_scope="scoped",
            source_prefix=prefix, policy=policy)
