"""命令补全体系 —— **端到端检查**（P0-1，2026-10-12）。

为什么需要（用户裁定）：`/goal` 等 4 条命令曾"注册了却漏声明候选源"⇒ 自动补全失效；
`test_completer.py` 的守卫只覆盖它**自己装配**的注册表（业务命令 + 两条 builtin），
**packs 与其余 builtin 族不在内** ⇒ 同类遗漏查不出来。本脚本**独立装配全部能力面**
（业务命令 + builtin 命令族 + **全部 packs**，走真实装载链），逐命令逐
**grammar 节点/flag/source** 扫描候选，把问题在闸门里挡住。

失败条件（任一命中 ⇒ 退出码 1）：
  1. **死声明**：grammar 声明的 source 没有候选（声明是死的）；
  2. **源名越域**：source / flag value_source ∉ `command_args.SOURCES`；
  3. **help 缺字面**：固定词表源（`STATIC_ARGS`）的候选值未出现在 help 里；
  4. **场景失败**：用户场景经同一 resolver 得到的候选集合不符；
  5. **清单不同源**：补全清单（`_all_command_names`）与 `/help` 不一致。

语法语义（OUT-420）：唯一声明是 `CommandDef.grammar`；每个子命令/位置/flag
都必须可被发现，`free_text` 不得用“未声明”表示无边。

运行：`python scripts/check_command_completion.py [--matrix]`
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO / "code"))
# 落点**单源**（2026-10-13 收口）：经统一管理器钉扎——此前本文件自持第三份
# 实现（自拼落点常量 + 自行赋值 `tempfile` 落点），与 runner / 测试引导重复。
from deeparche.scripts.scratch import ensure_root                      # noqa: E402

_TMP_ROOT = Path(ensure_root("check_completion_"))

from prompt_toolkit.document import Document                        # noqa: E402

from deeparche.core.tools import ToolRegistry                       # noqa: E402
from deeparche.orch.session import FileSessionStore                 # noqa: E402
from deeparche.product.api.commands import register_commands        # noqa: E402
from deeparche.product.cli.main import DeepArcheCompleter           # noqa: E402
from deeparche.product.orch.command_args import (                   # noqa: E402
    SOURCES,
    STATIC_ARGS,
    resolve_args,
)
from deeparche.product.orch.command_completion import (              # noqa: E402
    resolve_completion,
)
from deeparche.product.orch.completion_view import CompletionView   # noqa: E402
from deeparche.product.orch.workspaces import WorkspaceEntry       # noqa: E402
from deeparche.product.cli.commands import LOCAL_SPECS              # noqa: E402


class _Mgr:
    """最小 mock（注册期只用闭包——不调用）。"""

    def list_active(self) -> list:
        return []

    def list_servers(self) -> list:
        return []


def build_command_registry(wd: str) -> tuple[ToolRegistry, list[str]]:
    """真实装配（业务命令 + builtin 族 + 全部 packs）；单点失败记录但不中断。"""
    reg = ToolRegistry()
    notes: list[str] = []
    register_commands(reg)

    from deeparche.builtin.mcp import register_mcp_tools
    from deeparche.builtin.persistent_tool import register_persistent_tools
    from deeparche.builtin.skills import SkillManager, register_skill_tools
    from deeparche.builtin.todo_tool import register_todo_tool
    from deeparche.core.state import InMemoryStateStore
    from deeparche.product.orch.app import register_subagent_tool

    attempts = (
        ("builtin:mcp", lambda: register_mcp_tools(reg, _Mgr())),
        ("builtin:persistent", lambda: register_persistent_tools(reg, lambda: None)),
        ("builtin:subagent", lambda: register_subagent_tool(
            reg, _Mgr(), providers={}, toml_config={}, cost_presets={})),
        # 2026-10-17：`/skills` 的命令随**技能工具族**注册——此前本守卫从不调用
        # 它 ⇒ `/skills` 的 `args_sources` 与 help 字面**无守卫覆盖**。
        ("builtin:skills", lambda: register_skill_tools(
            reg, SkillManager(directories=[], work_dir=wd))),
    )
    # `/todo` 的真实扫描：内存 StateStore，种子一条任务；禁止写真实状态/文件。
    _todo_store = InMemoryStateStore()
    _todo_store.write("todo", {
        "seq": 1,
        "tasks": {"todo-1": {
            "description": "guard", "status": "pending",
            "order": 1, "created_at": 0,
        }},
    })
    attempts += (("builtin:todo", lambda: register_todo_tool(
        reg, state_getter=lambda: _todo_store)),)
    for label, fn in attempts:
        try:
            fn()
        except Exception as exc:                                    # noqa: BLE001
            notes.append(f"{label} 注册失败：{type(exc).__name__}: {exc}")

    from deeparche.product.manifest import ScanRoot, discover_manifests
    from deeparche.product.orch.tools_loader import registrar_from_pack
    from deeparche.product.tools.registry import PACKS_DIR
    try:
        packs = discover_manifests("tool", [ScanRoot(PACKS_DIR, "builtin")],
                                   name_must_equal_dir=True, on_error="raise")
    except Exception as exc:                                        # noqa: BLE001
        notes.append(f"pack 发现失败：{type(exc).__name__}: {exc}")
        packs = []
    for pack in packs:
        try:
            reg_fn = registrar_from_pack(pack)
            if reg_fn is None:
                # tool enabled=false：主 loader 已判定，安静 skip。
                continue
            reg_fn(reg, work_dir=wd)
        except Exception as exc:                                    # noqa: BLE001
            notes.append(f"pack {pack.name} 装载失败：{type(exc).__name__}: {exc}")
    # 真实命令面还包含不属于可禁用工具包的两个全局命令。
    from deeparche.builtin.registry import register_global_commands
    register_global_commands(reg)
    # P4 2026-12-02：/reload 已由 register_commands 注册（全局 always-on）；
    # hot_reload 工具由上面的 packs 扫描注册（product:hot_reload）。
    return reg, notes


#: 真实默认命令面（F24A：全局 /tools /notices + 40；P2b：/reload always-on ⇒ 42；
#: 2026-12-01 `/sessions revert-undo` 并入 `/sessions revert undo` ⇒ 42；
#: 删除 `/agent-new` ⇒ 41；
#: 2026-12-06 PLAN-000399 `/fork` `/revert` 并入 `/sessions` ⇒ 39）
DEFAULT_COMMANDS = 39


def _build_completer(reg: ToolRegistry) -> DeepArcheCompleter:
    """真实补全器（数据全注入——避免"缺数据"被误报为缺陷）。"""
    # PackageRef 动态源来自目标 registry 的 PackageCatalog；补全检查给一条
    # 真实 catalog 记录，避免把“当前工作区无包”误报成死声明。
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL, RegistrationUnit, package_catalog,
    )
    package_catalog(reg).record(RegistrationUnit(
        namespace="check", owner_key="check", source="builtin/check",
        package_ref="builtin:check", priority=PRIORITY_INTERNAL,
        tools=["check_tool"], commands=[], config_requires=[],
        registrar=None), "enabled")
    mgr = FileSessionStore(sessions_dir=tempfile.mkdtemp(
        prefix="cmpl_check_", dir=tempfile.tempdir))
    # P4：事件真源（manifest 已退役）——写 events.jsonl + 索引。
    from deeparche.core.context import ContextManager
    from deeparche.orch.event_journal import EventJournal
    _c = ContextManager("SYS")
    _c.add_user("hi")
    _j = EventJournal(mgr.sessions_dir, "ses_check01")
    _c.attach_event_journal(_j)
    _c.ensure_epoch("SYS", [])
    _c.flush_event_journal()
    _j.close()
    mgr.save_index("ses_check01", system_prompt="SYS", message_count=1, count_is_estimate=False)
    providers = {"mimo": SimpleNamespace(
        id="mimo", display="MiMo", base_url="https://example.invalid/v1",
        models=("mimo-v2.5-pro",), default_model="mimo-v2.5-pro")}
    return DeepArcheCompleter(
        mgr, providers, lambda: "mimo",
        checkpoint_getter=lambda: {"points": [{"label": "v1"}], "revert_stack": [1, 2]},
        agents_getter=lambda: [("build", "内置")],
        # `/mcp restart <名称>` 第二位候选的数据源（真实 CLI 由 mcp_manager 注入）
        mcp_servers_getter=lambda: [{"name": "mock-server", "tools": 3}],
        # `/workspace <子命令> <路径|别名>` 第二位候选的数据源（真实 CLI 由
        # `workspaces.entries_for(work_dir)` 注入；此处 mock 保证该位可判）
        workspaces_getter=lambda: [WorkspaceEntry(path="/tmp/ws-demo", alias="demo")],
        # ── 子菜单补齐（2026-10-17）：三个新动态源的 mock 数据 ──────────────
        # 为什么必须给：本脚本第 1 类判据是「声明了源却**无候选** ⇒ 死声明」——
        # 不给数据会把「环境无待批/无技能」误报成缺陷。
        approval_ids_getter=lambda: [
            {"id": "ap-0001", "tool": "shell_execute", "requester": "main"}],
        skill_names_getter=lambda: [("demo-skill", "演示技能")],
        transcript_getter=lambda: [(1, "tool_result")],
        registry_getter=lambda: reg)


def _mock_view(reg: ToolRegistry) -> CompletionView:
    """守卫用的只读数据（不给数据会把动态源误报为死声明）。"""
    from deeparche.orch.providers import ProviderSpec

    return CompletionView.from_mapping({
        "sessions": [SimpleNamespace(
            session_id="ses_check01", name="", last_active=0,
            message_count=1, role="")],
        "workspaces": [WorkspaceEntry(path=str(_TMP_ROOT), alias="demo")],
        "path_rows": [(str(_TMP_ROOT), "tmp/", "目录")],
        "providers": {"mock": ProviderSpec(
            id="mock", name="Mock", base_url="https://example.invalid/v1",
            api_key="x", protocol="compatible", pricing="mock",
            models=("mock-model",), default_model="mock-model")},
        "active_provider": "mock",
        "agents": [("build", "内置")],
        "efforts": ["low", "high"],
        "checkpoint": {"points": [{"label": "v1"}], "revert_stack": [1, 2]},
        "event_ids": [("evt-check0001", "evt-chec user hi", "seq 1 · user")],
        "subagent_roster": [
            {"subagent_id": "sub-1", "label": "检查", "type": "all",
             "display_status": "adopted", "mode": None},
        ],
        "display_modes": ["compact", "normal", "verbose"],
        "mcp_servers": [{"name": "mock-server", "tools": 1}],
        "approval_ids": [{"id": "ap-0001", "tool": "shell_execute"}],
        "skill_names": [("demo-skill", "演示技能")],
        "command_names": [(n, "命令") for n in reg.command_names()],
        "transcript_entries": [(1, "tool_result")],
        "todo_items": [{"id": "todo-1", "status": "pending",
                        "description": "检查"}],
        "todo_subcommand": "update",
        "feishu_target_names": ["team"],
        "feishu_subcommand": "pair",
        "package_refs": ["builtin:check"],
        "persistent_ids": [{"id": "p-1", "level": "user", "text": "x"}],
        "config_keys": ["display.verbose"],
        "config_sections": ["display"],
        "config_backups": ["deeparche.toml.bak.2026-01-01-00-00-00"],
        "cleanup_ops": ["op-1"],
    })


def _walk_grammar(node, path=()):
    yield path, node
    for name, child in node.subcommands.items():
        yield from _walk_grammar(child, path + (name,))


def main(argv: list[str]) -> int:
    show_matrix = "--matrix" in argv
    wd = tempfile.mkdtemp(prefix="cmpl_check_wd_", dir=tempfile.tempdir)
    reg, notes = build_command_registry(wd)
    view = _mock_view(reg)

    problems: list[str] = []
    rows: list[tuple[str, tuple, int]] = []
    flags_seen: list[tuple[str, str]] = []
    nodes_seen = 0

    def check_source(name: str, path: tuple[str, ...], source: str,
                     help_text: str, *, count: bool = True) -> None:
        nonlocal nodes_seen
        if source in ("", "none"):
            return
        if source not in SOURCES:
            problems.append(
                f"[源名越域] {name} {'/'.join(path) or '<root>'} → {source!r} ∉ SOURCES")
            return
        candidates = view.source_rows(source)
        if not candidates:
            problems.append(
                f"[死声明] {name} {'/'.join(path) or '<root>'} → {source!r} 无候选")
        if source in STATIC_ARGS:
            miss = [v for v, _label, _footer in resolve_args(source)
                    if v not in help_text]
            if miss:
                problems.append(
                    f"[help 缺字面] {name} → {source}: {miss}")
        if count:
            nodes_seen += 1

    def _scan_registry(registry: ToolRegistry, *,
                       label: str = "") -> list[tuple[str, tuple, int]]:
        scanned: list[tuple[str, tuple, int]] = []
        for name in sorted(registry.command_names()):
            display = f"{label}:{name}" if label else name
            spec = registry.find_command(name)
            grammar = getattr(spec, "grammar", None)
            if grammar is None:
                problems.append(f"[缺 grammar] {display}")
                continue
            help_text = str(spec.help)
            local_sources: list[str] = []
            for path, node in _walk_grammar(grammar):
                if (node.default_subcommand
                        and node.default_subcommand not in node.subcommands):
                    problems.append(
                        f"[默认子命令越界] {display}/{'/'.join(path)}")
                for arg in node.positionals:
                    check_source(display, path, str(arg.source or ""),
                                 help_text, count=not label)
                    if (not arg.free_text
                            and str(arg.source or "") not in ("", "none")):
                        local_sources.append(str(arg.source))
                for flag in node.flags.values():
                    if not label:
                        flags_seen.append((name, flag.name))
                    if flag.takes_value:
                        check_source(display, path,
                                     str(flag.value_source or ""), help_text,
                                     count=not label)
                    if (flag.value_source
                            and flag.value_source not in SOURCES):
                        problems.append(
                            f"[flag 源越域] {display} {flag.name} → "
                            f"{flag.value_source!r}")
            if not label:
                scanned.append((name, tuple(local_sources),
                                len(local_sources)))
        return scanned

    rows = _scan_registry(reg)

    def _completion_values(text: str) -> list[str]:
        result = resolve_completion(text, len(text), reg, view,
                                    LOCAL_SPECS.values())
        return [value for value, _label, _footer in result.rows]

    # `/sessions revert|fork` 补全：scope-first 顺序 + 轮数/标签/undo/event。
    for text, expected_order in (
            ("/sessions revert ",
             ["status", "undo", "context", "both", "files"]),
            ("/sessions revert context ",
             ["event", "turn", "checkpoint"]),
            ("/sessions revert both ", ["event", "turn", "checkpoint"]),
            ("/sessions revert files ", ["event", "turn", "checkpoint"]),
            ("/sessions revert context turn ", ["1", "2", "3", "4", "5"]),
            ("/sessions revert both turn ", ["1", "2", "3", "4", "5"]),
            ("/sessions revert files checkpoint ", ["v1"]),
            ("/sessions revert context event ", ["evt-check0001"]),
            ("/sessions revert undo ", ["1", "2", "all"]),
            ("/sessions revert status ", []),
            ("/sessions fork ", ["event"]),
            ("/sessions fork event ", ["evt-check0001"]),
    ):
        got = _completion_values(text)
        if got != expected_order:
            problems.append(
                f"[sessions revert 顺序] {text!r} → {got}，"
                f"期望 {expected_order}")
    # 旧顺序（目标在 scope 前）不再有候选（零兼容）。
    for text in ("/revert ", "/revert both 1", "/sessions revert --",
                 "/sessions revert event ", "/sessions revert turn 1 ",
                 "/sessions revert checkpoint "):
        got = _completion_values(text)
        if got:
            problems.append(
                f"[revert 旧语法] {text!r} → {got}（应为零候选）")

    # F24A：checker 必须覆盖真实默认命令面，而不是业务命令子集。
    default_names = {name for name, _s, _n in rows}
    if len(rows) != DEFAULT_COMMANDS:
        problems.append(
            f"[真实命令面] 默认注册 {len(rows)} 条，期望 {DEFAULT_COMMANDS}")
    for required in ("/tools", "/notices"):
        if required not in default_names:
            problems.append(f"[真实命令面] 默认缺 {required}")
    if "/reload" not in default_names:
        problems.append("[真实命令面] 缺 always-on /reload")
    for text, expected in (
            ("/reload ", {"tools", "mcp"}),
            ("/reload to", {"tools"})):
        result = resolve_completion(text, len(text), reg, view,
                                    LOCAL_SPECS.values())
        got = {value for value, _label, _footer in result.rows}
        if got != expected:
            problems.append(
                f"[reload 场景] {text!r} → {sorted(got)}，期望 {sorted(expected)}")

    # 本地命令也必须有 grammar/spec（不再是“未声明 = 无候选”）。
    for lname, spec in sorted(LOCAL_SPECS.items()):
        if spec.grammar is None:
            problems.append(f"[缺本地 grammar] {lname}")
            continue
        lhelp = str(spec.help)
        for path, node in _walk_grammar(spec.grammar):
            for arg in node.positionals:
                check_source(lname, path, str(arg.source or ""), lhelp)
            for flag in node.flags.values():
                flags_seen.append((lname, flag.name))
                check_source(lname, path, str(flag.value_source or ""), lhelp)

    # 用户场景（resolver 端到端；不是只看 grammar 声明）。
    from deeparche.product.orch.workspaces import WorkspaceEntry
    sandbox_modes = {str(v) for v, _l, _f in resolve_args("sandbox_modes")}
    demo_path = str(WorkspaceEntry(path=str(_TMP_ROOT), alias="demo").path)
    scenarios: list[tuple[str, set[str]]] = [
        ("/persistent show ", {"p-1"}),
        ("/persistent list --", {"--ids"}),
        ("/sessions list --", {"--ids", "--limit", "--cursor",
                               "--tree", "--flat"}),
        ("/sessions list ", {"main", "subagent", "all"}),
        ("/sessions resume ", {"main", "subagent", "all"}),
        ("/sessions resume main ", {"ses_check01"}),
        ("/sessions resume main ses_check01 --", {"--detach", "--promote"}),
        ("/sessions resume ab", set()),
        ("/sessions show ", {"ses_check01"}),
        ("/sessions tag ", {"ses_check01"}),
        ("/sessions tag ses_check01 ", {"main", "subagent"}),
        ("/sessions tag ses_check01 m", {"main"}),
        ("/sessions copy ", {"ses_check01"}),
        ("/sessions copy --to ", {demo_path}),
        ("/sessions copy --to demo --", {"--move"}),
        ("/goal resume --", {"--rounds", "--cost"}),
        ('/goal set "x" --', {"--rounds", "--cost", "--no-progress"}),
        ("/config restore ", {"deeparche.toml.bak.2026-01-01-00-00-00"}),
        ("/config --file ", {"deeparche", "permissions"}),
        ("/cleanup restore ", {"op-1"}),
        ("/cleanup status --", {"--ids"}),
        ("/skills list", set()),
        ("/skills count", set()),
        ("/skills changes", set()),
        ("/skills show ", {"demo-skill"}),
        ("/mcp list", set()),
        ("/mcp restart ", {"mock-server"}),
        ("/workspace list", set()),
        ("/workspace list --", {"--ids", "--limit", "--cursor"}),
        ("/workspace use ", {demo_path}),
        ("/sandbox status", set()),
        ("/sandbox mode ", sandbox_modes),
        ("/auth guide", set()),
        ("/auth status", set()),
        ("/auth help", set()),
        ("/auth reauth ", {"mock"}),
        ("/approval ", {"status", "mode", "presenter"}),
        ("/approval mode ", {"full", "reviewer", "manual", "status", "reset"}),
        ("/approval mode re", {"reviewer", "reset"}),
        ("/approval presenter ", {"auto", "local", "bus", "status", "reset"}),
        ("/feishu targets ", {"list", "discover", "test"}),
        ("/feishu targets list", set()),
        ("/feishu pair status", set()),
        ("/feishu pair ", {"team", "status", "cancel"}),
        ("/feishu pair team ", {"chat", "user"}),
        ("/feishu pair team chat --", {"--no-default"}),
        ("/subagent ", {"list", "add", "remove", "cancel"}),
        ("/subagent list --", {"--status", "--type", "--limit", "--offset"}),
        ("/subagent add ", {"ses_check01"}),
        ("/subagent remove ", {"sub-1"}),
        ("/subagent cancel ", {"sub-1"}),
        ("/subagent cancel sub-1 --", {"--flush"}),
        ("/subagent-cancel ", set()),
        ("/pending --", {"--ids"}),
        ("/todo list --", {"--ids"}),
        ("/config backups --", {"--file", "--ids", "--limit", "--cursor"}),
        ("/goal set ", set()),                 # 自由文本位显式无边
        ("/name ", set()),                      # 自由文本位显式无边
    ]
    for text, expected in scenarios:
        result = resolve_completion(text, len(text), reg, view,
                                    LOCAL_SPECS.values())
        got = {value for value, _label, _footer in result.rows}
        if got != expected:
            problems.append(
                f"[场景] {text!r} → {sorted(got)}，期望 {sorted(expected)}")

    # 候选下游（命令名与 /help 同源）。
    from deeparche.product.cli.input_stack import _all_command_names
    from deeparche.product.orch.actions.base import cmd_help
    from deeparche.product.cli.commands import LOCAL_COMMANDS

    emitted: list[str] = []
    ctx = SimpleNamespace(master_tools=reg,
                          local_commands=dict(LOCAL_COMMANDS),
                          emit=lambda text, level="info": emitted.append(text))
    cmd_help(ctx, "")
    help_out = "\n".join(emitted)
    missing_cmds = [n for n in _all_command_names(reg) if n not in help_out]
    if missing_cmds:
        problems.append(f"[清单不同源] 补全清单有而 /help 缺：{missing_cmds}")

    declared = sum(n for _name, _sources, n in rows)
    print("=" * 78)
    print(f"命令语法/补全检查：{len(rows)} 条注册表命令 · "
          f"{nodes_seen} 个 grammar 数据位 · {len(flags_seen)} 个 flag · "
          f"{declared} 个位置源 · 源值域 {len(SOURCES)} 项")
    print(f"　+ CLI 本地命令：{len(LOCAL_SPECS)} 条 "
          f"（{', '.join(sorted(LOCAL_SPECS))}）")
    if notes:
        for note in notes:
            print(f"  [装载提示] {note}")
    if show_matrix:
        print("-" * 78)
        for name, sources, n in rows:
            print(f"  {name:<22}{str(sources):<38}[{n}]")
        for lname, spec in sorted(LOCAL_SPECS.items()):
            print(f"  {lname:<22}{str(spec.grammar.positionals):<38}[local]")
    print("-" * 78)
    if problems:
        for p in problems:
            print(f"  ✗ {p}")
        print(f"命令语法/补全检查失败 ❌（{len(problems)} 项）")
        return 1
    print("命令语法/补全检查通过 ✅（grammar 完整 / flag 声明 / 源值域 / 场景 / 清单同源）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
