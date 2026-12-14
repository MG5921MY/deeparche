"""R0 旧 CLI oracle 采集探针（只在旧树 PYTHONPATH 下运行，不进入新树运行路径）。

由 `tests/migration/capture_legacy_cli.py` 以子进程方式启动：
PYTHONPATH 指向旧树 `code/`，HOME/TEMP 隔离到当前运行目录。
本模块 import 旧树 `deeparche`，因此不能与新树同进程加载。
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import inspect
import json
import os
import sys
import traceback
import warnings
from pathlib import Path
from types import MappingProxyType

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_REDACT_KEYS = {"api_key", "apikey", "token", "secret", "password"}


def _jsonable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, MappingProxyType) or (
            hasattr(value, "items") and not isinstance(value, (list, tuple))):
        return {
            str(key): _jsonable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(item) for item in value)
    raise TypeError(f"无法序列化旧树对象: {type(value).__name__} {value!r}")


def _sanitize(value, key=None):
    if key is not None and str(key).lower() in _REDACT_KEYS:
        return "<REDACTED>"
    if isinstance(value, dict):
        return {str(k): _sanitize(v, k) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    return _jsonable(value)


class _FakeAdapter:
    model = "legacy-fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    timeout = 120.0
    max_retries = 3
    thinking = None
    append_suffix = False
    headers: dict = {}
    prompt_cache = None
    _client = None

    def stream(self, messages, tools=None, capabilities=None, **kwargs):
        yield {"type": "text", "delta": "capture-ok"}
        yield {"type": "done", "usage": None}

    def chat_stream(self, messages, tools=None, capabilities=None,
                    format=None, **kwargs):
        yield from self.stream(messages, tools, capabilities)

    def complete(self, messages):
        return "ok", None, None, None


def _write_config(work: Path) -> None:
    conf_dir = work / ".deeparche"
    conf_dir.mkdir(parents=True, exist_ok=True)
    (conf_dir / "deeparche.toml").write_text(
        "\n".join([
            "[providers.legacy_fake]",
            'name = "Legacy Fake"',
            'base_url = "https://fake.invalid/v1"',
            'api_key = "${LEGACY_FAKE_KEY}"',
            'protocol = "compatible"',
            'default_model = "legacy-fake-model"',
            'models = ["legacy-fake-model"]',
            'pricing = "deepseek"',
            "",
            "[agent]",
            'provider = "legacy_fake"',
            'model = "legacy-fake-model"',
            "",
            "[sandbox]",
            'mode = "passthrough"',
            "",
            "[snapshot]",
            "enabled = false",
            "",
            "[model_calls.title]",
            "enabled = false",
            "",
        ]),
        encoding="utf-8",
    )
    (conf_dir / ".env").write_text("LEGACY_FAKE_KEY=k\n", encoding="utf-8")


def _command_export(registry) -> dict:
    from deeparche.builtin.registry import register_global_commands
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.commands import LOCAL_SPECS
    from deeparche.product.tools.namespace import package_catalog

    always_on = ToolRegistry()
    register_commands(always_on)
    always_on_names = set(always_on.command_names())

    builtin_global = ToolRegistry()
    register_global_commands(builtin_global)
    builtin_global_names = set(builtin_global.command_names())

    catalog = package_catalog(registry)
    owners: dict[str, list[dict]] = {}
    for entry in catalog.entries.values():
        for command in entry.commands:
            owners.setdefault(command, []).append({
                "package_ref": str(entry.package_ref),
                "source": entry.source,
                "status": entry.status,
            })

    canonical = sorted(registry.list_commands(), key=lambda cmd: cmd.name)
    entries = []
    for command in canonical:
        entries.append({
            "name": command.name,
            "help": command.help,
            "aliases": sorted(command.aliases),
            "grammar": _jsonable(command.grammar),
            "origin": "registry",
            "owner_sources": owners.get(command.name, []),
            "in_always_on_registry": command.name in always_on_names,
            "in_builtin_global_registry": command.name in builtin_global_names,
            "source": {
                "status": "blocked",
                "reason": "旧树 e6a2b5ee 的 CommandDef 无 source 字段；"
                          "owner_sources 由 package catalog 导出，"
                          "未归属命令以 in_always_on_registry / "
                          "in_builtin_global_registry 标识",
            },
            "handler_type": type(command.handler).__name__,
        })

    local = []
    for name, spec in sorted(LOCAL_SPECS.items()):
        local.append({
            "name": name,
            "help": spec.help,
            "grammar": _jsonable(spec.grammar),
            "origin": "cli_local",
        })

    alias_map = {}
    for name in registry.command_names():
        found = registry.find_command(name)
        if found is not None:
            alias_map[name] = found.name

    return {
        "registry": {
            "canonical_count": len(entries),
            "command_names": sorted(registry.command_names()),
            "commands": entries,
            "alias_map": alias_map,
        },
        "local": {"count": len(local), "commands": local},
        "blocked": {
            "command.source": "旧树 CommandDef 无 source 字段；"
                              "以 owner_sources + in_always_on_registry 导出",
        },
    }


def _scan_legacy_sources(legacy_code: Path) -> dict:
    targets = [
        legacy_code / "deeparche" / "product" / "cli" / "repl.py",
        legacy_code / "deeparche" / "product" / "cli" / "queue_wiring.py",
        legacy_code / "deeparche" / "product" / "api" / "runtime.py",
        legacy_code / "deeparche" / "product" / "orch" / "continuation.py",
        legacy_code / "deeparche" / "product" / "orch" / "turn_boundary.py",
    ]
    interval_sites: list[dict] = []
    boundary_sites: list[dict] = []
    source_sites: list[dict] = []
    quit_branches: list[dict] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self, rel: str):
            self.rel = rel
            self.stack: list[str] = []

        def _function(self) -> str:
            return self.stack[-1] if self.stack else ""

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            name = ""
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name == "next_turn_input":
                record = {"file": self.rel, "line": node.lineno,
                          "function": self._function()}
                for kw in node.keywords:
                    if kw.arg == "interval_wait" and isinstance(
                            kw.value, ast.Constant):
                        record["interval_wait"] = kw.value.value
                interval_sites.append(record)
            if name == "flush_turn_boundary":
                boundary_sites.append({"file": self.rel, "line": node.lineno,
                                       "function": self._function()})
            for kw in node.keywords:
                if kw.arg != "source":
                    continue
                value = kw.value
                expression = ""
                resolved = None
                if isinstance(value, ast.Name):
                    expression = value.id
                    if value.id == "BUILTIN_CLI_SOURCE":
                        resolved = "cli"
                elif isinstance(value, ast.Constant):
                    expression = repr(value.value)
                    if isinstance(value.value, str):
                        resolved = value.value
                if expression:
                    source_sites.append({
                        "file": self.rel, "line": node.lineno,
                        "function": self._function(),
                        "expression": expression, "resolved": resolved,
                    })
            self.generic_visit(node)

        def visit_Compare(self, node):
            values = []
            for comparator in [node.left, *node.comparators]:
                if isinstance(comparator, ast.Tuple):
                    for item in comparator.elts:
                        if isinstance(item, ast.Constant) and isinstance(
                                item.value, str) and item.value.startswith("/"):
                            values.append(item.value)
            if "/quit" in values:
                quit_branches.append({
                    "file": self.rel, "line": node.lineno,
                    "function": self._function(), "values": sorted(set(values)),
                })
            self.generic_visit(node)

    for path in targets:
        rel = path.relative_to(legacy_code).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        Visitor(rel).visit(tree)

    return {
        "interval_wait_call_sites": interval_sites,
        "boundary_call_sites": boundary_sites,
        "source_call_sites": source_sites,
        "quit_branches": quit_branches,
    }


class _RecordingContext:
    def __init__(self):
        self.inject_persistent_calls: list[dict] = []
        self.remove_persistent_matched: list[bool] = []
        self.inject_calls: list[dict] = []
        self.append_control_calls: list[dict] = []

    def inject_persistent(self, text, level="user"):
        self.inject_persistent_calls.append({"text": str(text), "level": level})

    def remove_persistent(self, predicate):
        self.remove_persistent_matched.append(
            bool(predicate("prefix [capture] suffix")))

    def inject(self, text, kind=""):
        self.inject_calls.append({"kind": str(kind), "text": str(text)})

    def append_control(self, kind, payload, critical=False):
        self.append_control_calls.append({
            "kind": str(kind), "payload": _jsonable(payload),
            "critical": bool(critical),
        })


class _FakeProvider:
    def __init__(self):
        self.calls = 0

    def next_continuation(self, **kwargs):
        self.calls += 1
        if self.calls > 1:
            return None
        from deeparche.product.orch.continuation import Continuation
        return Continuation(
            source="capture_probe", text="CAPTURE-CONTINUATION",
            reason="capture reason", interval_s=0.05,
            user_input="CAPTURE-NEXT", replace_marker="[capture]",
            inject=True,
        )

    def on_user_activity(self, **kwargs):
        return "CAPTURE-ACTIVITY"


class _FakeBackground:
    def __init__(self):
        self.remaining = ["CAPTURE-BG"]

    def drain_results(self):
        results = list(self.remaining)
        self.remaining.clear()
        return results

    def tick(self):
        pass


class _FakeHotReload:
    def __init__(self):
        self.applied = False

    def apply_pending(self):
        if self.applied:
            return []
        self.applied = True
        return ["capture-tools"]


class _FakeComponents:
    def __init__(self):
        self.hot_reload_manager = _FakeHotReload()
        self.skill_manager = None
        self.mcp_manager = None


def _capture_behaviors(legacy_code: Path) -> dict:
    import time as time_mod

    from deeparche.product.channels import BUILTIN_CLI_SOURCE
    from deeparche.product.cli.commands import LOCAL_SPECS
    from deeparche.product.orch import continuation
    from deeparche.product.orch.input_queue import InputHandlers, InputQueue
    from deeparche.product.orch.internal_events import drain as drain_internal
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    queue_events: list[dict] = []
    queue = InputQueue(
        InputHandlers(
            user_text=lambda payload: "ut-ok",
            command=lambda payload: "cmd-ok",
            confirm=lambda payload: "approve",
            cancel=lambda payload: "cancel-ok",
        ),
        on_event=lambda event, payload: queue_events.append({
            "event": event,
            "kind": payload.get("kind"),
            "source": payload.get("source"),
            "depth": payload.get("depth"),
        }),
    )
    enqueue_result = queue.enqueue(
        "user_text", {"task": "capture"}, source=BUILTIN_CLI_SOURCE)
    queue.process_all()

    provider = _FakeProvider()
    continuation.register_provider("capture_probe", provider)
    drain_internal()

    context = _RecordingContext()
    notices: list[str] = []
    sleep_calls: list[float] = []
    original_sleep = time_mod.sleep
    time_mod.sleep = lambda seconds: sleep_calls.append(float(seconds))
    try:
        driven = continuation.next_turn_input(
            work_dir="capture-work", context=context,
            session_id="capture-session", interval_wait=True,
            on_notice=notices.append, inject_messages=None)
    finally:
        time_mod.sleep = original_sleep
    internal_events = drain_internal()

    provider.calls = 0
    context2 = _RecordingContext()
    notices2: list[str] = []
    sleep_calls2: list[float] = []
    time_mod.sleep = lambda seconds: sleep_calls2.append(float(seconds))
    try:
        driven2 = continuation.next_turn_input(
            work_dir="capture-work", context=context2,
            session_id="capture-session", interval_wait=False,
            on_notice=notices2.append, inject_messages=None)
    finally:
        time_mod.sleep = original_sleep
    internal_events2 = drain_internal()
    continuation.unregister_provider("capture_probe")

    boundary_context = _RecordingContext()
    boundary_lines = flush_turn_boundary(
        background_runner=_FakeBackground(), context=boundary_context,
        messages_log=None, components=_FakeComponents(),
        work_dir=None, subagent_mgr=None, inject_messages=None)
    boundary_internal = drain_internal()

    continuation_fields = {
        field.name: (field.default if field.default is not dataclasses.MISSING
                     else "<required>")
        for field in dataclasses.fields(continuation.Continuation)
    }

    scanned = _scan_legacy_sources(legacy_code)

    return {
        "source": {
            "builtin_cli_source": BUILTIN_CLI_SOURCE,
            "queue_events": queue_events,
            "enqueue": {
                "accepted": enqueue_result.accepted,
                "queued": enqueue_result.queued,
                "item_id": enqueue_result.item_id,
            },
            "call_sites": scanned["source_call_sites"],
        },
        "interval_wait": {
            "signature_default": inspect.signature(
                continuation.next_turn_input).parameters[
                    "interval_wait"].default,
            "continuation_defaults": _jsonable(continuation_fields),
            "cli_path": {
                "returned": driven,
                "notices": notices,
                "sleep_seconds_observed": sleep_calls,
                "inject_persistent": context.inject_persistent_calls,
                "remove_persistent_matched": context.remove_persistent_matched,
                "internal_events": internal_events,
            },
            "service_style": {
                "returned": driven2,
                "notices": notices2,
                "sleep_seconds_observed": sleep_calls2,
                "inject_persistent": context2.inject_persistent_calls,
                "internal_events": internal_events2,
            },
            "call_sites": scanned["interval_wait_call_sites"],
        },
        "boundary": {
            "lines": [{"kind": kind, "text": text}
                      for kind, text in boundary_lines],
            "inject_calls": boundary_context.inject_calls,
            "internal_events": boundary_internal,
            "call_sites": scanned["boundary_call_sites"],
        },
        "quit": {
            "local_commands": {name: spec.help
                               for name, spec in sorted(LOCAL_SPECS.items())},
            "branches": scanned["quit_branches"],
        },
        "blocked": {
            "repl_interactive": "真实 REPL/TTY 循环未驱动；/quit 退出与 "
                                "Ctrl+C 双击仅记录命令集与源码分支事实",
        },
    }


def _text_normalizer(tokens, session_ids):
    def _normalize(text):
        result = str(text)
        for raw, token in tokens:
            if not raw:
                continue
            result = result.replace(raw, token)
            result = result.replace(raw.replace("\\", "/"), token)
        for session_id in session_ids:
            if session_id:
                result = result.replace(session_id, "<SESSION_ID>")
        return result
    return _normalize


def _scrub_report(value, normalize):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(
            value, **{
                field.name: _scrub_report(getattr(value, field.name), normalize)
                for field in dataclasses.fields(value)
            })
    if isinstance(value, tuple):
        return tuple(_scrub_report(item, normalize) for item in value)
    if isinstance(value, list):
        return [_scrub_report(item, normalize) for item in value]
    if isinstance(value, str):
        return normalize(value)
    return value


def _capture(args) -> dict:
    legacy_root = Path(args.legacy_root).resolve()
    legacy_code = legacy_root / "code"
    work_root = Path(args.work_root).resolve()
    work = work_root / "work"
    runtime_work = work_root / "work_runtime"
    for path in (work, runtime_work):
        path.mkdir(parents=True, exist_ok=True)
    _write_config(work)
    _write_config(runtime_work)

    sys.dont_write_bytecode = True
    if "deeparche" in sys.modules:
        raise RuntimeError("探针进程已加载其他 deeparche（PYTHONPATH 未隔离）")
    sys.path.insert(0, str(legacy_code))

    import deeparche
    if not Path(deeparche.__file__).resolve().is_relative_to(legacy_code):
        raise RuntimeError(f"deeparche 未解析到旧树: {deeparche.__file__}")

    import deeparche.orch.providers as providers
    providers.build_adapter = lambda **kwargs: _FakeAdapter()

    from deeparche import __version__ as legacy_version
    from deeparche.product.cli import main as cli_main
    from deeparche.product.cli import startup as startup_mod
    from deeparche.product.cli.commands import LOCAL_SPECS
    from deeparche.product.orch import approval_presenters
    from deeparche.product.orch.config import (SessionOverrides,
                                               resolve_effective_session,
                                               resolve_session_config)

    toml_config = cli_main._load_config_ready(str(work))
    session_defaults = resolve_session_config(toml_config)
    parser = cli_main._build_arg_parser(session_defaults, channel_names=("cli",))
    cli_args = parser.parse_args(["--allow-workdir", str(work)])
    cli_args.work_dir = str(work)

    startup_emit: list[list[str]] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assembled = cli_main._do_assemble(
            str(work), args=cli_args, startup=True,
            emit=lambda text, level="info": startup_emit.append([text, level]))
    startup_emit.extend([str(item.message), "warn"] for item in caught)

    result = assembled["result"]
    master_tools = assembled["master_tools"]
    components = assembled["components"]
    session_cfg = result.session_config
    cli_args.verbose = session_cfg.display_verbose
    cli_args.history_max = session_cfg.display_history_max
    cli_args.max_turns = session_cfg.max_turns
    cli_args.compact_soft = session_cfg.compact_soft
    cli_args.compact_hard = session_cfg.compact_hard
    cli_args.compact_force = session_cfg.compact_force
    cli_args.compact_tail = session_cfg.compact_tail
    cli_args.compact_tail_turns = session_cfg.compact_tail_turns

    gate = cli_main._startup_trust_gate(cli_args, str(work), show=False)
    snapshot_reason = str(
        getattr(components, "snapshot_unavailable_reason", "") or "")
    if snapshot_reason:
        startup_emit.append(list(startup_mod.snapshot_unavailable_notice(
            snapshot_reason)))

    active_spec = assembled["active_spec"]
    spec_projection = {
        "id": active_spec.id,
        "name": active_spec.name,
        "protocol": active_spec.protocol,
        "base_url": active_spec.base_url,
        "api_key": "<REDACTED>",
        "pricing": active_spec.pricing,
        "models": list(active_spec.models),
        "default_model": active_spec.default_model,
        "model_map": dict(active_spec.model_map),
        "append_suffix": bool(active_spec.append_suffix),
        "headers": dict(active_spec.headers),
        "timeout": float(active_spec.timeout),
        "max_retries": int(active_spec.max_retries),
    }
    plan = getattr(cli_args, "invocation_plan", None)
    exec_steps = tuple(getattr(plan, "exec_texts", ()) or ())
    command_names = cli_main._all_command_names(master_tools)
    subagent_configs = {
        name: _jsonable(config)
        for name, config in sorted(assembled["subagent_configs"].items())
    }
    parameters = {
        "version": legacy_version,
        "session_id": assembled["current_session_id"],
        "exec_steps": list(exec_steps),
        "active_spec": spec_projection,
        "start_model": assembled["start_model"],
        "pricing_source": str(assembled.get("pricing_source") or ""),
        "thinking": bool(cli_args.thinking),
        "thinking_effort": str(cli_args.thinking_effort or ""),
        "verbose": bool(cli_args.verbose),
        "agent_name": result.start_preset.name,
        "agent_desc": result.start_preset.description,
        "subagent_configs": subagent_configs,
        "subagent_policy": _jsonable(assembled["subagent_policy"]),
        "approval_desc": approval_presenters.resolve(str(work)).describe(),
        "sandbox_mode": str(
            (assembled["ctx_ref"] or {}).get("sandbox_mode") or "auto"),
        "notices": startup_emit,
        "work_dir": str(work),
        "trust_paths": _jsonable(tuple(gate.paths)),
        "tools": list(result.tools.names),
        "skills_count": len(components.discovered_skills),
        "commands": list(command_names),
        "compaction": {
            "soft": cli_args.compact_soft,
            "hard": cli_args.compact_hard,
            "force": cli_args.compact_force,
            "tail": cli_args.compact_tail,
            "turns": cli_args.compact_tail_turns,
        },
        "mcp_results": _jsonable(tuple(components.mcp_results)),
        "user_tools": _jsonable(tuple(components.user_tools)),
        "wordmark": [],
        "toml_config": _sanitize(toml_config),
    }
    required_params = set(
        inspect.signature(startup_mod.build_startup_report).parameters)
    missing_params = sorted(required_params - set(parameters))
    if missing_params:
        raise RuntimeError(
            f"startup fixture 未覆盖 build_startup_report 参数: {missing_params}")

    report = startup_mod.build_startup_report(
        version=parameters["version"],
        session_id=parameters["session_id"],
        exec_steps=tuple(parameters["exec_steps"]),
        active_spec=active_spec,
        start_model=parameters["start_model"],
        pricing_source=parameters["pricing_source"],
        thinking=parameters["thinking"],
        thinking_effort=parameters["thinking_effort"],
        verbose=parameters["verbose"],
        agent_name=parameters["agent_name"],
        agent_desc=parameters["agent_desc"],
        subagent_configs=assembled["subagent_configs"],
        subagent_policy=assembled["subagent_policy"],
        approval_desc=parameters["approval_desc"],
        sandbox_mode=parameters["sandbox_mode"],
        notices=tuple(tuple(item) for item in startup_emit),
        work_dir=parameters["work_dir"],
        trust_paths=tuple(gate.paths),
        tools=tuple(parameters["tools"]),
        skills_count=parameters["skills_count"],
        commands=tuple(parameters["commands"]),
        compaction=parameters["compaction"],
        mcp_results=tuple(components.mcp_results),
        user_tools=tuple(components.user_tools),
        wordmark=(),
        toml_config=toml_config,
    )
    golden_tokens = sorted([
        (str(runtime_work), "<WORK_RUNTIME>"),
        (str(work), "<WORKDIR>"),
        (str(work_root / "home"), "<HOME>"),
        (str(work_root / "tmp"), "<TMP>"),
        (str(work_root), "<SCRATCH>"),
        (str(legacy_code), "<LEGACY_CODE>"),
        (str(legacy_root), "<LEGACY>"),
        (str(Path(args.repo_root).resolve()), "<REPO>"),
    ], key=lambda pair: len(pair[0]), reverse=True)
    normalize = _text_normalizer(
        golden_tokens, [assembled["current_session_id"]])
    golden_lines = startup_mod.render(
        _scrub_report(report, normalize), density="normal", width=160,
        color=False)

    startup_fixture = {
        "parameters": parameters,
        "report": _jsonable(report),
        "session_config_effective": _jsonable(session_cfg),
        "session_overrides_cli": _jsonable(assembled["session_overrides"]),
        "golden_render": {"density": "normal", "width": 160, "color": False},
        "blocked": {
            "wordmark": "旧 main() 仅在 TTY 且非 quiet 时调用 make_wordmark()；"
                        "采集进程为非 TTY，wordmark 实际为空（不是猜测值）",
            "snapshot_unavailable_notice": "fixture 配置 [snapshot].enabled=false；"
                                           "旧树快照降级通知未被触发（notices 为空是"
                                           "该配置下的真实生效值）",
            "active_spec.api_key": "已脱敏（不采集凭据；旧值来自 fixture 环境变量）",
            "toml_config.**.api_key": "已脱敏（同 active_spec）",
        },
    }

    commands_fixture = _command_export(master_tools)
    commands_fixture["startup_commands"] = list(command_names)
    commands_fixture["startup_count"] = len(command_names)
    expected_commands = (set(master_tools.command_names())
                         | set(LOCAL_SPECS))
    if set(command_names) != expected_commands:
        raise RuntimeError("启动命令集合与旧 scoped registry/local 并集不一致")
    required_commands = {
        "/tools", "/skills", "/persistent", "/subagent-cancel", "/goal",
        "/todo", "/notices", "/mcp", "/code_index", "/feishu",
    }
    missing_commands = sorted(required_commands - expected_commands)
    if missing_commands:
        raise RuntimeError(f"旧 scoped registry 缺少关键命令: {missing_commands}")

    sample_overrides = SessionOverrides(
        max_turns=17, max_parallel_tools=5, compact_soft=0.41,
        compact_hard=0.79, compact_force=0.91, compact_tail=4096,
        compact_tail_turns=3,
    )
    effective_base = resolve_effective_session(toml_config)
    effective_sample = resolve_effective_session(
        toml_config, overrides=sample_overrides)
    effective_preset_sample = resolve_effective_session(
        toml_config, overrides=sample_overrides, preset=result.start_preset)

    from deeparche.product.api import ProductRuntime

    runtime = ProductRuntime(
        provider="legacy_fake", model="legacy-fake-model", api_key="k",
        work_dir=str(runtime_work), sandbox_mode="passthrough",
        load_env=False, session_overrides=sample_overrides,
    )
    runtime_session_cfg = runtime.assembly.session_config
    if runtime_session_cfg.max_turns != sample_overrides.max_turns:
        raise RuntimeError("ProductRuntime 未应用 SessionOverrides.max_turns")
    if runtime_session_cfg.compact_soft != sample_overrides.compact_soft:
        raise RuntimeError("ProductRuntime 未应用 SessionOverrides.compact_soft")
    compaction_obj = runtime.assembly.compaction
    compaction_projection = {
        key: _jsonable(getattr(compaction_obj, key))
        for key in (
            "max_tokens", "tail_tokens", "tail_turns", "soft_ratio",
            "hard_ratio", "force_ratio", "economy_min_tokens",
            "pinned_user_policy", "pinned_user_recent", "pinned_user_tokens",
            "pinned_window_frac", "tail_window_frac",
            "max_consecutive_compactions", "no_response_timeout_s",
        )
    }
    enqueue_events: list[dict] = []
    runtime.input_queue.set_event_sink(
        lambda event, payload: enqueue_events.append({
            "event": event,
            "kind": payload.get("kind"),
            "source": payload.get("source"),
        }) if event in ("enqueue", "control") else None)
    turn_events: list[dict] = []
    turn = runtime.run("capture ping", on_event=turn_events.append)
    runtime.input_queue.set_event_sink(None)
    runtime_session_id = runtime.session_id
    done_usage = None
    for event in turn_events:
        if getattr(event, "type", "") == "done" and getattr(event, "usage", None):
            usage = event.usage
            done_usage = {
                key: _jsonable(getattr(usage, key))
                for key in (
                    "input_tokens", "output_tokens", "reasoning_tokens",
                    "cache_read_tokens", "cache_miss_tokens", "estimated",
                    "calls",
                )
            }
            break
    runtime_fixture = {
        "session_overrides_default": _jsonable(SessionOverrides()),
        "session_overrides_sample": _jsonable(sample_overrides),
        "effective_session": {
            "from_toml": _jsonable(effective_base),
            "from_toml_plus_sample_overrides": _jsonable(effective_sample),
            "from_toml_plus_preset_plus_sample_overrides": _jsonable(
                effective_preset_sample),
            "cli_assembly": _jsonable(session_cfg),
            "product_runtime": _jsonable(runtime_session_cfg),
        },
        "product_runtime": {
            "session_id": runtime.session_id,
            "sandbox_mode": runtime.sandbox_mode,
            "sandbox_source": getattr(runtime, "_sandbox_source", ""),
            "start_preset": {
                "name": runtime.assembly.start_preset.name,
                "description": runtime.assembly.start_preset.description,
                "mode": runtime.assembly.start_preset.mode,
            },
            "subagent_configs": sorted(runtime.assembly.subagent_configs),
            "subagent_policy": _jsonable(runtime.assembly.subagent_policy),
            "tools": sorted(runtime.assembly.tools.names),
            "commands": sorted(runtime.assembly.tools.command_names()),
            "compaction": compaction_projection,
        },
        "first_turn": {
            "task": "capture ping",
            "final_content": turn.final_content,
            "cancelled": bool(turn.cancelled),
            "dropped": int(turn.dropped),
            "abort_reason": turn.abort_reason,
            "event_types": [getattr(event, "type", type(event).__name__)
                            for event in turn_events],
            "done_usage": done_usage,
            "compaction_event_count": sum(
                1 for event in turn_events
                if getattr(event, "type", "") == "compaction"),
            "enqueue_events": enqueue_events,
            "blocked": {
                "usage_event": "旧 LLMClient 无独立 usage 事件；usage 随 done 事件携带；"
                               "fake adapter 未返回 usage ⇒ 引擎估算（estimated=true）",
            },
        },
        "blocked": {
            "compaction_actual": "首轮消息量远低于阈值，事件为压缩检查（非实际压缩）；"
                                 "记录事件数与生效阈值",
        },
    }
    runtime.close()

    return {
        "startup": startup_fixture,
        "commands": commands_fixture,
        "runtime": runtime_fixture,
        "behaviors": _capture_behaviors(legacy_code),
        "golden": [str(line) for line in golden_lines],
        "session_ids": [assembled["current_session_id"], runtime_session_id],
        "meta": {
            "legacy_version": legacy_version,
            "probe_python": sys.version.split()[0],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-root", required=True)
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--legacy-commit", default="")
    parser.add_argument("--repo-root", default="")
    args = parser.parse_args()
    try:
        payload = _capture(args)
        payload["meta"]["legacy_commit"] = args.legacy_commit
        out = Path(args.out)
        with out.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2,
                      sort_keys=True)
            handle.write("\n")
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
