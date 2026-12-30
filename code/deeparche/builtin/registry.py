"""通用内置工具全集注册（2026-08-04——单一事实源，防工具漂移）。

2026-11-21（OUT-000388）：拆出**逻辑包注册描述**。builtin 只负责“有哪些
内置工具包 + 如何注册这些工具”，不 import product、不产生 RegistrationUnit、
不读取/解释 `[tools.policy]`。产品层负责把本模块的包描述适配成
RegistrationUnit 并执行统一 admission。

平台零约定（S3 2026-09-12）：本模块不注册任何依赖本地级目录约定的工具
（memory/persistent/skills 等由装配方经产品注册器或回调查询注入——见
product/tools/registry.py）。工具输出落盘目录（dump_dir）与工具默认值
（limits）经装配方显式传入（None = 可见截断/单源默认——平台不发明目录）。

职责：builtin 层（依赖 core 的 ToolRegistry——orch 不依赖 builtin 约束保持）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from deeparche.core.command_grammar import CommandResult
from deeparche.core.tools import CommandDef, ToolRegistry
from deeparche.builtin.limits import ToolLimits


@dataclass(frozen=True)
class BuiltinPackageSpec:
    """内置逻辑包的静态描述（不是 RegistrationUnit）。"""

    name: str
    tools: tuple[str, ...]
    commands: tuple[str, ...] = ()
    config_requires: tuple[str, ...] = ()


#: builtin 包顺序即传统注册顺序（schema 最终按名称排序，顺序不影响哈希）。
BUILTIN_PACKAGES: tuple[BuiltinPackageSpec, ...] = (
    BuiltinPackageSpec(
        "file", ("read", "write", "edit", "grep", "glob")),
    BuiltinPackageSpec("shell", ("shell_execute", "shell_manual")),
    BuiltinPackageSpec(
        "process", ("process_start", "process_status", "process_output",
                    "process_stop")),
    BuiltinPackageSpec(
        "web", ("webfetch", "webfetch_mutate", "web_search"),
        config_requires=("webfetch", "websearch")),
    BuiltinPackageSpec("repo_map", ("repo_map",)),
    BuiltinPackageSpec("todo", ("todo",), commands=("/todo",)),
    BuiltinPackageSpec("memory", ("memory", "memory_docs")),
    BuiltinPackageSpec(
        "persistent",
        ("persistent_list", "persistent_add", "persistent_remove"),
        commands=("/persistent",)),
    BuiltinPackageSpec(
        "subagent",
        ("subagent", "subagent_list", "subagent_status", "subagent_session",
         "subagent_wait", "subagent_steer", "subagent_cancel",
         "subagent_cancel_all", "subagent_update", "subagent_remove",
         "subagent_delete"),
        commands=("/subagent",)),
    BuiltinPackageSpec(
        "skills",
        ("skill_list", "skill_search", "skill_get", "skill_count",
         "skill_changes"),
        commands=("/skills",)),
    BuiltinPackageSpec(
        "mcp", ("mcp_find", "mcp_list", "mcp_changes", "mcp_restart"),
        commands=("/mcp",)),
    BuiltinPackageSpec("model_info", ("model_info",)),
)

BUILTIN_PACKAGE_BY_NAME = {spec.name: spec for spec in BUILTIN_PACKAGES}


def register_global_commands(registry: Any) -> None:
    """注册不属于任何逻辑包的全局命令（禁用包也不消失）。"""
    from deeparche.core.command_grammar import G
    registry.add_command(CommandDef(
        "/tools",
        "列出已注册工具（当前视图——名称 + 描述）",
        _cmd_tools, grammar=G(),
    ))
    registry.add_command(CommandDef(
        "/notices",
        "查看启动期工具冲突/跳过/配置通知",
        _cmd_notices, grammar=G(),
    ))


def register_builtin_package(
    name: str,
    registry: Any,
    work_dir: str,
    *,
    tools_config: dict | None = None,
    websearch_provider: Any = None,
    media_exts: frozenset | None = None,
    sandbox_runner: Any = None,
    dump_dir: str | None = None,
    limits: ToolLimits | None = None,
    state_getter: Any = None,
    memory_backends: Any = None,
    memory_doc_roots: Any = None,
    process_owner: str | Callable[[], str] | None = None,
    permission_rules: Any = (),
    persistent_context_getter: Any = None,
    emit: Any = None,
    subagent_registrar: Callable[..., Any] | None = None,
    skill_registrar: Callable[..., Any] | None = None,
    mcp_registrar: Callable[..., Any] | None = None,
    model_info_registrar: Callable[..., Any] | None = None,
    subagent_manager: Any = None,
    subagent_state_getter: Any = None,
    skill_manager: Any = None,
    mcp_manager: Any = None,
    model_catalog: Any = None,
    allow_model_change: bool = False,
    snippet_fn: Any = None,
    inject_messages: Any = None,
    text_encodings: tuple[str, ...] = (),
) -> None:
    """按逻辑包注册内置工具（产品适配层与 register_generic_tools 共用）。

    `register_generic_tools` 保持原有完整入口；本函数是分组注册实现。
    需要外部对象（manager/provider/callback）的包由调用方显式注入；缺失时
    该包不注册，不猜测、不伪造依赖。
    """
    cfg = tools_config or {}
    lim = limits if limits is not None else ToolLimits()

    if name == "file":
        from deeparche.builtin.file_tools import register_file_tools
        file_cfg = cfg.get("file") or {}
        if not isinstance(file_cfg, dict):
            file_cfg = {}
        register_file_tools(registry, work_dir, file_config=file_cfg,
                            media_exts=media_exts, dump_dir=dump_dir,
                            limits=lim)
        return
    if name == "shell":
        from deeparche.builtin.shell_tool import register_shell_tool
        from deeparche.builtin.shell_manual import register_shell_manual
        register_shell_tool(registry, work_dir, sandbox=sandbox_runner,
                            dump_dir=dump_dir, limits=lim,
                            permission_rules=permission_rules)
        register_shell_manual(registry)
        return
    if name == "process":
        from deeparche.builtin.process_tool import register_process_tools
        register_process_tools(registry, work_dir, dump_dir=dump_dir,
                               limits=lim, sandbox=sandbox_runner,
                               owner=process_owner,
                               permission_rules=permission_rules)
        return
    if name == "web":
        from deeparche.builtin.webfetch_tool import register_webfetch_tool
        register_webfetch_tool(registry, work_dir=work_dir,
                               dump_dir=dump_dir, limits=lim)
        if websearch_provider is not None:
            from deeparche.builtin.websearch_tool import register_web_search_tool
            register_web_search_tool(
                registry, websearch_provider, work_dir=work_dir,
                dump_dir=dump_dir, limits=lim)
        return
    if name == "repo_map":
        from deeparche.builtin.repo_map import register_repo_map_tool
        # 编码策略由 product 解析 [tools.file] 后显式注入——builtin 不读 TOML。
        register_repo_map_tool(registry, work_dir, limits=lim,
                               tools_config=tools_config,
                               text_encodings=text_encodings)
        return
    if name == "todo":
        from deeparche.builtin.todo_tool import register_todo_tool
        register_todo_tool(registry, state_getter=state_getter, limits=lim)
        return
    if name == "memory":
        from deeparche.builtin.memory_docs_tool import register_memory_docs_tool
        from deeparche.builtin.memory_tool import register_memory_tool
        register_memory_tool(registry, record_backends=memory_backends,
                             limits=lim)
        register_memory_docs_tool(registry, doc_roots=memory_doc_roots,
                                  limits=lim)
        return
    if name == "persistent":
        from deeparche.builtin.persistent_tool import register_persistent_tools
        if persistent_context_getter is None:
            return
        register_persistent_tools(
            registry, context_getter=persistent_context_getter,
            max_tokens=int(lim.persistent_max_tokens),
            total_max_tokens=int(lim.persistent_total_max_tokens),
            emit=emit)
        return
    if name == "subagent":
        from deeparche.builtin.subagent_tool import register_subagent_tool
        if subagent_registrar is not None:
            subagent_registrar(registry)
            return
        if subagent_manager is None:
            return
        # base-only 路径：无 product 时以 per-scope InMemoryStateStore 运行
        # 11 工具 + 4 原生命令（不共享全局 store）。
        if subagent_state_getter is None:
            from deeparche.core.state import InMemoryStateStore
            _scope_state = InMemoryStateStore()
            subagent_state_getter = lambda: _scope_state  # noqa: E731
        register_subagent_tool(
            registry, subagent_manager,
            state_getter=subagent_state_getter, limits=lim,
            snippet_fn=snippet_fn, inject_messages=inject_messages)
        return
    if name == "skills":
        from deeparche.builtin.skills import register_skill_tools
        if skill_registrar is not None:
            skill_registrar(registry)
            return
        if skill_manager is not None:
            register_skill_tools(registry, skill_manager)
        return
    if name == "mcp":
        from deeparche.builtin.mcp import register_mcp_tools
        if mcp_registrar is not None:
            mcp_registrar(registry)
            return
        if mcp_manager is not None:
            register_mcp_tools(registry, mcp_manager)
        return
    if name == "model_info":
        from deeparche.builtin.model_info_tool import register_model_info_tool
        if model_info_registrar is not None:
            model_info_registrar(registry)
            return
        if model_catalog is not None:
            register_model_info_tool(
                registry, model_catalog, allow_model_change,
                page_size=int(lim.model_info_page_size))
        return
    raise ValueError(f"未知 builtin package: {name!r}")


def register_generic_tools(
    registry,
    work_dir: str,
    *,
    tools_config: dict | None = None,
    websearch_provider: Any = None,
    media_exts: frozenset | None = None,
    sandbox_runner: Any = None,
    dump_dir: str | None = None,
    limits: ToolLimits | None = None,
    state_getter: Any = None,
    process_owner: str | Callable[[], str] | None = None,
    permission_rules: Any = (),
    text_encodings: tuple[str, ...] = (),
) -> None:
    """注册通用内置工具（file/shell/process/web/repo_map/todo/memory/memory_docs）。

    参数形式（2026-09-10 放宽）：work_dir 为位置或关键字参数
    （register_generic_tools(registry, work_dir) 与 work_dir=... 等价）；
    其余参数 keyword-only。

    shell 单一注册语义（2026-08-05 修复——此前双注册同名覆盖：
    沙箱版先注册、直连版后注册覆盖——沙箱从未生效。同名只能有一个，
    "双注册兜底"是错误设计——create_sandbox 已内置回落（无 Docker →
    SubprocessSandbox），无需直连兜底）：
        sandbox_runner 非 None → 只注册沙箱版（shell 经沙箱执行）
        sandbox_runner 为 None → 只注册直连版（shell 直连 subprocess）

    2026-11-21：本函数继续作为公共完整入口；内部按逻辑包调用同一组注册
    实现，保证 package adapter 与直接调用 shared 同一代码路径。
    """
    common = dict(
        tools_config=tools_config,
        websearch_provider=websearch_provider,
        media_exts=media_exts,
        sandbox_runner=sandbox_runner,
        dump_dir=dump_dir,
        limits=limits,
        state_getter=state_getter,
        process_owner=process_owner,
        permission_rules=permission_rules,
        text_encodings=text_encodings,
    )
    for package in ("file", "shell", "process", "web", "repo_map",
                    "todo", "memory"):
        register_builtin_package(package, registry, work_dir, **common)
    register_global_commands(registry)


def _cmd_tools(ctx: Any, arg: str) -> CommandResult:
    """列出当前 scoped 工具视图 + 该视图的 PackageCatalog 包/来源/状态。

    0.50.0 Phase 4（D26）：handler 只读当前 scoped registry（`ctx.tools`），
    不回落 master/定义池——命令层与能力视图同一来源。
    """
    tools = getattr(ctx, "tools", None)
    if tools is None:
        return CommandResult.ok_result()
    catalog = getattr(tools, "_dach_package_catalog", None)
    rows = []
    if catalog is not None:
        try:
            rows = catalog.snapshot()
        except Exception:  # noqa: BLE001 —— 诊断面不阻断 /tools
            rows = []
    if rows:
        ctx.emit(f"  包目录（{len(rows)} 个）:", "dim")
        for row in rows:
            req = ",".join(row.get("config_requires") or ()) or "-"
            ctx.emit(
                f"  - {row.get('package_ref')} [{row.get('status')}] "
                f"category={row.get('category')} source={row.get('source')} "
                f"config_requires={req}", "info")
    items = [f"- {t.name}: {(t.description or '')[:60]}"
             for t in sorted(tools.list_all(), key=lambda x: x.name)]
    if not items:
        ctx.emit("  当前无可用工具", "dim")
        return CommandResult.ok_result()
    ctx.emit(f"  已注册工具（{len(items)} 个）:", "dim")
    for line in items:
        ctx.emit(f"  {line}", "info")
    return CommandResult.ok_result()


def _cmd_notices(ctx: Any, arg: str) -> CommandResult:
    """展示 RuntimeNotice（不进入 build_messages/tools schema）。"""
    tools = getattr(ctx, "tools", None)
    notices = list(getattr(tools, "runtime_notices", []) or [])
    if not notices:
        ctx.emit("  无工具注册通知", "dim")
        return CommandResult.ok_result()
    ctx.emit(f"  工具注册通知（{len(notices)} 条）:", "dim")
    for notice in notices:
        ctx.emit(f"  {notice.format()}",
                 "warning" if notice.severity != "error" else "err")
        if getattr(notice, "detail", ""):
            ctx.emit(f"    {notice.detail}", "dim")
    return CommandResult.ok_result()
