#!/usr/bin/env python3
"""能力面清单：生成器 + 集合比较器（0.50.0 P4 —— DEC-000101）。

能力面 = 模型可见工具 + 注册命令 + MCP 动态工具 + CLI 本地命令/别名。
本模块产出/核对**唯一期望基线**：

    code/deeparche/tests/capability_surface_manifest.json

分层与场景（schema = 1）：

    definition   定义池（工具 + 命令）
    scenarios    default / code / ask / plan / reviewer（subagent/custom 为保留场景名）
    always_on    /tools /notices + 业务命令（不参与 [tools.policy]）
    local        CLI 本地命令（仅展示层）
    mcp          management 工具 + 按 server 分组的动态工具；
                 外部 server 可标 optional/environment（不把其动态工具集当恒真）

比较语义（DEC-000101）：

    实际 == 清单 -> PASS
    实际 != 清单 -> FAIL（未声明漂移 / 基线过期）
    清单在同提交更新且实际 == 清单 -> 声明变更（仍需审阅清单 diff）

测试不提供 auto-update：生成器默认只读；只有显式 ``--write`` 才落盘，
且不自动提交/批准。数量只是派生诊断，不是断言真源——工具/命令按集合比较。

用法：

    python code/deeparche/scripts/capability_surface.py            # 只读：打印 diff
    python code/deeparche/scripts/capability_surface.py --write    # 显式写清单
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

SCHEMA_VERSION = 1

#: 基线场景（OUT-000531 #4）；subagent/custom 是 schema 保留场景名。
DEFAULT_SCENARIOS: tuple[str, ...] = (
    "default", "code", "ask", "plan", "reviewer")
KNOWN_SCENARIOS: tuple[str, ...] = DEFAULT_SCENARIOS + ("subagent", "custom")

MANIFEST_PATH = (Path(__file__).resolve().parent.parent
                 / "tests" / "capability_surface_manifest.json")

#: 归一化后写入清单的工具能力字段（顺序稳定，便于 diff 审阅）。
_CAPABILITY_FIELDS: tuple[tuple[str, str], ...] = (
    ("read_only", "read_only"),
    ("writes_local", "writes_local"),
    ("network_access", "network_access"),
    ("executes_code", "executes_code"),
)

#: 隔离运行配置：只启用当前产品的内置/产品工具，不读取用户工作区。
_HERMETIC_TOML = """\
[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${DACH_SURFACE_KEY}"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"
"""


class _FakeAdapter:
    """不联网的适配器（生成/守卫只枚举工具面，不发起模型调用）。"""

    model = "fake-model"
    base_url = "https://fake.local/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None


# ---------------------------------------------------------------- collection
def _start_runtime():
    """启动隔离的 ProductRuntime（默认 agent；临时工作区、假 provider）。"""
    from deeparche.product.api import ProductRuntime
    import deeparche.orch.providers as providers_mod
    import deeparche.product.orch.config as config_mod

    work = Path(tempfile.mkdtemp(prefix="dach_surface_"))
    config_dir = work / ".deeparche"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "deeparche.toml").write_text(_HERMETIC_TOML,
                                               encoding="utf-8")
    os.environ["DACH_SURFACE_KEY"] = "k"
    old_find = config_mod.find_user_config
    old_build = providers_mod.build_adapter
    config_mod.find_user_config = lambda: None
    providers_mod.build_adapter = lambda **kwargs: _FakeAdapter()
    try:
        return ProductRuntime(
            provider="fake", api_key="k", work_dir=str(work),
            sandbox_mode="passthrough", load_env=False)
    finally:
        config_mod.find_user_config = old_find
        providers_mod.build_adapter = old_build


def _switch(rt: Any, scenario: str) -> None:
    """经真实 /agent 路径切换 scoped registry（default = 启动态，不切换）。"""
    if scenario == "default":
        return
    ctx = rt.command_context(confirm=lambda *a, **k: True,
                             emit=lambda *a, **k: None)
    if not rt._execute_command_internal(f"/agent {scenario}", ctx=ctx):
        raise RuntimeError(f"能力面采集：切换到场景 {scenario!r} 失败")


def _catalog_maps(registry: Any) -> tuple[dict[str, str], dict[str, str]]:
    """从 registry 的 package catalog 派生 工具/命令 -> 包来源。"""
    from deeparche.product.tools.namespace import package_catalog

    tools: dict[str, str] = {}
    commands: dict[str, str] = {}
    for ref, entry in package_catalog(registry).entries.items():
        source = str(ref)
        for name in entry.tools:
            tools.setdefault(name, source)
        for name in entry.commands:
            commands.setdefault(name, source)
    return tools, commands


def _business_commands() -> set[str]:
    """业务/always-on 命令的机械来源（单一注册入口，不维护第二张表）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands

    registry = ToolRegistry()
    register_commands(registry)
    return {command.name for command in registry.list_commands()}


def _tool_capabilities(tool: Any) -> list[str]:
    return [label for attr, label in _CAPABILITY_FIELDS
            if getattr(tool, attr, False)]


def _tool_meta(registry: Any, name: str,
               sources: dict[str, str]) -> dict[str, Any]:
    tool = registry.get(name)
    if tool is None:
        raise RuntimeError(f"能力面采集：{name!r} 不在当前 registry")
    scope = str(getattr(tool, "scope", "global") or "global")
    source = sources.get(name)
    if source is None:
        if name.startswith("mcp__") and scope.startswith("mcp__"):
            source = f"mcp:{scope[len('mcp__'):]}"
        else:
            source = "unattributed"
    return {
        "source": source,
        "scope": scope,
        "risk": str(getattr(tool, "risk_level", "low") or "low"),
        "capabilities": _tool_capabilities(tool),
    }


def _command_meta(name: str, sources: dict[str, str],
                  business: set[str]) -> dict[str, str]:
    if name in sources:
        return {"source": sources[name], "layer": "package"}
    if name in business:
        return {"source": "product:commands", "layer": "always_on"}
    return {"source": f"builtin:{name.lstrip('/')}", "layer": "always_on"}


def _merge_meta(table: dict[str, dict[str, Any]], name: str,
                meta: dict[str, Any], *, what: str) -> None:
    previous = table.get(name)
    if previous is not None and previous != meta:
        raise RuntimeError(
            f"能力面采集：{what} {name!r} 跨场景元数据不一致："
            f"{previous!r} != {meta!r}")
    table[name] = meta


def _management_tools(registry: Any) -> list[str]:
    """MCP 管理工具 = builtin:mcp 声明 ∩ 当前 live（动态 server 工具不算）。"""
    from deeparche.builtin.registry import BUILTIN_PACKAGE_BY_NAME

    spec = BUILTIN_PACKAGE_BY_NAME.get("mcp")
    declared = set(getattr(spec, "tools", ()) or ())
    return sorted(name for name in registry.names if name in declared)


def _dynamic_servers(registry: Any) -> dict[str, list[str]]:
    """MCP 动态工具按 server（scope = mcp__<server>）分组。"""
    servers: dict[str, list[str]] = {}
    for name in registry.names:
        tool = registry.get(name)
        scope = str(getattr(tool, "scope", "") or "")
        if name.startswith("mcp__") and scope.startswith("mcp__"):
            servers.setdefault(scope[len("mcp__"):], []).append(name)
    return {server: sorted(tools) for server, tools in sorted(servers.items())}


def _policy_dict(policy: Any) -> dict[str, Any]:
    def _refs(value: Any) -> list[str] | None:
        if value is None:
            return None
        return sorted(str(item) for item in value)

    return {
        "only_resources": _refs(getattr(policy, "only_resources", None)),
        "exclude_resources": _refs(
            getattr(policy, "exclude_resources", ())) or [],
        "only_packages": _refs(getattr(policy, "only_packages", None)),
        "exclude_packages": _refs(
            getattr(policy, "exclude_packages", ())) or [],
        "only_tools": _refs(getattr(policy, "only_tools", None)),
        "exclude_tools": _refs(getattr(policy, "exclude_tools", ())) or [],
    }


def _scenario_surface(rt: Any, business: set[str],
                      tool_meta: dict[str, dict[str, Any]],
                      command_meta: dict[str, dict[str, Any]],
                      ) -> dict[str, Any]:
    live = rt.tools
    capability_set = rt.components.capability_set
    tool_sources, command_sources = _catalog_maps(live)
    tools = sorted(live.names)
    commands = sorted(command.name for command in live.list_commands())
    for name in tools:
        _merge_meta(tool_meta, name,
                    _tool_meta(live, name, tool_sources), what="工具")
    for name in commands:
        _merge_meta(command_meta, name,
                    _command_meta(name, command_sources, business),
                    what="命令")
    return {
        "policy": _policy_dict(capability_set.policy),
        "denied_packages": sorted(
            str(ref) for ref in capability_set.denied_packages),
        "tools": tools,
        "commands": commands,
        "mcp_servers": sorted(_dynamic_servers(live)),
    }


def collect_surface() -> dict[str, Any]:
    """采集实际能力面（隔离运行；不读取用户工作区/真实 MCP 连接）。"""
    rt = _start_runtime()
    try:
        business = _business_commands()
        tool_meta: dict[str, dict[str, Any]] = {}
        command_meta: dict[str, dict[str, Any]] = {}

        definition_reg = rt.master_tools
        definition_sources_t, definition_sources_c = _catalog_maps(
            definition_reg)
        definition = {
            "tools": sorted(definition_reg.names),
            "commands": sorted(
                command.name for command in definition_reg.list_commands()),
        }
        for name in definition["tools"]:
            _merge_meta(tool_meta, name,
                        _tool_meta(definition_reg, name,
                                   definition_sources_t), what="工具")
        for name in definition["commands"]:
            _merge_meta(command_meta, name,
                        _command_meta(name, definition_sources_c, business),
                        what="命令")

        scenarios: dict[str, dict[str, Any]] = {}
        default_live = None
        dynamic_servers: dict[str, set[str]] = {}
        for scenario in DEFAULT_SCENARIOS:
            _switch(rt, scenario)
            scenarios[scenario] = _scenario_surface(
                rt, business, tool_meta, command_meta)
            if scenario == "default":
                default_live = rt.tools
            for server, tools in _dynamic_servers(rt.tools).items():
                dynamic_servers.setdefault(server, set()).update(tools)

        assert default_live is not None
        _, default_command_sources = _catalog_maps(default_live)
        default_commands = {
            command.name for command in default_live.list_commands()}
        package_commands = set(default_command_sources) & default_commands
        always_on = sorted(default_commands - package_commands)

        from deeparche.product.cli.commands import LOCAL_SPECS
        local = sorted(LOCAL_SPECS)

        servers = {
            server: {
                "tools": sorted(tools),
                "optional": False,
                "environment": "",
            }
            for server, tools in sorted(dynamic_servers.items())
        }
        return {
            "schema": SCHEMA_VERSION,
            "definition": definition,
            "tools": dict(sorted(tool_meta.items())),
            "commands": dict(sorted(command_meta.items())),
            "scenarios": scenarios,
            "always_on": {"commands": always_on},
            "local": {"commands": local},
            "mcp": {
                "management": _management_tools(default_live),
                "servers": servers,
            },
        }
    finally:
        rt.close()


# ------------------------------------------------------------------- compare
@dataclass(frozen=True)
class DiffItem:
    """一条实际/基线差异（错误或声明变更）。"""

    layer: str
    scenario: str
    kind: str
    name: str
    change: str                    # added | removed | changed
    expected: Any = None           # 清单（基线）侧
    actual: Any = None             # 实际侧
    source: str = ""
    code: str = ""
    stale: bool = False

    def describe(self) -> str:
        expected = self.expected
        actual = self.actual
        suffix = " [STALE_BASELINE]" if self.stale else ""
        return (f"{self.code or self.change}{suffix} "
                f"layer={self.layer} scenario={self.scenario or '-'} "
                f"kind={self.kind} name={self.name} "
                f"source={self.source or '-'} change={self.change} "
                f"实际={actual!r} 清单={expected!r}")


def _referenced_tools(surface: dict[str, Any]) -> set[str]:
    names = set(surface.get("definition", {}).get("tools", ()))
    for scenario in surface.get("scenarios", {}).values():
        names.update(scenario.get("tools", ()))
    return names


def _referenced_commands(surface: dict[str, Any]) -> set[str]:
    names = set(surface.get("definition", {}).get("commands", ()))
    for scenario in surface.get("scenarios", {}).values():
        names.update(scenario.get("commands", ()))
    names.update(surface.get("always_on", {}).get("commands", ()))
    names.update(surface.get("mcp", {}).get("management", ()))
    return names


def _set_items(layer: str, scenario: str, kind: str,
               new_names: Any, old_names: Any,
               new_meta: dict[str, Any], old_meta: dict[str, Any]) -> list[DiffItem]:
    items: list[DiffItem] = []
    new_set, old_set = set(new_names), set(old_names)
    for name in sorted(new_set - old_set):
        meta = new_meta.get(name) or {}
        items.append(DiffItem(
            layer, scenario, kind, name, "added",
            expected=None, actual=meta or name,
            source=str(meta.get("source", ""))))
    for name in sorted(old_set - new_set):
        meta = old_meta.get(name) or {}
        items.append(DiffItem(
            layer, scenario, kind, name, "removed",
            expected=meta or name, actual=None,
            source=str(meta.get("source", "")), stale=True))
    return items


def _meta_items(layer: str, kind: str,
                new_meta: dict[str, Any],
                old_meta: dict[str, Any]) -> list[DiffItem]:
    items: list[DiffItem] = []
    for name in sorted(set(new_meta) & set(old_meta)):
        if new_meta[name] != old_meta[name]:
            source = str((new_meta[name] or {}).get("source", ""))
            items.append(DiffItem(
                layer, "", kind, name, "changed",
                expected=old_meta[name], actual=new_meta[name],
                source=source))
    return items


def _orphan_items(surface: dict[str, Any], *, tools: bool) -> list[DiffItem]:
    items: list[DiffItem] = []
    layer = "tools_meta" if tools else "commands_meta"
    kind = "tool_meta_orphan" if tools else "command_meta_orphan"
    table = surface.get("tools" if tools else "commands", {})
    referenced = (_referenced_tools(surface) if tools
                  else _referenced_commands(surface))
    for name in sorted(set(table) - referenced):
        items.append(DiffItem(
            layer, "", kind, name, "removed",
            expected=table[name], actual=None,
            source=str((table[name] or {}).get("source", "")), stale=True))
    return items


def _walk(new: dict[str, Any], old: dict[str, Any]) -> list[DiffItem]:
    """new（实际）相对 old（清单）的全部差异。"""
    items: list[DiffItem] = []
    if new.get("schema") != old.get("schema"):
        items.append(DiffItem(
            "manifest", "", "schema", "schema", "changed",
            expected=old.get("schema"), actual=new.get("schema")))

    new_def = new.get("definition", {})
    old_def = old.get("definition", {})
    items += _set_items(
        "definition", "", "tool",
        new_def.get("tools", ()), old_def.get("tools", ()),
        new.get("tools", {}), old.get("tools", {}))
    items += _set_items(
        "definition", "", "command",
        new_def.get("commands", ()), old_def.get("commands", ()),
        new.get("commands", {}), old.get("commands", {}))

    new_scenarios = new.get("scenarios", {})
    old_scenarios = old.get("scenarios", {})
    for scenario in sorted(set(new_scenarios) | set(old_scenarios)):
        if scenario not in old_scenarios:
            items.append(DiffItem(
                "scoped", scenario, "scenario", scenario, "added",
                expected=None, actual=True))
            continue
        if scenario not in new_scenarios:
            items.append(DiffItem(
                "scoped", scenario, "scenario", scenario, "removed",
                expected=True, actual=None, stale=True))
            continue
        new_sc, old_sc = new_scenarios[scenario], old_scenarios[scenario]
        items += _set_items(
            "scoped", scenario, "tool",
            new_sc.get("tools", ()), old_sc.get("tools", ()),
            new.get("tools", {}), old.get("tools", {}))
        items += _set_items(
            "scoped", scenario, "command",
            new_sc.get("commands", ()), old_sc.get("commands", ()),
            new.get("commands", {}), old.get("commands", {}))
        items += _set_items(
            "scoped", scenario, "denied_package",
            new_sc.get("denied_packages", ()),
            old_sc.get("denied_packages", ()), {}, {})
        items += _set_items(
            "scoped", scenario, "mcp_server",
            new_sc.get("mcp_servers", ()), old_sc.get("mcp_servers", ()),
            {}, {})
        if new_sc.get("policy") != old_sc.get("policy"):
            items.append(DiffItem(
                "scoped", scenario, "policy", "policy", "changed",
                expected=old_sc.get("policy"), actual=new_sc.get("policy")))

    items += _set_items(
        "always_on", "", "command",
        new.get("always_on", {}).get("commands", ()),
        old.get("always_on", {}).get("commands", ()),
        new.get("commands", {}), old.get("commands", {}))
    items += _set_items(
        "local", "", "command",
        new.get("local", {}).get("commands", ()),
        old.get("local", {}).get("commands", ()), {}, {})

    items += _meta_items(
        "tools_meta", "tool_meta",
        new.get("tools", {}), old.get("tools", {}))
    items += _meta_items(
        "commands_meta", "command_meta",
        new.get("commands", {}), old.get("commands", {}))
    # 清单自身的孤儿元数据（没有被任何集合引用）= 基线未跟随删除/重命名。
    items += _orphan_items(old, tools=True)
    items += _orphan_items(old, tools=False)

    new_mcp = new.get("mcp", {})
    old_mcp = old.get("mcp", {})
    items += _set_items(
        "mcp", "", "command",
        new_mcp.get("management", ()), old_mcp.get("management", ()),
        new.get("tools", {}), old.get("tools", {}))
    new_servers = new_mcp.get("servers", {})
    old_servers = old_mcp.get("servers", {})
    for server in sorted(set(new_servers) | set(old_servers)):
        if server not in old_servers:
            items.append(DiffItem(
                "mcp", server, "mcp_server", server, "added",
                expected=None, actual=new_servers[server]))
            continue
        if server not in new_servers:
            if old_servers[server].get("optional"):
                continue
            items.append(DiffItem(
                "mcp", server, "mcp_server", server, "removed",
                expected=old_servers[server], actual=None, stale=True))
            continue
        new_srv, old_srv = new_servers[server], old_servers[server]
        if (new_srv.get("optional") != old_srv.get("optional")
                or new_srv.get("environment") != old_srv.get("environment")):
            items.append(DiffItem(
                "mcp", server, "mcp_server", server, "changed",
                expected=old_srv, actual=new_srv))
        if old_srv.get("optional") and not old_srv.get("tools"):
            # 外部 server：未声明工具集 ⇒ 不把环境相关动态工具当恒真。
            continue
        items += _set_items(
            "mcp", server, "mcp_tool",
            new_srv.get("tools", ()), old_srv.get("tools", ()), {}, {})
    return items


def _classify(item: DiffItem) -> tuple[str, bool]:
    """差异 -> (错误码, 是否基线过期)。"""
    stale = item.change == "removed"
    if item.kind in ("tool", "tool_meta", "tool_meta_orphan"):
        if item.kind == "tool_meta" or item.kind == "tool_meta_orphan":
            return ("STALE_BASELINE" if stale
                    else "UNDECLARED_TOOL_SHAPE_CHANGED"), stale
        return ("UNDECLARED_TOOL_ADDED" if item.change == "added"
                else "UNDECLARED_TOOL_REMOVED"), stale
    if item.kind in ("command", "command_meta", "command_meta_orphan"):
        if item.kind.startswith("command_meta"):
            return ("STALE_BASELINE" if stale
                    else "UNDECLARED_COMMAND_CHANGED"), stale
        return ("UNDECLARED_COMMAND_ADDED" if item.change == "added"
                else "UNDECLARED_COMMAND_REMOVED"), stale
    if item.kind in ("policy", "denied_package"):
        return "UNDECLARED_POLICY_CHANGED", False
    if item.kind == "mcp_server":
        if item.change == "added":
            return "UNDECLARED_MCP_SERVER_ADDED", False
        if stale:
            return "STALE_BASELINE", True
        return "UNDECLARED_MCP_SERVER_CHANGED", False
    if item.kind == "mcp_tool":
        return ("UNDECLARED_MCP_TOOL_CHANGED", stale)
    if item.kind == "scenario":
        return ("UNDECLARED_SCENARIO_ADDED" if item.change == "added"
                else "STALE_BASELINE"), stale
    if item.kind == "schema":
        return "UNDECLARED_SCHEMA_CHANGED", False
    return "UNDECLARED_SURFACE_CHANGED", stale


def compare(actual: dict[str, Any],
            expected: dict[str, Any]) -> list[DiffItem]:
    """实际 vs 清单：返回错误项（空 = 实际与清单一致）。"""
    if expected.get("schema") != SCHEMA_VERSION:
        raise ValueError(
            f"能力面清单 schema={expected.get('schema')!r}，"
            f"当前实现 schema={SCHEMA_VERSION}（fail-visible：重建清单）")
    errors: list[DiffItem] = []
    for item in _walk(actual, expected):
        code, stale = _classify(item)
        errors.append(DiffItem(
            item.layer, item.scenario, item.kind, item.name, item.change,
            expected=item.expected, actual=item.actual, source=item.source,
            code=code, stale=stale or item.stale))
    return errors


def manifest_diff(previous: dict[str, Any],
                  current: dict[str, Any]) -> list[DiffItem]:
    """清单旧 -> 新：供声明变更审阅（不是错误）。"""
    return _walk(current, previous)


@dataclass
class Report:
    status: str                    # PASS | DECLARED | FAIL
    errors: list[DiffItem] = field(default_factory=list)
    changes: list[DiffItem] = field(default_factory=list)

    def describe(self) -> str:
        lines: list[str] = []
        for item in self.errors:
            lines.append("FAIL " + item.describe())
        for item in self.changes:
            lines.append("DECLARED " + item.describe())
        if self.status == "FAIL":
            lines.append(f"能力面守卫：FAIL（{len(self.errors)} 项差异；"
                         "未声明漂移/基线过期 ⇒ 按回归处理）")
        elif self.status == "DECLARED":
            lines.append(f"能力面守卫：DECLARED（{len(self.changes)} 项声明变更；"
                         "实际 == 清单，仍需主审阅者审阅清单 diff）")
        else:
            lines.append("能力面守卫：PASS（实际 == 清单）")
        return "\n".join(lines)


def evaluate(actual: dict[str, Any], expected: dict[str, Any],
             previous: dict[str, Any] | None = None) -> Report:
    """实际 == 清单 -> PASS；清单有同提交更新 -> DECLARED；否则 FAIL。"""
    errors = compare(actual, expected)
    changes = (manifest_diff(previous, expected)
               if previous is not None else [])
    if errors:
        status = "FAIL"
    elif changes:
        status = "DECLARED"
    else:
        status = "PASS"
    return Report(status=status, errors=errors, changes=changes)


# ------------------------------------------------------------------ manifest
def load_manifest(path: str | Path = MANIFEST_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_manifest(surface: dict[str, Any],
                   path: str | Path = MANIFEST_PATH) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(surface, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")


def _preserve_optional_servers(previous: dict[str, Any],
                               new: dict[str, Any]) -> None:
    """--write 保留清单中人工声明的 optional 外部 server（不丢环境说明）。"""
    old_servers = previous.get("mcp", {}).get("servers", {})
    new_servers = new.setdefault("mcp", {}).setdefault("servers", {})
    for name, spec in old_servers.items():
        if spec.get("optional") and name not in new_servers:
            new_servers[name] = copy.deepcopy(spec)


def head_manifest(path: str | Path = MANIFEST_PATH) -> dict[str, Any] | None:
    """读取 HEAD 中的清单版本（用于「同提交声明变更」审阅；不可用 = None）。"""
    target = Path(path).resolve()
    root = None
    for parent in target.parents:
        if (parent / ".git").exists():
            root = parent
            break
    if root is None:
        return None
    try:
        rel = target.relative_to(root)
    except ValueError:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "show", f"HEAD:{rel.as_posix()}"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


# ----------------------------------------------------------------------- cli
def main(argv: list[str] | None = None, *,
         surface: dict[str, Any] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="能力面清单生成器/比较器（默认只读；--write 才落盘）")
    parser.add_argument("--write", action="store_true",
                        help="显式写入清单（不自动提交/批准）")
    parser.add_argument("--manifest", default=str(MANIFEST_PATH),
                        help="清单路径（默认 tests/capability_surface_manifest.json）")
    args = parser.parse_args(argv)
    path = Path(args.manifest)
    actual = surface if surface is not None else collect_surface()

    if args.write:
        previous = load_manifest(path) if path.exists() else None
        new = copy.deepcopy(actual)
        if previous is not None:
            _preserve_optional_servers(previous, new)
        write_manifest(new, path)
        if previous is not None:
            changes = manifest_diff(previous, new)
            if changes:
                print("声明变更（已写入清单；未提交、未批准）：")
                for item in changes:
                    print("  " + item.describe())
        print(f"已写入 {path}（未提交、未批准；清单是唯一期望基线）")
        return 0

    if not path.exists():
        print(f"FAIL 清单不存在：{path}（先显式 --write 生成并审阅）")
        return 1
    try:
        expected = load_manifest(path)
        report = evaluate(actual, expected, previous=head_manifest(path))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"FAIL 清单不可用：{path}: {exc}")
        return 1
    print(report.describe())
    return 0 if report.status != "FAIL" else 1


if __name__ == "__main__":
    raise SystemExit(main())
