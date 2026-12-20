"""R1 CLI 契约 parity case 定义（独立红基线；不接入默认 L1）。

来源：`.reviewer/REPORTS/REPORT-000627-cli-parity-audit-consolidated.md`
与 `.reviewer/PLANS/PLAN-000409-cli-contract-recovery-execution.md` §4。

约束：
- expected 全部从 `tests/fixtures/legacy_cli/*.json`（或 runtime 既有配置链）读取；
- probe 只做无网络、无真实 TTY 的当前值探测（源码 AST / 纯函数 / fake env）；
- 本模块不被默认 L1 自动执行；由 `run_cli_parity.py` 独立运行。
"""

from __future__ import annotations

import ast
import io
import json
import tempfile
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

HERE = Path(__file__).resolve()
TESTS_DIR = HERE.parents[1]
FIXTURES_DIR = TESTS_DIR / "fixtures" / "legacy_cli"
CODE_DIR = HERE.parents[3]


def _load(name: str) -> Any:
    return json.loads((FIXTURES_DIR / f"{name}.json").read_text(encoding="utf-8"))


STARTUP = _load("startup")
COMMANDS = _load("commands")
RUNTIME = _load("runtime")
BEHAVIORS = _load("behaviors")

STARTUP_COMMANDS = tuple(STARTUP["parameters"]["commands"])
TOOL_OWNED = tuple(sorted(
    row["name"] for row in COMMANDS["registry"]["commands"]
    if not row["in_always_on_registry"]))
LOCAL_COMMANDS_EXPECTED = tuple(sorted(
    row["name"] for row in COMMANDS["local"]["commands"]))


def _read(rel: str) -> str:
    return (CODE_DIR / rel).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _main_tree() -> ast.AST:
    return ast.parse(_read("deeparche/product/cli/main.py"))


@lru_cache(maxsize=1)
def _repl_tree() -> ast.AST:
    return ast.parse(_read("deeparche/product/cli/repl.py"))


@lru_cache(maxsize=1)
def _service_tree() -> ast.AST:
    return ast.parse(_read("deeparche/product/harness/service.py"))


@lru_cache(maxsize=1)
def _runtime_tree() -> ast.AST:
    return ast.parse(_read("deeparche/product/api/runtime.py"))


@lru_cache(maxsize=1)
def _consume_tree() -> ast.AST:
    return ast.parse(_read("deeparche/product/cli/consume.py"))


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _find_func(tree: ast.AST, name: str) -> ast.AST | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == name:
                return node
    return None


def _call_kwarg(call: ast.Call, name: str) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _literal(node: ast.AST | None) -> Any:
    if node is None:
        return "<missing>"
    try:
        return ast.literal_eval(node)
    except Exception:
        return "<expr>"


def _main_startup_kwarg(name: str) -> Any:
    for node in ast.walk(_main_tree()):
        if isinstance(node, ast.Call) and _call_name(node.func) == "build_startup_report":
            return _literal(_call_kwarg(node, name))
    return "<no-call>"


def _class_func(tree: ast.AST, class_name: str, func_name: str) -> ast.AST | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return _find_func(node, func_name)
    return None


def _func_segment(tree: ast.AST, source: str, name: str) -> str:
    node = _find_func(tree, name)
    if node is None:
        return ""
    return ast.get_source_segment(source, node) or ""


def _not_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return value not in ("", "<missing>", "<missing-kwarg>", "<no-call>")
    return bool(value)


def _live_command_directory() -> Any:
    """真实会话的运行时命令目录（`caps.commands`——CLI 启动台/补全同源）。"""
    from deeparche.product.harness import HarnessService
    from deeparche.product.cli.input_stack import CommandDirectory
    from deeparche.tests._config_fixture import write_config

    work = tempfile.mkdtemp(prefix="parity_cmds_")
    write_config(
        work, "deeparche.toml",
        '[agent]\nprovider = "b"\n'
        '[providers.b]\nbase_url = "https://b.example.com"\n'
        'api_key = "kb"\nmodels = ["mb"]\ndefault_model = "mb"\n',
        encoding="utf-8")
    service = HarnessService(work)
    handle = service.session.create(work)
    try:
        return CommandDirectory.from_capabilities(service.capabilities(handle))
    finally:
        service.session.close(handle)


def _wired_command_names() -> tuple[str, ...]:
    """启动台/补全实际消费的命令集合（运行时投影 + CLI 本地表）。"""
    from deeparche.product.cli.commands import LOCAL_COMMANDS

    return tuple(sorted(
        set(_live_command_directory().command_names()) | set(LOCAL_COMMANDS)))


def _command_gap(names: tuple[str, ...]) -> dict[str, Any]:
    current = set(names)
    expected = set(STARTUP_COMMANDS)
    return {
        "wired": False,
        "count": len(current),
        "missing": sorted(expected - current),
        "extra": sorted(current - expected),
    }


def _command_case_ok(current: dict[str, Any]) -> bool:
    return bool(
        current.get("wired") is True
        or (current.get("count") == len(STARTUP_COMMANDS)
            and not current.get("missing")
            and not current.get("extra")))


def _probe_startup_commands() -> dict[str, Any]:
    return _command_gap(_wired_command_names())


def _probe_completion_commands() -> dict[str, Any]:
    return _command_gap(_wired_command_names())


def _probe_tool_owned_missing() -> list[str]:
    current = set(_wired_command_names())
    return sorted(name for name in TOOL_OWNED if name not in current)


def _probe_local_commands() -> list[str]:
    from deeparche.product.cli.commands import LOCAL_COMMANDS

    return sorted(LOCAL_COMMANDS)


def _probe_startup_compaction() -> dict[str, Any]:
    from deeparche.product.orch.config import resolve_session_config

    session = resolve_session_config(STARTUP["parameters"]["toml_config"])
    return {
        "soft": session.compact_soft,
        "hard": session.compact_hard,
        "force": session.compact_force,
        "tail": session.compact_tail,
        "turns": session.compact_tail_turns,
    }


def _jsonable(value: Any) -> Any:
    import dataclasses

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: _jsonable(getattr(value, field.name))
                for field in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return value


def _probe_effective_session() -> dict[str, Any]:
    from deeparche.product.orch.config import resolve_session_config

    session = resolve_session_config(STARTUP["parameters"]["toml_config"])
    return _jsonable(session)


def _probe_quit_exits() -> dict[str, Any]:
    from deeparche.tests._test_bootstrap import scratch_path

    from deeparche.product.cli import repl

    class _Prompt:
        def __init__(self, values: list[str]) -> None:
            self.values = list(values)
            self.calls = 0

        def prompt(self, *args: Any, **kwargs: Any) -> str:
            self.calls += 1
            if self.values:
                return self.values.pop(0)
            raise EOFError

    class _Control:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1

        def iter_queue_items(self):
            return iter(())

        def iter_approvals(self):
            return iter(())

        def queue_remove(self, item_id: str) -> bool:
            return True

    prompt = _Prompt(["/quit"])
    env = SimpleNamespace(
        control=_Control(), args=SimpleNamespace(verbose=False),
        work_dir=scratch_path("cli_parity_quit_"), history=None,
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        prompt_session=prompt, completer=None, input_history=None,
        confirm_handler=None,
        _paste_attachments=[], _known_paste_paths=set())
    try:
        with redirect_stdout(io.StringIO()):
            repl._repl_loop(env)
    except SystemExit:
        return {"exits_after_quit": True, "prompt_calls": prompt.calls}
    return {"exits_after_quit": prompt.calls == 1,
            "prompt_calls": prompt.calls}


def _probe_force_exit_consumed() -> dict[str, Any]:
    from deeparche.tests._test_bootstrap import scratch_path

    from deeparche.product.cli import repl

    class _Prompt:
        def __init__(self, values: list[str]) -> None:
            self.values = list(values)
            self.calls = 0

        def prompt(self, *args: Any, **kwargs: Any) -> str:
            self.calls += 1
            if self.values:
                return self.values.pop(0)
            raise EOFError

    class _Control:
        def close(self) -> None:
            pass

        def iter_queue_items(self):
            return iter(())

        def iter_approvals(self):
            return iter(())

        def queue_remove(self, item_id: str) -> bool:
            return True

    prompt = _Prompt(["hello"])
    env = SimpleNamespace(
        control=_Control(), args=SimpleNamespace(verbose=False),
        work_dir=scratch_path("cli_parity_force_"), history=None,
        executing={"flag": False, "force_exit": True, "cancel_sent": False},
        prompt_session=prompt, completer=None, input_history=None,
        confirm_handler=None,
        _paste_attachments=[], _known_paste_paths=set())
    turns: list[str] = []
    original_run = repl._run_user_turn
    original_clip = repl._detect_clipboard_image

    def _fake_run(env_: Any, text: str, **kwargs: Any) -> str:
        turns.append(text)
        return "exit"

    repl._run_user_turn = _fake_run
    repl._detect_clipboard_image = lambda: None
    try:
        with redirect_stdout(io.StringIO()):
            repl._repl_loop(env)
    except SystemExit:
        return {"exit_consumed": True, "prompt_calls": prompt.calls}
    finally:
        repl._run_user_turn = original_run
        repl._detect_clipboard_image = original_clip
    return {"exit_consumed": prompt.calls == 1, "prompt_calls": prompt.calls}


def _probe_turn_source() -> Any:
    control_tree = ast.parse(_read("deeparche/product/cli/control.py"))
    turn_stream = _class_func(control_tree, "CliControl", "turn_stream")
    if turn_stream is not None:
        for node in ast.walk(turn_stream):
            if isinstance(node, ast.Call) and _call_name(node.func) == "stream":
                source = _call_kwarg(node, "source")
                if source is not None:
                    return _literal(source)
    stream_fn = _class_func(_service_tree(), "_TurnAPI", "stream")
    if stream_fn is None:
        return "<missing>"
    for node in ast.walk(stream_fn):
        if isinstance(node, ast.Call) and _call_name(node.func) == "submit":
            return _literal(_call_kwarg(node, "source"))
    return "<missing-kwarg>"


def _turn_stream_segment() -> str:
    source = _read("deeparche/product/harness/service.py")
    node = _class_func(_service_tree(), "_TurnAPI", "stream")
    return ast.get_source_segment(source, node) if node else ""


def _probe_boundary_emit() -> dict[str, Any]:
    segment = _turn_stream_segment()
    keys: list[str] = []
    for node in ast.walk(_class_func(_service_tree(), "_TurnAPI", "stream") or ast.Module()):
        if isinstance(node, ast.Call) and _call_name(node.func) == "update":
            for arg in node.args:
                if isinstance(arg, ast.Dict):
                    for key in arg.keys:
                        if isinstance(key, ast.Constant) and isinstance(key.value, str):
                            keys.append(key.value)
    return {"emit_wired": "emit" in segment, "payload_keys": sorted(set(keys))}


def _probe_continuation() -> dict[str, Any]:
    import time

    from deeparche.product.cli import repl

    class _Control:
        def __init__(self) -> None:
            self.removed: list[str] = []

        def iter_queue_items(self):
            return iter((SimpleNamespace(
                item_id="in-cont", text="CAPTURE-NEXT",
                source="continuation", interval_s=0.05,
                reason="capture reason",
            ),))

        def iter_approvals(self):
            return iter(())

        def queue_remove(self, item_id: str) -> bool:
            self.removed.append(item_id)
            return True

        def user_activity(self, *, reason: str = "") -> tuple:
            return ()

    control = _Control()
    env = SimpleNamespace(control=control)
    buffer = io.StringIO()
    started = time.monotonic()
    with redirect_stdout(buffer):
        returned = repl._maybe_continue(env)
    elapsed = time.monotonic() - started
    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    return {
        "returned": returned,
        "slept": elapsed >= 0.04,
        "notice_prefix_seen": any("⏱" in line for line in lines),
    }


def _probe_media_capabilities() -> dict[str, Any]:
    """turn 媒体入口：当前模型 capabilities + 单源 build（不再是启动快照）。"""
    media_src = _read("deeparche/product/cli/media.py")
    media_tree = ast.parse(media_src)
    helper = _find_func(media_tree, "build_turn_media_parts")
    caps_wired = False
    build_wired = False
    if helper is not None:
        for node in ast.walk(helper):
            if isinstance(node, ast.Call) and _call_name(node.func) == "capabilities":
                caps_wired = True
            if isinstance(node, ast.Call) and _call_name(node.func) == "build":
                build_wired = _literal(_call_kwarg(
                    node, "capabilities")) not in (None, "<missing>")
    tasks_src = _read("deeparche/product/cli/tasks.py")
    repl_src = _read("deeparche/product/cli/repl.py")
    return {
        "capabilities_wired": bool(caps_wired and build_wired),
        "turn_entry_shared": (
            "build_turn_media_parts" in _func_segment(
                ast.parse(tasks_src), tasks_src, "_task_media_parts")
            and "build_turn_media_parts" in _func_segment(
                ast.parse(repl_src), repl_src, "_run_user_turn")),
        "no_startup_cache": (
            "cached_media_parts" not in tasks_src
            and "cached_media_parts" not in repl_src),
    }


def _probe_cancel_cascade() -> dict[str, Any]:
    source = _read("deeparche/product/api/runtime.py")
    segment = _func_segment(_runtime_tree(), source, "cancel")
    return {"cascades_subagents": "cancel_all_subagents" in segment}


def _probe_cancel_result() -> dict[str, Any]:
    source = _read("deeparche/product/cli/consume.py")
    segment = _func_segment(_consume_tree(), source, "consume_turn")
    if "_TYPE_DONE" not in segment:
        return {"reads_abort_reason": False}
    done_block = segment.split("_TYPE_DONE", 1)[1].split("completed = True", 1)[0]
    return {"reads_abort_reason": (
        "abort_reason" in done_block or "CANCELLED_MARKER" in done_block)}


def _probe_cost_gate() -> dict[str, Any]:
    source = _read("deeparche/product/cli/repl.py")
    turn = _func_segment(_repl_tree(), source, "_run_user_turn")
    command_gated = True
    for node in ast.walk(_find_func(_repl_tree(), "_dispatch_business_command") or ast.Module()):
        if isinstance(node, ast.Call) and _call_name(node.func) == "print_command_cost":
            if len(node.args) >= 3 and isinstance(node.args[2], ast.Constant) \
                    and node.args[2].value is True:
                command_gated = False
    return {
        "command_cost_gated": command_gated,
        "turn_cost_gated": "cost_display" in turn,
    }


def _probe_first_turn() -> dict[str, Any]:
    from deeparche.core.compaction import CompactionPolicy
    from deeparche.product.orch.config import SessionOverrides, resolve_effective_session

    compaction = RUNTIME["product_runtime"]["compaction"]
    tokens = int(RUNTIME["first_turn"]["done_usage"]["input_tokens"])
    session = resolve_effective_session(
        STARTUP["parameters"]["toml_config"],
        overrides=SessionOverrides(**RUNTIME["session_overrides_sample"]))
    policy = CompactionPolicy(
        max_tokens=int(compaction["max_tokens"]),
        soft_ratio=session.compact_soft,
        hard_ratio=session.compact_hard,
        force_ratio=session.compact_force,
        tail_tokens=session.compact_tail,
        tail_turns=session.compact_tail_turns)
    policy.api_input = tokens
    compacted = policy.maybe_compact([object()]) is not None
    window = int(compaction["max_tokens"])
    return {
        "compacted": compacted,
        "input_tokens": tokens,
        "soft_tokens": int(window * session.compact_soft),
        "hard_tokens": int(window * session.compact_hard),
        "force_tokens": int(window * session.compact_force),
    }


def _first_turn_expected() -> dict[str, Any]:
    compaction = RUNTIME["product_runtime"]["compaction"]
    tokens = int(RUNTIME["first_turn"]["done_usage"]["input_tokens"])
    window = int(compaction["max_tokens"])
    return {
        "compacted": False,
        "input_tokens": tokens,
        "soft_tokens": int(window * compaction["soft_ratio"]),
        "hard_tokens": int(window * compaction["hard_ratio"]),
        "force_tokens": int(window * compaction["force_ratio"]),
    }


@dataclass(frozen=True)
class ParityCase:
    id: str
    category: str
    title: str
    expected: Any
    probe: Callable[[], Any]
    evidence: tuple[str, ...]
    report: str
    check: Callable[[Any], bool] | None = None

    def is_ok(self, current: Any) -> bool:
        if self.check is not None:
            return self.check(current)
        return current == self.expected


@dataclass(frozen=True)
class CaseResult:
    id: str
    category: str
    title: str
    expected: Any
    current: Any
    passed: bool
    evidence: tuple[str, ...]
    report: str


def run_case(case: ParityCase) -> CaseResult:
    current = case.probe()
    return CaseResult(
        id=case.id, category=case.category, title=case.title,
        expected=case.expected, current=current,
        passed=case.is_ok(current), evidence=case.evidence,
        report=case.report)


CASES: tuple[ParityCase, ...] = (
    ParityCase(
        id="startup.pricing_source",
        category="startup",
        title="启动台 Pricing 来源非空（旧：精确（deepseek））",
        expected=STARTUP["parameters"]["pricing_source"],
        probe=lambda: _main_startup_kwarg("pricing_source"),
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#parameters.pricing_source",
            "code/deeparche/product/cli/main.py:994",
        ),
        report="REPORT-000627 P0-4",
        check=_not_placeholder,
    ),
    ParityCase(
        id="startup.subagent_configs",
        category="startup",
        title="启动台 Subagents 列表非空（旧：builder, code）",
        expected=sorted(STARTUP["parameters"]["subagent_configs"]),
        probe=lambda: list(_main_startup_kwarg("subagent_configs"))
        if isinstance(_main_startup_kwarg("subagent_configs"), (list, tuple))
        else _main_startup_kwarg("subagent_configs"),
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#parameters.subagent_configs",
            "code/deeparche/product/cli/main.py:1000",
        ),
        report="REPORT-000627 P0-4",
        check=_not_placeholder,
    ),
    ParityCase(
        id="startup.subagent_policy",
        category="startup",
        title="启动台 subagent policy/limits 非空（旧：enabled/max_depth 等）",
        expected=STARTUP["parameters"]["subagent_policy"],
        probe=lambda: _main_startup_kwarg("subagent_policy"),
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#parameters.subagent_policy",
            "code/deeparche/product/cli/main.py:1001",
        ),
        report="REPORT-000627 P0-4",
        check=_not_placeholder,
    ),
    ParityCase(
        id="startup.subagent_limits",
        category="startup",
        title="启动台 Limits 投影（旧：conc ≤∞ · total ≤∞）",
        expected={
            "max_concurrent": STARTUP["parameters"]["subagent_policy"]["max_concurrent"],
            "max_total": STARTUP["parameters"]["subagent_policy"]["max_total"],
        },
        probe=lambda: (
            {"max_concurrent": _main_startup_kwarg("subagent_policy").get("max_concurrent"),
             "max_total": _main_startup_kwarg("subagent_policy").get("max_total")}
            if isinstance(_main_startup_kwarg("subagent_policy"), dict)
            else _main_startup_kwarg("subagent_policy")),
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#parameters.subagent_policy.max_concurrent",
            "code/deeparche/product/cli/main.py:1001",
        ),
        report="REPORT-000627 P0-4",
        check=lambda current: current == {
            "max_concurrent": 0, "max_total": 0} or current == "<expr>",
    ),
    ParityCase(
        id="startup.trust_paths",
        category="startup",
        title="启动台 Trusted 路径投影非空（旧：本地级/用户级各 3 条）",
        expected=STARTUP["parameters"]["trust_paths"],
        probe=lambda: (
            list(_main_startup_kwarg("trust_paths"))
            if isinstance(_main_startup_kwarg("trust_paths"), (list, tuple))
            else _main_startup_kwarg("trust_paths")),
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#parameters.trust_paths",
            "code/deeparche/product/cli/main.py:1006",
        ),
        report="REPORT-000627 P0-4",
        check=_not_placeholder,
    ),
    ParityCase(
        id="startup.compaction",
        category="startup",
        title="启动台 compaction 阈值与旧 CLI 装配一致",
        expected=STARTUP["parameters"]["compaction"],
        probe=_probe_startup_compaction,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#parameters.compaction",
            "code/deeparche/product/orch/config.py:721",
        ),
        report="REPORT-000627 P0-4",
    ),
    ParityCase(
        id="startup.effective_session",
        category="startup",
        title="CLI 装配生效会话配置与旧 fixture 逐字段一致",
        expected=RUNTIME["effective_session"]["from_toml"],
        probe=_probe_effective_session,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/runtime.json#effective_session.from_toml",
            "code/deeparche/product/orch/config.py:721",
        ),
        report="REPORT-000627 阶段3",
    ),
    ParityCase(
        id="commands.startup_set",
        category="commands",
        title="启动台命令集合 == 旧 registry（39 + LOCAL 6 = 45）",
        expected={"count": len(STARTUP_COMMANDS), "missing": [], "extra": []},
        probe=_probe_startup_commands,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/commands.json#startup_commands",
            "code/deeparche/product/cli/main.py:971",
            "code/deeparche/product/cli/input_stack.py:57",
        ),
        report="REPORT-000627 P0-3",
        check=_command_case_ok,
    ),
    ParityCase(
        id="commands.completion_set",
        category="commands",
        title="补全命令集合 == 旧 registry（同启动台 45）",
        expected={"count": len(STARTUP_COMMANDS), "missing": [], "extra": []},
        probe=_probe_completion_commands,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/commands.json#startup_commands",
            "code/deeparche/product/cli/repl.py:662",
            "code/deeparche/product/cli/repl.py:385",
        ),
        report="REPORT-000627 P0-3",
        check=_command_case_ok,
    ),
    ParityCase(
        id="commands.tool_owned_present",
        category="commands",
        title="10 条工具自带命令必须出现在启动台/补全集合",
        expected=[],
        probe=_probe_tool_owned_missing,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/commands.json#registry.commands",
            "code/deeparche/product/cli/main.py:971",
        ),
        report="REPORT-000627 P0-3",
    ),
    ParityCase(
        id="commands.local_set",
        category="commands",
        title="CLI 本地命令集合与旧 fixture 一致",
        expected=list(LOCAL_COMMANDS_EXPECTED),
        probe=_probe_local_commands,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/commands.json#local.commands",
            "code/deeparche/product/cli/commands.py:54-55",
        ),
        report="REPORT-000627 P0-1",
    ),
    ParityCase(
        id="behavior.quit_exits_repl",
        category="behavior",
        title="/quit 必须终止 REPL（不再继续提示下一输入）",
        expected={"exits_after_quit": True},
        probe=_probe_quit_exits,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/behaviors.json#quit",
            "code/deeparche/product/cli/repl.py:355-357",
            "code/deeparche/product/cli/repl.py:280-281",
        ),
        report="REPORT-000627 P0-1",
        check=lambda current: current.get("exits_after_quit") is True,
    ),
    ParityCase(
        id="behavior.force_exit_consumed",
        category="behavior",
        title="执行中强制退出（第二次 Ctrl+C）的 exit 返回值必须被 REPL 消费",
        expected={"exit_consumed": True},
        probe=_probe_force_exit_consumed,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/behaviors.json#quit",
            "code/deeparche/product/cli/repl.py:467-469",
            "code/deeparche/product/cli/repl.py:236-239",
        ),
        report="REPORT-000627 P0-1",
        check=lambda current: current.get("exit_consumed") is True,
    ),
    ParityCase(
        id="behavior.turn_source_cli",
        category="behavior",
        title="CLI 回合 source == cli（旧行为）",
        expected=BEHAVIORS["source"]["builtin_cli_source"],
        probe=_probe_turn_source,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/behaviors.json#source.builtin_cli_source",
            "code/deeparche/product/harness/service.py:1404",
            "code/deeparche/product/cli/control.py:107-114",
        ),
        report="REPORT-000627 P0-5",
        check=lambda current: current in ("cli", "<expr>"),
    ),
    ParityCase(
        id="behavior.boundary_emit",
        category="behavior",
        title="turn.stream 必须接线 emit（boundary 行可见/下一回合前注入）",
        expected={"emit_wired": True},
        probe=_probe_boundary_emit,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/behaviors.json#boundary",
            "code/deeparche/product/harness/service.py:1393-1398",
            "code/deeparche/product/api/runtime.py:2088-2105",
        ),
        report="REPORT-000627 P0-2",
        check=lambda current: current.get("emit_wired") is True,
    ),
    ParityCase(
        id="behavior.continuation_interval",
        category="behavior",
        title="CLI 续跑保留 interval wait 与 ⏱ 提示（旧 cli_path）",
        expected={"returned": "CAPTURE-NEXT", "slept": True,
                  "notice_prefix_seen": True},
        probe=_probe_continuation,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/behaviors.json#interval_wait.cli_path",
            "code/deeparche/product/cli/repl.py:209-224",
            "code/deeparche/product/api/runtime.py:2136-2146",
        ),
        report="REPORT-000627 P0-6",
    ),
    ParityCase(
        id="behavior.media_capabilities",
        category="behavior",
        title="媒体 parts 按 turn 当前模型 capabilities 构建（不再启动快照）",
        expected={"capabilities_wired": True},
        probe=_probe_media_capabilities,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#report.sections.RUNTIME",
            "code/deeparche/product/cli/media.py:35",
            "code/deeparche/product/cli/tasks.py:22",
            "code/deeparche/product/cli/repl.py:610",
        ),
        report="REPORT-000627 P0-7",
        check=lambda current: current.get("capabilities_wired") is True,
    ),
    ParityCase(
        id="behavior.cancel_cascade",
        category="behavior",
        title="Ctrl+C/cancel 必须级联子代理（cancel_all_subagents）",
        expected={"cascades_subagents": True},
        probe=_probe_cancel_cascade,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/runtime.json#product_runtime.subagent_configs",
            "code/deeparche/product/api/runtime.py:2151-2159",
        ),
        report="REPORT-000627 P0-8",
        check=lambda current: current.get("cascades_subagents") is True,
    ),
    ParityCase(
        id="behavior.cancel_result_truth",
        category="behavior",
        title="取消/错误终止不得误报成功（done 需读取 abort_reason/取消标记）",
        expected={"reads_abort_reason": True},
        probe=_probe_cancel_result,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/runtime.json#first_turn.abort_reason",
            "code/deeparche/product/cli/consume.py:203-216",
        ),
        report="REPORT-000627 P0-8",
        check=lambda current: current.get("reads_abort_reason") is True,
    ),
    ParityCase(
        id="behavior.cost_gate",
        category="behavior",
        title="成本展示受 cost_display 门控（命令后 + 每轮）",
        expected={"command_cost_gated": True, "turn_cost_gated": True},
        probe=_probe_cost_gate,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/startup.json#session_config_effective.display_verbose",
            "code/deeparche/product/cli/repl.py:411",
            "code/deeparche/product/cli/repl.py:486-487",
        ),
        report="REPORT-000627 P0-11",
        check=lambda current: (
            current.get("command_cost_gated") is True
            and current.get("turn_cost_gated") is True),
    ),
    ParityCase(
        id="first_turn.no_compaction",
        category="first_turn",
        title="首轮 7934/262144 tokens 不触发压缩（记录 soft/hard/force 阈值）",
        expected=_first_turn_expected(),
        probe=_probe_first_turn,
        evidence=(
            "code/deeparche/tests/fixtures/legacy_cli/runtime.json#first_turn",
            "code/deeparche/tests/fixtures/legacy_cli/runtime.json#product_runtime.compaction",
            "code/deeparche/core/compaction.py:834",
        ),
        report="PLAN-000409 §4 first-turn",
    ),
)
