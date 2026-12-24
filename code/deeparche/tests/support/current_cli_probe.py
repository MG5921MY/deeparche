"""E0 当前 CLI 面采集探针（只在当前树 PYTHONPATH 下运行，不进入产品运行路径）。

由 `tests/migration/capture_current_cli.py` 以子进程方式启动：
PYTHONPATH 指向当前树 `code/`，HOME/TEMP 隔离到当前运行目录；
LLM adapter 注入 fake（不触网、不读用户配置）。

采集面（test-only，不改产品代码）：
- startup 全字段 + 启动台 normal/quiet/verbose 渲染 golden；
- 命令/补全集合（Harness capabilities + CLI 本地命令）；
- --task/--exec/--session 计划与真实 CLI 退出码/输出；
- REPL 本地命令/退出/续跑/边界/成本/会话 ID；
- 审批面板渲染与非 TTY 决策；媒体/附件当前语义（默认自动 media 尚未迁移）；
- 非 CLI 渠道 fake Display 启停 + channel tools 装载/卸载。
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import inspect
import io
import json
import os
import sys
import time
import traceback
import warnings
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest import mock

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_REDACT_KEYS = {"api_key", "apikey", "token", "secret", "password"}
_DATA_URL = None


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
    raise TypeError(f"无法序列化对象: {type(value).__name__} {value!r}")


def _sanitize(value, key=None):
    if key is not None and str(key).lower() in _REDACT_KEYS:
        return "<REDACTED>"
    if isinstance(value, dict):
        return {str(k): _sanitize(v, k) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    return _jsonable(value)


def _normalize_part(part):
    """媒体 Part → 稳定投影（base64 只记录存在性）。"""
    return {
        "type": str(getattr(part, "type", "") or ""),
        "mime_type": str(getattr(part, "mime_type", "") or ""),
        "has_media_base64": bool(getattr(part, "media_base64", None)),
        "has_media_url": bool(getattr(part, "media_url", None)),
        "media_path": str(getattr(part, "media_path", "") or ""),
    }


def _project_messages(value, depth=0):
    """模型消息投影：data URL/长 base64 归一，保留结构判断 attachment 语义。"""
    global _DATA_URL
    import re
    if _DATA_URL is None:
        _DATA_URL = re.compile(r"data:[^;\"']+;base64,[A-Za-z0-9+/=]+")
    if depth > 24:
        return "<DEPTH>"
    if isinstance(value, dict):
        out = {}
        for k, v in sorted(value.items(), key=lambda pair: str(pair[0])):
            key = str(k)
            if key == "media_base64":
                out[key] = "<MEDIA_BASE64>" if v else ""
            elif key == "media_url":
                out[key] = "<MEDIA_URL>" if v else ""
            else:
                out[key] = _project_messages(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_project_messages(item, depth + 1) for item in value]
    if isinstance(value, str):
        text = _DATA_URL.sub("<DATA_URL>", value)
        if len(text) > 4000:
            text = text[:2000] + "...<TRUNCATED>"
        return text
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: _project_messages(getattr(value, field.name),
                                              depth + 1)
                for field in dataclasses.fields(value)}
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


def _capture_stdout(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


def _write_config(work: Path) -> None:
    conf = work / ".deeparche"
    conf.mkdir(parents=True, exist_ok=True)
    (conf / "deeparche.toml").write_text(
        "\n".join([
            "[agent]",
            'provider = "current_fake"',
            'model = "current-fake-model"',
            "",
            "[providers.current_fake]",
            'name = "Current Fake"',
            'base_url = "https://fake.invalid/v1"',
            'api_key = "${CURRENT_FAKE_KEY}"',
            'protocol = "compatible"',
            'pricing = "deepseek"',
            'models = ["current-fake-model"]',
            'default_model = "current-fake-model"',
            "",
            '[models."current-fake-model"]',
            "context_window = 262144",
            "max_output_tokens = 8192",
            'modalities = ["text", "image"]',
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
    (conf / ".env").write_text("CURRENT_FAKE_KEY=k\n", encoding="utf-8")


class _FakeAdapter:
    """当前 LLMClient 适配器契约（chat_stream/stream 归一化事件）。"""

    model = "current-fake-model"
    base_url = "https://fake.invalid/v1"
    api_key = "k"
    timeout = 120.0
    max_retries = 3
    thinking = None
    append_suffix = False
    headers: dict = {}
    prompt_cache = None
    _client = None
    max_output_tokens = 8192

    def __init__(self):
        self.calls = 0
        self.last_messages = []

    def stream(self, messages, tools=None, capabilities=None, **kwargs):
        self.calls += 1
        self.last_messages = _project_messages(messages)
        from deeparche.core.types import Usage
        yield {"type": "text", "delta": "capture-ok"}
        yield {"type": "done", "usage": Usage(
            input_tokens=1234, output_tokens=12,
            cache_read_tokens=0, cache_miss_tokens=1234)}

    def chat_stream(self, messages, tools=None, capabilities=None,
                    format=None, **kwargs):
        yield from self.stream(messages, tools, capabilities)

    def complete(self, messages):
        return "ok", None, None, None


_ADAPTER = _FakeAdapter()


@contextlib.contextmanager
def _fake_adapters():
    import deeparche.orch.providers as providers_mod
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **kwargs: _ADAPTER
    os.environ["CURRENT_FAKE_KEY"] = "k"
    try:
        yield
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("CURRENT_FAKE_KEY", None)


def _fake_png() -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)


def _plan_projection(parser, argv):
    from deeparche.product.cli.main import InvocationPlan
    args = parser.parse_args(list(argv))
    plan = getattr(args, "invocation_plan", None) or InvocationPlan()
    return {
        "argv": list(argv),
        "steps": [{"kind": type(step).__name__, "text": step.text}
                  for step in plan.steps],
        "exec_texts": list(plan.exec_texts),
        "has_task": bool(plan.has_task),
        "has_exec": bool(plan.has_exec),
    }


def _validation_once(fn, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = fn(*args)
        except SystemExit as exc:
            return {"code": int(exc.code or 0), "stdout": out.getvalue(),
                    "stderr": err.getvalue()}
    return {"code": 0, "result": _jsonable(result),
            "stdout": out.getvalue(), "stderr": err.getvalue()}


def _run_cli(cli_main, argv):
    out, err = io.StringIO(), io.StringIO()
    old = sys.argv
    sys.argv = list(argv)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                rc = cli_main.main()
                code = int(rc or 0)
            except SystemExit as exc:
                code = int(exc.code or 0)
    finally:
        sys.argv = old
    return {"argv": list(argv), "code": code,
            "stdout": out.getvalue(), "stderr": err.getvalue()}


def _command_export(service, handle, caps):
    from deeparche.product.cli.commands import LOCAL_SPECS
    from deeparche.product.cli.input_stack import (
        CommandDirectory, _all_command_names,
    )

    directory = CommandDirectory.from_capabilities(caps)
    rows = []
    for row in directory.list_commands():
        rows.append({
            "name": str(getattr(row, "name", "") or ""),
            "help": str(getattr(row, "help", "") or ""),
            "grammar": _jsonable(getattr(row, "grammar", None)),
            "origin": "harness_capabilities",
        })
    local = []
    for name, spec in sorted(LOCAL_SPECS.items()):
        local.append({
            "name": name,
            "help": spec.help,
            "grammar": _jsonable(spec.grammar),
            "origin": "cli_local",
        })
    all_names = list(_all_command_names(directory))
    candidates = {}
    try:
        raw = service.command.candidates(handle, "/")
        candidates = _jsonable(raw)
    except Exception as exc:                                   # noqa: BLE001
        candidates = {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "registry": {
            "canonical_count": len(rows),
            "commands": rows,
            "command_names": sorted(row["name"] for row in rows),
        },
        "local": {"count": len(local), "commands": local},
        "completion": {
            "canonical_count": len(rows),
            "command_names": directory.command_names(),
            "all_names": all_names,
            "slash_candidates": candidates,
        },
        "startup_commands": list(all_names),
        "startup_count": len(all_names),
        "required_commands_present": sorted(
            set(("/help", "/cost", "/sessions", "/model", "/tools",
                 "/skills", "/quit", "/display"))
            & set(all_names)),
    }


def _text_normalizer(tokens, session_id):
    def _normalize(text):
        result = str(text)
        for raw, token in tokens:
            if not raw:
                continue
            result = result.replace(raw, token)
            result = result.replace(raw.replace("\\", "/"), token)
            result = result.replace(raw.replace("/", "\\"), token)
        if session_id:
            result = result.replace(str(session_id), "<SESSION_ID>")
        return result
    return _normalize


def _scrub_report(value, normalize):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(
            value, **{
                field.name: _scrub_report(getattr(value, field.name),
                                          normalize)
                for field in dataclasses.fields(value)
            })
    if isinstance(value, tuple):
        return tuple(_scrub_report(item, normalize) for item in value)
    if isinstance(value, list):
        return [_scrub_report(item, normalize) for item in value]
    if isinstance(value, str):
        return normalize(value)
    return value


def _startup_fixture(service, handle, work: Path, toml_config: dict):
    import deeparche
    from deeparche.product.cli.main import (
        _active_agent_desc,
        _active_spec_from_startup,
        _approval_desc,
        _compaction_dict,
    )
    from deeparche.product.cli.startup import (
        build_startup_report, render,
    )
    from deeparche.product.cli.input_stack import (
        CommandDirectory, _all_command_names,
    )

    startup = service.startup(handle)
    caps = service.capabilities(handle)
    directory = CommandDirectory.from_capabilities(caps)
    command_names = tuple(_all_command_names(directory))
    compaction = _compaction_dict(caps)
    report = build_startup_report(
        version=str(getattr(deeparche, "__version__", "")),
        session_id=str(handle.session_ref.session_id),
        exec_steps=(),
        active_spec=_active_spec_from_startup(startup),
        start_model=str(getattr(startup, "model", "") or ""),
        pricing_source=str(getattr(startup, "pricing_source", "") or ""),
        thinking=bool(getattr(startup, "thinking", False)),
        thinking_effort=str(getattr(startup, "thinking_effort", "") or ""),
        verbose=False,
        agent_name=str(getattr(startup, "agent", "") or ""),
        agent_desc=_active_agent_desc(caps, startup.agent),
        subagent_configs=tuple(getattr(startup, "subagent_configs", ()) or ()),
        subagent_policy=dict(getattr(startup, "subagent_policy", {}) or {}),
        approval_desc=_approval_desc(str(work)),
        sandbox_mode=str(getattr(startup, "sandbox_mode", "") or "auto"),
        notices=(),
        work_dir=str(work),
        trust_paths=tuple(getattr(startup, "trust_paths", ()) or ()),
        tools=tuple(getattr(caps, "tools", ()) or ()),
        skills_count=len(getattr(caps, "skills", ()) or ()),
        commands=command_names,
        compaction=compaction,
        mcp_results=tuple(
            (row.name, row.connected, row.error)
            for row in (getattr(caps, "mcp", ()) or ())),
        user_tools=tuple(getattr(caps, "user_tools", ()) or ()),
        wordmark=(),
        toml_config=toml_config,
    )
    parameters = {
        "version": str(getattr(deeparche, "__version__", "")),
        "session_id": str(handle.session_ref.session_id),
        "exec_steps": [],
        "active_spec": {
            "id": str(getattr(startup, "provider", "") or ""),
            "name": str(getattr(startup, "provider_name", "") or ""),
            "base_url": str(getattr(startup, "endpoint", "") or ""),
            "protocol": str(getattr(startup, "protocol", "") or ""),
            "model_map": dict(getattr(startup, "model_map", None) or {}),
        },
        "start_model": str(getattr(startup, "model", "") or ""),
        "pricing_source": str(getattr(startup, "pricing_source", "") or ""),
        "thinking": bool(getattr(startup, "thinking", False)),
        "thinking_effort": str(getattr(startup, "thinking_effort", "") or ""),
        "verbose": False,
        "agent_name": str(getattr(startup, "agent", "") or ""),
        "agent_desc": _active_agent_desc(caps, startup.agent),
        "subagent_configs": list(
            getattr(startup, "subagent_configs", ()) or ()),
        "subagent_policy": dict(getattr(startup, "subagent_policy", {}) or {}),
        "approval_desc": _approval_desc(str(work)),
        "sandbox_mode": str(getattr(startup, "sandbox_mode", "") or ""),
        "notices": [],
        "work_dir": str(work),
        "trust_paths": _jsonable(
            tuple(getattr(startup, "trust_paths", ()) or ())),
        "tools": list(getattr(caps, "tools", ()) or ()),
        "skills_count": len(getattr(caps, "skills", ()) or ()),
        "commands": list(command_names),
        "compaction": compaction,
        "mcp_results": [
            [row.name, bool(row.connected), row.error]
            for row in (getattr(caps, "mcp", ()) or ())],
        "user_tools": list(getattr(caps, "user_tools", ()) or ()),
        "wordmark": [],
        "toml_config": _sanitize(toml_config),
    }
    golden = []
    work_root = work.parent
    tokens = sorted([
        (str(work_root / "work_runtime"), "<WORK_RUNTIME>"),
        (str(work_root / "work"), "<WORKDIR>"),
        (str(work_root / "home"), "<HOME>"),
        (str(work_root / "tmp"), "<TMP>"),
        (str(work_root), "<SCRATCH>"),
        (str(Path(__file__).resolve().parents[3]), "<CODE>"),
        (str(Path(__file__).resolve().parents[4]), "<REPO>"),
    ], key=lambda pair: len(pair[0]), reverse=True)
    normalize = _text_normalizer(
        tokens, str(handle.session_ref.session_id))
    scrubbed = _scrub_report(report, normalize)
    for density in ("quiet", "normal", "verbose"):
        golden.append(f"## density={density} width=160 color=False")
        golden.extend(
            str(line) for line in render(
                scrubbed, density=density, width=160, color=False))
        golden.append("")
    return {
        "parameters": parameters,
        "report": _jsonable(report),
        "startup_projection": _jsonable(startup),
        "capabilities_projection": _jsonable(caps),
        "render": {"width": 160, "color": False,
                   "densities": ["quiet", "normal", "verbose"]},
        "blocked": {
            "wordmark": "非 TTY 启动不生成 wordmark（main 只在 TTY 调用 "
                        "make_wordmark）——空值是当前真实值",
            "session": "session_id 为 pending 会话内部 ID（首次回合才物化）；"
                       "golden 中已归一为 <SESSION_ID>",
        },
    }, golden


def _parser_and_validation(toml_config: dict, work: Path):
    from deeparche.product.cli.main import (
        _build_arg_parser,
        _reject_removed_config_flags,
        _validate_cli_args,
    )
    from deeparche.product.orch.config import resolve_session_config

    parser = _build_arg_parser(resolve_session_config(toml_config),
                               channel_names=("cli", "demo"))
    plan = _plan_projection(parser, [
        "--task", "first", "--exec", "/cost", "--task", "second",
        "--session", "sid-1", "--work-dir", str(work)])
    empty_task = _validation_once(
        lambda: _validate_cli_args(parser.parse_args(["--task", "   "])))
    bad_session = _validation_once(
        lambda: _validate_cli_args(parser.parse_args(["--session", " sid "])))
    removed = _validation_once(lambda: _reject_removed_config_flags(
        ["deeparche", "--model", "x"]))
    allowed = _validation_once(lambda: _reject_removed_config_flags(
        ["deeparche", "--task", "--model", "as-task-text"]))
    return {
        "plan_order": plan,
        "empty_task": empty_task,
        "whitespace_session": bad_session,
        "removed_config_flag": removed,
        "task_exempts_removed_flag_token": allowed,
        "help_choices_include_enabled_channel": _help_choices(parser),
    }


def _help_choices(parser) -> dict:
    text = parser.format_help()
    lines = [line.strip() for line in text.splitlines()
             if "--channel" in line]
    return {"channel_lines": lines, "contains_cli_demo": "{cli,demo}" in text}


def _main_runs(cli_main, work: Path, untrusted: Path):
    cases = {
        "help": ["deeparche", "--work-dir", str(work), "--help"],
        "version": ["deeparche", "--version"],
        "task_success": ["deeparche", "--work-dir", str(work),
                         "--task", "surface probe"],
        "exec_cost": ["deeparche", "--work-dir", str(work),
                      "--exec", "/cost"],
        "exec_local_rejected": ["deeparche", "--work-dir", str(work),
                                "--exec", "/quit"],
        "exec_unknown": ["deeparche", "--work-dir", str(work),
                         "--exec", "/definitely-unknown"],
        "empty_task": ["deeparche", "--work-dir", str(work),
                       "--task", "   "],
        "session_missing": ["deeparche", "--work-dir", str(work),
                            "--session", "does-not-exist"],
        "removed_flag": ["deeparche", "--work-dir", str(work), "--model", "x"],
        "trust_refused": ["deeparche", "--work-dir", str(untrusted),
                          "--task", "x"],
        "channel_task_rejected": ["deeparche", "--work-dir", str(work),
                                  "--channel", "demo", "--task", "x"],
    }
    return {name: _run_cli(cli_main, argv)
            for name, argv in cases.items()}


class _FakePrompt:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0

    def prompt(self, *args, **kwargs):
        self.calls += 1
        if self.values:
            return self.values.pop(0)
        raise EOFError


class _FakeReplControl:
    def __init__(self, *, queue=None, boundary=(), session_id="sid-repl"):
        self.queue = list(queue or ())
        self.boundary_rows = tuple(boundary)
        self.session_id = session_id
        self.removed = []
        self.close_calls = 0
        self.activity = []

    def close(self):
        self.close_calls += 1

    def iter_queue_items(self):
        return iter(
            SimpleNamespace(**row) if isinstance(row, dict) else row
            for row in self.queue)

    def queue_page(self, *, limit=50, cursor=None):
        return SimpleNamespace(
            items=tuple(self.iter_queue_items()), next_cursor=None,
            has_more=False, depth=len(self.queue))

    def queue_remove(self, item_id):
        self.removed.append(item_id)
        return True

    def iter_approvals(self):
        return iter(())

    def approval_page(self, *, limit=50, cursor=None):
        return SimpleNamespace(
            items=(), next_cursor=None, has_more=False)

    def user_activity(self, *, reason=""):
        self.activity.append(reason)
        return ()

    def boundary(self):
        return self.boundary_rows

    def sessions(self, *, view="all", limit=50, cursor=None):
        return ()

    def iter_sessions(self, *, view="all", limit=500):
        return iter(())


def _repl_probes(work: Path, real_turn: dict | None = None):
    from deeparche.product.cli import display_state, repl
    from deeparche.product.cli.history import OutputHistory

    # /quit：终止循环 + 关闭 + 再见
    prompt = _FakePrompt(["/quit"])
    control = _FakeReplControl()
    env = SimpleNamespace(
        control=control, args=SimpleNamespace(verbose=False),
        work_dir=str(work), history=OutputHistory(),
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        prompt_session=prompt, completer=None, input_history=None,
        confirm_handler=None,
        _paste_attachments=[], _known_paste_paths=set())
    _, quit_out = _capture_stdout(repl._repl_loop, env)

    # 执行中强制退出：exit 返回值必须被 REPL 消费
    prompt2 = _FakePrompt(["hello"])
    control2 = _FakeReplControl()
    env2 = SimpleNamespace(
        control=control2, args=SimpleNamespace(verbose=False),
        work_dir=str(work), history=OutputHistory(),
        executing={"flag": False, "force_exit": True, "cancel_sent": False},
        prompt_session=prompt2, completer=None, input_history=None,
        confirm_handler=None,
        _paste_attachments=[], _known_paste_paths=set())
    original_run = repl._run_user_turn
    original_clip = repl._detect_clipboard_image
    turns = []

    def _fake_run(env_, text, **kwargs):
        turns.append(text)
        return "exit"

    repl._run_user_turn = _fake_run
    repl._detect_clipboard_image = lambda: None
    try:
        _, force_out = _capture_stdout(repl._repl_loop, env2)
    finally:
        repl._run_user_turn = original_run
        repl._detect_clipboard_image = original_clip

    # 续跑：continuation 行 + interval 提示 + queue_remove
    queue = [{"item_id": "in-cont", "text": "CAPTURE-NEXT",
              "source": "continuation", "interval_s": 0.05,
              "reason": "capture reason"}]
    cont_control = _FakeReplControl(queue=queue)
    cont_env = SimpleNamespace(control=cont_control)
    started = time.monotonic()
    cont_result, cont_out = _capture_stdout(repl._maybe_continue, cont_env)
    cont_elapsed = time.monotonic() - started

    # 边界行：输入前 drain（幂等投影）
    boundary_control = _FakeReplControl(
        boundary=(("background", "background result ready"),
                  ("hot_reload", "tools reloaded")))
    boundary_env = SimpleNamespace(control=boundary_control)
    _, boundary_out = _capture_stdout(repl._emit_boundary_rows, boundary_env)

    # 本地命令：/display 三态 + /t 转录 + 未知本地命令
    history = OutputHistory()
    history.add("tool_result", "line1\nline2", name="file_read")
    local_env = SimpleNamespace(
        control=None, args=SimpleNamespace(verbose=False),
        work_dir=str(work), history=history,
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        prompt_session=None, completer=None, input_history=None,
        confirm_handler=None,
        _paste_attachments=[], _known_paste_paths=set())
    display_state.set_display_mode("normal")
    local_results = {}
    try:
        for key, text in (
                ("display_status", "/display"),
                ("display_verbose", "/display verbose"),
                ("display_invalid", "/display bogus"),
                ("transcript_last", "/t"),
                ("transcript_all", "/t all"),
                ("transcript_shortcut", "/0"),
                ("unknown_local", "/unknown-local")):
            result, output = _capture_stdout(
                repl._handle_local_command, local_env, text)
            local_results[key] = {"returned": result, "output": output}
    finally:
        display_state.set_display_mode("normal")
    return {
        "ordinary_turn": real_turn or {"skipped": True},
        "quit": {"prompt_calls": prompt.calls,
                 "close_calls": control.close_calls, "output": quit_out},
        "force_exit": {"prompt_calls": prompt2.calls,
                       "turn_calls": turns, "output": force_out},
        "continuation": {
            "returned": cont_result,
            "slept": cont_elapsed >= 0.04,
            "removed": cont_control.removed,
            "output": cont_out,
        },
        "boundary": {"output": boundary_out},
        "local_commands": local_results,
    }


def _repl_ordinary_turn(service, handle, work: Path):
    from deeparche.product.cli import repl
    from deeparche.product.cli.history import OutputHistory

    prompt = _FakePrompt(["hello", "/quit"])
    control = _ControlAdapter(service, handle)
    env = SimpleNamespace(
        control=control, args=SimpleNamespace(verbose=False),
        work_dir=str(work), history=OutputHistory(),
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        prompt_session=prompt, completer=None, input_history=None,
        confirm_handler=None,
        context_window=262144, cost_display=True,
        _paste_attachments=[], _known_paste_paths=set())
    _, output = _capture_stdout(repl._repl_loop, env)
    return {
        "prompt_calls": prompt.calls,
        "output": output,
        "session_id": str(handle.session_ref.session_id),
    }


def _approval_probes(work: Path):
    from deeparche.product.cli import approval_ui
    from deeparche.product.orch import approval_presenters as presenters

    plans = {}
    presenters._reset_for_tests()
    try:
        auto = presenters.resolve(work, tty=False)
        plans["auto_non_tty"] = {
            "plan": _jsonable(auto), "describe": auto.describe(),
            "local_unavailable": presenters.local_unavailable(auto)}
        presenters.set_cli_presenter(work, "local")
        local = presenters.resolve(work, tty=False)
        plans["explicit_local_non_tty"] = {
            "plan": _jsonable(local), "describe": local.describe(),
            "local_unavailable": presenters.local_unavailable(local)}
        presenters.set_cli_presenter(work, "bus")
        bus = presenters.resolve(work, tty=True)
        plans["explicit_bus_tty"] = {
            "plan": _jsonable(bus), "describe": bus.describe(),
            "local_unavailable": presenters.local_unavailable(bus)}
    finally:
        presenters._reset_for_tests()

    args_cases = {
        "command_dict": approval_ui._format_approval_args(
            {"command": "git status"}),
        "path_dict": approval_ui._format_approval_args(
            {"path": "a.py", "reason": "read file"}),
        "plain_string": approval_ui._format_approval_args("raw"),
        "none": approval_ui._format_approval_args(None),
    }
    panel, panel_out = _capture_stdout(
        approval_ui._print_tool_panel, "file_read",
        '{"path": "a.py"}', "read · 本机", "permission rule",
        "read file", "主代理")
    decision, dialog_out = _capture_stdout(
        approval_ui._approval_dialog, "file_read",
        '{"path": "a.py"}', "read · 本机", "permission rule",
        "read file", source="主代理")
    return {
        "presenter_plans": plans,
        "format_args": args_cases,
        "panel_output": panel_out,
        "non_tty_dialog": {"decision": decision, "output": dialog_out},
        "unverified": {
            "tty_buttons": "TTY 按键 approve/deny/remember 未驱动（非 TTY 环境）；"
                           "已覆盖面板渲染与非 TTY 安全拒绝",
        },
    }


def _media_probes(work: Path):
    from deeparche.product.cli.media import _resolve_paste_markers
    from deeparche.orch.service.media import build_media_parts

    media_dir = work / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    png = media_dir / "probe.png"
    png.write_bytes(_fake_png())
    txt = media_dir / "probe.wav"
    txt.write_bytes(b"RIFF\x00\x00\x00\x00WAVEprobe")
    args = SimpleNamespace(image=[str(png)], audio=[str(txt)], video=None)
    multimodal, multimodal_errors = build_media_parts(
        args, capabilities={"modalities": ["text", "image"]})
    text_only, text_only_errors = build_media_parts(
        args, capabilities={"modalities": ["text"]})
    url_args = SimpleNamespace(image=["https://example.invalid/remote.png"],
                               audio=None, video=None)
    url_parts, url_errors = build_media_parts(
        url_args, capabilities={"modalities": ["text", "image"]})
    cleaned, paste_parts = _resolve_paste_markers(
        "[Image 1] describe", [{"marker": "[Image 1]", "path": str(png)}])
    return {
        "direct_parts": {
            "multimodal": [_normalize_part(p) for p in multimodal],
            "multimodal_errors": list(multimodal_errors),
            "text_only": [_normalize_part(p) for p in text_only],
            "text_only_errors": list(text_only_errors),
            "url": [_normalize_part(p) for p in url_parts],
            "url_errors": list(url_errors),
        },
        "paste_markers": {
            "cleaned_text": cleaned,
            "parts": [_normalize_part(p) for p in paste_parts],
        },
        "note": ("当前 CLI 直接媒体参数（--image/--audio/--video）仍按模型 "
                 "capabilities 编码或路径化；与 InputAttachment 的自动 "
                 "media_parts 行为分开记录"),
    }


def _attachment_probes(service, handle, work: Path):
    from deeparche.product.orch.input_attachment import InputAttachmentRef

    media_dir = work / "attachment-src"
    media_dir.mkdir(parents=True, exist_ok=True)
    image = media_dir / "photo.png"
    image.write_bytes(_fake_png())
    note = media_dir / "note.txt"
    note.write_text("attachment probe", encoding="utf-8")

    image_ref = service.input.attach(
        handle, "photo.png", "image/png", image.read_bytes())
    note_ref = service.input.attach(
        handle, "note.txt", "text/plain", note.read_bytes())
    before_storage = service.input.storage(handle)
    _ADAPTER.calls = 0
    _ADAPTER.last_messages = []
    events = []
    stream = service.turn.stream(
        handle, "attachment probe",
        attachments=[image_ref.attachment_id, note_ref.attachment_id])
    for event in stream:
        events.append(str(getattr(event, "type", "") or
                          type(event).__name__))
    after_storage = service.input.storage(handle)
    signatures = {}
    for name in ("submit", "stream", "run"):
        fn = getattr(service.turn, name)
        signatures[name] = {
            "parameters": [str(param) for param in
                           inspect.signature(fn).parameters.values()],
            "has_attachment_media": "attachment_media" in
                                    inspect.signature(fn).parameters,
        }
    refs = []
    for ref in (image_ref, note_ref):
        row = _jsonable(ref)
        row["created_at"] = "<TS>"
        refs.append(row)
    user_messages = [
        row for row in (_ADAPTER.last_messages or ())
        if str(row.get("role") or "") == "user"]
    return {
        "public_signatures": signatures,
        "refs": refs,
        "turn_events": events,
        "last_user_message": user_messages[-1] if user_messages else None,
        "model_messages_note": "只记录最后一条 user 消息投影（系统提示/工作区"
                               "上下文随产品文档变化，不属于 CLI 附件语义）",
        "storage_before_turn": _jsonable(before_storage),
        "storage_after_turn": _jsonable(after_storage),
        "current_behavior": {
            "image": "DEC-000128 生效：image 附件默认只生成文本路径块，"
                     "不自动生成 media_parts",
            "non_image": "非图片附件默认只生成文本路径块，不生成 media part",
            "attachment_media_argument": "turn.submit/stream/run 均提供 "
                                         "attachment_media=path|auto（默认 path；"
                                         "auto 才在 turn 组装期按模型能力生成 "
                                         "media_parts）",
            "path_block": "文本路径块对所有附件始终保留（auto 模式亦然）",
        },
    }


def _business_command_probes(control, work: Path):
    from deeparche.product.cli.history import OutputHistory
    from deeparche.product.cli.repl import _dispatch_business_command

    class _Args:
        verbose = False

    history = OutputHistory()
    env = SimpleNamespace(
        control=control, args=_Args(), work_dir=str(work),
        history=history,
        executing={"flag": False, "force_exit": False, "cancel_sent": False},
        cost_display=True, context_window=262144,
        confirm_handler=None, caps=control.capabilities(),
        startup=control.startup(),
        command_registry=None, providers_map={}, toml_config={},
        reload_toml_config=None)
    results = {}
    for key, text in (("cost", "/cost"),
                      ("unknown", "/definitely-unknown")):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            returned = _dispatch_business_command(env, text)
        results[key] = {"returned": returned, "output": out.getvalue()}
    return results


def _write_channel_pack(work: Path) -> None:
    pack = work / ".deeparche" / "channels" / "demo"
    (pack / "tools" / "probe").mkdir(parents=True, exist_ok=True)
    (pack / "tools" / "probe" / "tool.toml").write_text(
        '[tool]\nname = "probe"\ntools = []\ncommands = []\n'
        'entry = "entry.py:register"\n', encoding="utf-8")
    (pack / "tools" / "probe" / "entry.py").write_text(
        "def register(registry, *, work_dir, tools_config=None):\n"
        "    return None\n", encoding="utf-8")
    (pack / "channel.toml").write_text(
        '[channel]\nname = "demo"\nsource = "demo"\n'
        'description = "capture fake display"\n'
        'entry = "chan_capture.py:factory"\n'
        'tools = "tools/probe"\n', encoding="utf-8")
    (pack / "chan_capture.py").write_text(
        "import json\n"
        "import os\n"
        "EVENTS = []\n"
        "def _record(event):\n"
        "    EVENTS.append(event)\n"
        "    path = os.environ.get('DACH_CHANNEL_CAPTURE_LOG')\n"
        "    if path:\n"
        "        with open(path, 'w', encoding='utf-8') as handle:\n"
        "            json.dump(EVENTS, handle)\n"
        "class Display:\n"
        "    def __init__(self, ctx):\n"
        "        self.ctx = ctx\n"
        "        self.events = ['init']\n"
        "        self.host_stop = None\n"
        "        _record('init')\n"
        "    def start(self):\n"
        "        self.events.append('start')\n"
        "        _record('start')\n"
        "    def stop(self):\n"
        "        self.events.append('stop')\n"
        "        _record('stop')\n"
        "    def set_host_stop(self, callback):\n"
        "        self.host_stop = callback\n"
        "        self.events.append('host_stop_registered')\n"
        "        _record('host_stop_registered')\n"
        "        callback('ui')\n"
        "def factory(ctx):\n"
        "    return Display(ctx)\n", encoding="utf-8")


class _HarnessFacade:
    """launcher 探针用 harness 公共面最小替身（不参与工具生命周期）。"""

    def __init__(self):
        self.turn = object()
        self.command = object()
        self.event = object()


class _HostRuntime:
    instances = []

    def __init__(self, **kwargs):
        from deeparche.product.harness import SessionRef

        self.kwargs = dict(kwargs)
        self.calls = []
        self.closed = False
        self.work_dir = str(kwargs.get("work_dir") or "")
        self.generation = 1
        session_id = str(kwargs.get("session_id") or "")
        if not session_id:
            session_id = f"fake-session-{len(self.instances) + 1}"
        self._ref = SessionRef(self.work_dir, session_id, 1)
        self._attachments = []
        _HostRuntime.instances.append(self)

    @property
    def session_ref(self):
        return self._ref

    def attach(self, role="controller"):
        from deeparche.product.harness import Attachment

        attachment = Attachment(
            attachment_id=f"att-{len(self._attachments) + 1}",
            session_ref=self._ref, role=role, lease_id="")
        self._attachments.append(attachment)
        return attachment

    def detach_all(self):
        self._attachments.clear()

    def install_channel_tools(self, name, root_path, config=None):
        self.calls.append({
            "action": "install", "name": str(name),
            "root_path": str(root_path), "config": dict(config or {})})
        return ["channel_probe"]

    def uninstall_channel_tools(self, name):
        self.calls.append({"action": "uninstall", "name": str(name)})

    def close(self):
        self.closed = True
        self.calls.append({"action": "close"})


def _channel_probes(work: Path):
    from deeparche.product.channels import (
        ChannelLauncher, build_channel_registry,
    )
    from deeparche.product.process import (
        ChannelHostOptions, ChannelInterruptSupervisor, launch_host,
    )

    registry = build_channel_registry(str(work))
    descriptor = registry.get("demo")
    if descriptor is None:
        raise RuntimeError("demo 渠道未被发现")
    harness = _HarnessFacade()
    handle = SimpleNamespace(session_ref=SimpleNamespace(
        session_id="fake-session"))
    launcher = ChannelLauncher(harness=harness, registry=registry)
    display = launcher.activate(
        "demo", {"role": "controller"}, session=handle)
    after_activate = {
        "api_calls": [],
        "display_events": list(display.events),
        "context": {
            "descriptor": descriptor.name,
            "source": display.ctx.descriptor.source,
            "approval_presenter": display.ctx.approval_presenter,
            "can_decide": display.ctx.can_decide,
            "capabilities": _jsonable(display.ctx.capabilities),
            "harness_is_facade": display.ctx.harness is harness,
            "harness_has_turn_command_event": all(
                hasattr(display.ctx.harness, name)
                for name in ("turn", "command", "event")),
            "session_is_handle": display.ctx.session is handle,
        },
    }
    launcher.stop(display)
    after_stop = {
        "api_calls": [],
        "display_events": list(display.events),
        "active": sorted(launcher.active()),
    }

    _HostRuntime.instances.clear()
    host_log = work.parent / "channel-events.json"
    if host_log.exists():
        host_log.unlink()
    os.environ["DACH_CHANNEL_CAPTURE_LOG"] = str(host_log)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("deeparche.product.api.ProductRuntime",
                    _HostRuntime), \
            mock.patch.object(ChannelInterruptSupervisor, "install",
                              lambda self: None), \
            mock.patch.object(ChannelInterruptSupervisor, "uninstall",
                              lambda self: None), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = launch_host(
            ChannelHostOptions(work_dir=str(work), channel="demo",
                               sandbox="passthrough",
                               approval_presenter="local"),
            registry=registry)
    host_runtime = _HostRuntime.instances[-1]
    host_display_events = []
    if host_log.is_file():
        host_display_events = json.loads(
            host_log.read_text(encoding="utf-8"))
    os.environ.pop("DACH_CHANNEL_CAPTURE_LOG", None)
    return {
        "launcher": {"after_activate": after_activate,
                     "after_stop": after_stop},
        "host": {
            "return_code": rc,
            "stdout": out.getvalue(),
            "stderr": err.getvalue(),
            "runtime_calls": list(host_runtime.calls),
            "runtime_closed": bool(host_runtime.closed),
            "display_events": host_display_events,
        },
        "boundary": ("E5：ChannelLauncher 只激活 Display；ChannelContext 携带 "
                     "harness 公共面 + process SessionHandle；渠道工具由 "
                     "product.process 在 runtime 构造后安装、停止前卸载"),
    }


def _capture(args) -> dict:
    work_root = Path(args.work_root).resolve()
    work = work_root / "work"
    runtime_work = work_root / "work_runtime"
    untrusted = work_root / "untrusted"
    for path in (work, runtime_work, untrusted):
        path.mkdir(parents=True, exist_ok=True)
    _write_config(work)
    _write_config(runtime_work)
    _write_config(untrusted)
    _write_channel_pack(work)

    sys.dont_write_bytecode = True
    if "deeparche" in sys.modules:
        raise RuntimeError("探针进程已加载其他 deeparche（PYTHONPATH 未隔离）")
    code_dir = (Path(args.repo_root).resolve() / "code")
    sys.path.insert(0, str(code_dir))

    import deeparche
    if not Path(deeparche.__file__).resolve().is_relative_to(code_dir):
        raise RuntimeError(f"deeparche 未解析到当前树: {deeparche.__file__}")

    with _fake_adapters():
        from deeparche.product.cli import main as cli_main
        from deeparche.product.harness.service import HarnessService

        toml_config = cli_main._load_config_ready(str(work))
        service = HarnessService(str(work))
        created = service.workspace.create(str(work))
        if not created.workspace.trusted:
            raise RuntimeError("采集工作区未被登记信任")
        handle = service.session.create(str(work))
        session_ids = [str(handle.session_ref.session_id)]
        attachment_ids: list[str] = []

        startup_fixture, golden = _startup_fixture(
            service, handle, work, toml_config)
        commands_fixture = _command_export(
            service, handle, service.capabilities(handle))

        # 关闭采集会话（后续 main 运行需要独占 writer lease）
        service.session.close(handle)

        parser_fixture = _parser_and_validation(toml_config, work)
        main_runs = _main_runs(cli_main, work, untrusted)

        # 新会话用于 REPL/附件/成本/命令探测
        handle = service.session.create(str(work))
        session_ids.append(str(handle.session_ref.session_id))
        repl_handle = service.session.create(str(work))
        session_ids.append(str(repl_handle.session_ref.session_id))
        real_turn = _repl_ordinary_turn(service, repl_handle, work)
        repl_fixture = _repl_probes(work, real_turn)
        approval_fixture = _approval_probes(work)
        media_fixture = _media_probes(work)
        attachment_fixture = _attachment_probes(service, handle, work)
        attachment_ids = [
            row["attachment_id"] for row in attachment_fixture["refs"]]
        business_fixture = _business_command_probes(
            _ControlAdapter(service, handle), work)
        cost_fixture = {
            "summary": service.cost.summary(
                handle, context_window=262144),
            "report": _jsonable(service.cost.report(handle)),
        }
        session_ids.extend(
            str(row.session_id) for row in service.session.list(
                str(work), view="all").items)
        service.session.close(handle)

        channel_fixture = _channel_probes(work)

    return {
        "startup": startup_fixture,
        "commands": commands_fixture,
        "golden": golden,
        "behaviors": {
            "cli_args": parser_fixture,
            "main_runs": main_runs,
            "repl": repl_fixture,
            "approval": approval_fixture,
            "media": media_fixture,
            "attachment": attachment_fixture,
            "business_commands": business_fixture,
            "cost": cost_fixture,
            "channel": channel_fixture,
            "unverified": {
                "tty_repl": "真实 TTY 输入/Ctrl+C 按键未驱动；REPL 控制流用 "
                            "fake prompt/control 驱动并标注",
                "approval_tty": "TTY 审批弹窗按键未驱动；覆盖面板渲染与非 TTY "
                                "安全拒绝",
                "keyboard_interrupt": "KeyboardInterrupt 时序未驱动；记录 REPL "
                                      "代码路径与 fake force_exit 结果",
            },
            "blocked": {
                "current_attachment_auto_media": "DEC-000128 已落地：附件默认只"
                                                 "生成文本路径块；显式 "
                                                 "attachment_media=auto 才在 "
                                                 "turn 组装期生成 media_parts",
                "current_fixture_immutable": "current fixture 是迁移后的无回归"
                                             "判据；不得为迁移通过而修改",
            },
        },
        "session_ids": sorted(set(session_ids)),
        "attachment_ids": sorted(set(attachment_ids)),
        "meta": {
            "version": str(getattr(deeparche, "__version__", "")),
            "probe_python": sys.version.split()[0],
        },
    }


class _ControlAdapter:
    """CliControl 同形适配（只用于 REPL 业务命令探测）。"""

    def __init__(self, service, handle):
        self.service = service
        self.handle = handle
        self.work_dir = str(service.work_dir)
        self.owner_id = "cli"

    @property
    def session_id(self):
        return str(self.handle.session_ref.session_id)

    def startup(self):
        return self.service.startup(self.handle)

    def capabilities(self):
        return self.service.capabilities(self.handle)

    def turn_stream(self, text, *, media_parts=None, on_approval=None,
                    user_ts=None, emit=None, notice=None, source="cli"):
        return self.service.turn.stream(
            self.handle, str(text), media_parts=media_parts,
            on_approval=on_approval, user_ts=user_ts, emit=emit,
            notice=notice, source=source)

    def cancel(self):
        try:
            self.service.turn.cancel(self.handle)
        except Exception:                                      # noqa: BLE001
            pass

    def command(self, text, *, emit=None, confirm=None, select=None,
                render_history=None):
        outcome = self.service.command.execute(
            self.handle, str(text), emit=emit, confirm=confirm,
            select=select, render_history=render_history)
        if outcome.new_handle is not None:
            self.handle = outcome.new_handle
        return outcome

    def cost_summary(self, *, context_window=None):
        return self.service.cost.summary(
            self.handle, context_window=context_window)

    def session_page(self, *, view="all", limit=50, cursor=None):
        return self.service.session.list(
            self.work_dir, view=view, limit=limit, cursor=cursor)

    def sessions(self, *, view="all", limit=50, cursor=None):
        page = self.session_page(view=view, limit=limit, cursor=cursor)
        return tuple(page.items)

    def iter_sessions(self, *, view="all", limit=500):
        cursor = None
        while True:
            page = self.session_page(view=view, limit=limit, cursor=cursor)
            yield from page.items
            if not page.page.has_more:
                break
            cursor = page.page.next_cursor.value

    def approval_page(self, *, limit=50, cursor=None):
        return self.service.approval.list(
            self.handle, limit=limit, cursor=cursor)

    def iter_approvals(self, *, limit=500):
        cursor = None
        while True:
            page = self.approval_page(limit=limit, cursor=cursor)
            yield from page.items
            if not page.page.has_more:
                break
            cursor = page.page.next_cursor.value

    def queue_page(self, *, limit=50, cursor=None):
        return self.service.queue.list(
            self.handle, limit=limit, cursor=cursor)

    def iter_queue_items(self, *, limit=500):
        cursor = None
        while True:
            page = self.queue_page(limit=limit, cursor=cursor)
            yield from page.items
            if not page.page.has_more:
                break
            cursor = page.page.next_cursor.value

    def queue_remove(self, item_id):
        return self.service.queue.remove(self.handle, item_id)

    def user_activity(self, *, reason=""):
        return self.service.turn.user_activity(
            self.handle, reason=reason)

    def boundary(self):
        return self.service.turn.boundary(self.handle)

    def close(self):
        try:
            self.service.session.close(self.handle)
        except Exception:                                      # noqa: BLE001
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-root", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--repo-root", default="")
    args = parser.parse_args()
    try:
        payload = _capture(args)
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
