#!/usr/bin/env python3
"""输入历史产品编排/API/CLI（2026-12-06）。

覆盖：
- InputHistoryService：路径/空读/追加/多行/空输入/条数/字节/损坏/清空/原子性/
  并发；
- 配置：`[display].input_history_max` / `input_history_max_bytes`；
- InputHistoryAPI 与 ProductRuntime 三方法（limit/clear/不暴露路径）；
- workspace-scoped：work_dir 切换后历史随工作区切换；
- 输入历史不进入 EventLog/session/模型上下文；
- CLI：API → InMemoryHistory、提交记录、/cd 切换、prompt_toolkit 缺失降级；
- 旧包目录 `.deeparche_history` 不读取（源码零引用 + 唯一路径）。

运行：python tests/test_input_history.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

import deeparche.orch.providers as _providers_mod  # noqa: E402
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.core.file_lock import FileLock  # noqa: E402
from deeparche.core.types import Usage  # noqa: E402
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config,
    setup_stdout,
)

from deeparche.product.api.input_history import InputHistoryAPI  # noqa: E402
from deeparche.product.harness import BoundedView  # noqa: E402
from deeparche.product.orch.config import resolve_session_config  # noqa: E402
from deeparche.product.orch.input_history import (  # noqa: E402
    DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT,
    MAX_INPUT_HISTORY_LOCK_TIMEOUT,
    MIN_INPUT_HISTORY_LOCK_TIMEOUT,
    InputHistoryError,
    InputHistoryService,
)

_TOML = """\
[display]
input_history_max = 2
input_history_max_bytes = 1048576
input_history_lock_timeout = 0.05

[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${FAKE_KEY}"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"
"""


class _FakeAdapter:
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

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        yield {"type": "text", "delta": "ok"}
        yield {"type": "done", "usage": Usage(input_tokens=1, output_tokens=1)}


def _tmp(prefix: str = "ih_") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _path(wd: Path) -> Path:
    return wd / ".deeparche" / "input_history"


def _lock_path(wd: Path) -> Path:
    return wd / ".deeparche" / "input_history.lock"


def _make_workdir() -> Path:
    work = _tmp("ih_ws_")
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    return work


def _expect_raises(exc_type, fn):
    try:
        fn()
    except exc_type:
        return
    raise AssertionError(f"应抛 {exc_type.__name__}")


def test_service_path_read_append_multiline_empty():
    wd = _tmp()
    svc = InputHistoryService(wd, max_entries=10, max_bytes=1024)
    assert svc.load() == []
    assert not _path(wd).exists(), "读路径不得创建历史文件"
    assert _lock_path(wd).is_file(), "读也要拿跨进程锁（锁文件存在不代表占用）"
    svc.append("hello")
    assert _path(wd).is_file()
    assert svc.load() == ["hello"]
    svc.append("")
    assert svc.load() == ["hello"], "空输入不得记录"
    svc.append("第一行\n第二行")
    assert svc.load() == ["hello", "第一行\n第二行"]
    lines = _path(wd).read_text(encoding="utf-8").splitlines()
    assert [json.loads(x) for x in lines] == ["hello", "第一行\n第二行"]
    if os.name != "nt":
        assert stat.S_IMODE(_path(wd).stat().st_mode) == 0o600
    print("✅ Service：路径/空读/追加/多行/空输入/JSONL/权限")


def test_service_limits():
    wd = _tmp()
    svc = InputHistoryService(wd, max_entries=2, max_bytes=1 << 20)
    for text in ("a", "b", "c"):
        svc.append(text)
    assert svc.load() == ["b", "c"], svc.load()
    assert len(_path(wd).read_text(encoding="utf-8").splitlines()) == 2

    wd2 = _tmp()
    svc2 = InputHistoryService(wd2, max_entries=100, max_bytes=12)
    for text in ("aaa", "bbb", "ccc"):
        svc2.append(text)
    assert svc2.load() == ["bbb", "ccc"], svc2.load()
    assert _path(wd2).stat().st_size <= 12

    wd3 = _tmp()
    svc3 = InputHistoryService(wd3, max_entries=100, max_bytes=4)
    svc3.append("abcdef")
    assert svc3.load() == [], "单条超字节上限时文件仍受硬上限约束"
    print("✅ Service：条数/字节上限（含单条超限）")


def test_service_corrupt_fail_visible():
    wd = _tmp()
    path = _path(wd)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not-json\n", encoding="utf-8")
    svc = InputHistoryService(wd)
    _expect_raises(InputHistoryError, svc.load)
    _expect_raises(InputHistoryError, lambda: svc.append("x"))
    assert path.read_text(encoding="utf-8") == "not-json\n", "损坏文件不得被静默修复"

    path.write_text('"ok"\n\n', encoding="utf-8")
    _expect_raises(InputHistoryError, svc.load)
    path.write_text("[1, 2]\n", encoding="utf-8")
    _expect_raises(InputHistoryError, svc.load)
    print("✅ Service：损坏文件 fail-visible（不静默迁移/修复）")


def test_service_clear_and_atomicity():
    wd = _tmp()
    svc = InputHistoryService(wd, max_entries=2, max_bytes=1 << 20)
    svc.append("a")
    svc.clear()
    assert svc.load() == []
    assert not _path(wd).exists()
    svc.clear()  # 幂等

    svc.append("a")
    svc.append("b")
    original_replace = os.replace

    def _boom(*_a, **_k):
        raise OSError("replace failed")

    os.replace = _boom
    try:
        _expect_raises(InputHistoryError, lambda: svc.append("c"))
    finally:
        os.replace = original_replace
    assert svc.load() == ["a", "b"], "原子重写失败不得破坏旧文件"
    print("✅ Service：清空幂等 + 重写失败保旧")


def test_service_concurrent_append():
    wd = _tmp()
    svc = InputHistoryService(wd, max_entries=1000, max_bytes=1 << 20)
    threads = [threading.Thread(target=svc.append, args=(f"t{i}",))
               for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    entries = svc.load()
    assert len(entries) == 24, len(entries)
    assert set(entries) == {f"t{i}" for i in range(24)}
    print("✅ Service：进程内并发追加（无丢失）")


def test_service_lock_timeout_and_stale_file():
    wd = _tmp()
    svc = InputHistoryService(wd, max_entries=100, max_bytes=1 << 20,
                              lock_timeout=MIN_INPUT_HISTORY_LOCK_TIMEOUT)
    holder = FileLock(_lock_path(wd), timeout=1.0).acquire()
    try:
        for fn in (svc.load, lambda: svc.append("blocked"), svc.clear):
            started = time.monotonic()
            _expect_raises(InputHistoryError, fn)
            assert time.monotonic() - started < 5.0, "锁等待必须有界"
    finally:
        holder.release()

    # 锁文件残留（OS 已释放）不阻塞；历史文件此前从未创建。
    assert _lock_path(wd).is_file()
    svc.append("after-release")
    assert svc.load() == ["after-release"]

    # 手工残留锁文件（无 OS 持有）同样不阻塞。
    _lock_path(wd).write_bytes(b"\0stale")
    svc.append("stale-ok")
    assert svc.load() == ["after-release", "stale-ok"]
    print("✅ Service：锁超时 InputHistoryError；残留锁文件不阻塞")


def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = (str(code_dir) + os.pathsep
                         + env.get("PYTHONPATH", ""))
    env["PYTHONUTF8"] = "1"
    return env


_CHILD_APPEND = """\
import sys
from deeparche.product.orch.input_history import InputHistoryService
svc = InputHistoryService(sys.argv[1], max_entries=1000, max_bytes=1 << 20)
for text in sys.argv[2:]:
    svc.append(text)
"""


def _spawn_append(work_dir: Path, texts: list[str]) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD_APPEND, str(work_dir), *texts],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", env=_child_env(),
        creationflags=NO_WINDOW_FLAGS)


def test_service_cross_process_append():
    wd = _tmp("ih_proc_")
    writers = 6
    per_writer = 4
    procs = [
        _spawn_append(wd, [f"p{i}-{j}" for j in range(per_writer)])
        for i in range(writers)
    ]
    for proc in procs:
        _out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, f"子进程写历史失败：{err}"

    expected = {f"p{i}-{j}" for i in range(writers)
                for j in range(per_writer)}
    svc = InputHistoryService(wd, max_entries=1000, max_bytes=1 << 20)
    entries = svc.load()
    assert len(entries) == len(expected), (len(entries), len(expected))
    assert set(entries) == expected, "成功追加的记录不得丢失"

    raw_lines = _path(wd).read_text(encoding="utf-8").splitlines()
    assert all(line.strip() for line in raw_lines), "不得出现空行/半行"
    assert [json.loads(line) for line in raw_lines] == entries, \
        "JSONL 不得损坏/乱序"
    print("✅ Service：跨进程并发追加（无丢失、无损坏/半行）")


_CHILD_CRASH_HOLD = """\
import os, sys
from deeparche.core.file_lock import FileLock
FileLock(sys.argv[1], timeout=2.0).acquire()
print("locked", flush=True)
os._exit(0)
"""


def test_file_lock_released_on_process_exit():
    wd = _tmp("ih_crash_")
    path = _lock_path(wd)
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_CRASH_HOLD, str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, env=_child_env(), creationflags=NO_WINDOW_FLAGS)
    assert proc.returncode == 0, proc.stderr
    assert "locked" in proc.stdout, proc.stdout
    # 子进程未 release 直接退出：锁由 OS 随进程终止释放。
    lock = FileLock(path, timeout=1.0).acquire()
    lock.release()
    print("✅ FileLock：进程退出（未 release）后 OS 自动释放")


def test_config_lock_timeout_defaults_and_bounds():
    s = resolve_session_config(None)
    assert s.display_input_history_lock_timeout == \
        DEFAULT_INPUT_HISTORY_LOCK_TIMEOUT == 2.0
    for value in (MIN_INPUT_HISTORY_LOCK_TIMEOUT, MAX_INPUT_HISTORY_LOCK_TIMEOUT,
                  1, 0.5):
        got = resolve_session_config(
            {"display": {"input_history_lock_timeout": value}})
        assert got.display_input_history_lock_timeout == float(value)
    for bad in (0, -1, 0.049, 30.001, float("nan"), float("inf"),
                float("-inf"), True, "2"):
        _expect_raises(
            ValueError,
            lambda b=bad: resolve_session_config(
                {"display": {"input_history_lock_timeout": b}}))
    _expect_raises(ValueError,
                   lambda: InputHistoryService(_tmp(), lock_timeout=0.01))
    _expect_raises(ValueError,
                   lambda: InputHistoryService(_tmp(), lock_timeout=float("nan")))
    _expect_raises(ValueError,
                   lambda: InputHistoryService(_tmp(), lock_timeout=True))
    print("✅ 配置：input_history_lock_timeout（默认/边界/NaN/Inf/非法）")


def test_config_keys():
    s = resolve_session_config(None)
    assert s.display_input_history_max == 200
    assert s.display_input_history_max_bytes == 1048576
    s2 = resolve_session_config({"display": {
        "input_history_max": 7, "input_history_max_bytes": 99}})
    assert s2.display_input_history_max == 7
    assert s2.display_input_history_max_bytes == 99
    for bad in ({"input_history_max": 0}, {"input_history_max": -1},
                {"input_history_max_bytes": 0},
                {"input_history_max_bytes": -5}):
        _expect_raises(ValueError,
                       lambda b=bad: resolve_session_config({"display": b}))
    print("✅ 配置：input_history_max / input_history_max_bytes（默认/校验）")


def test_api_facade():
    wd = _tmp()
    api = InputHistoryAPI(wd, max_entries=2, max_bytes=1 << 20)
    assert api.input_history() == []
    api.record_input_history("a")
    api.record_input_history("b")
    api.record_input_history("c")
    assert api.input_history() == ["b", "c"]
    assert api.input_history(limit=1) == ["c"]
    _expect_raises(ValueError, lambda: api.input_history(limit=-1))
    _expect_raises(ValueError, lambda: api.input_history(limit="1"))
    _expect_raises(TypeError, lambda: api.record_input_history(123))
    api.clear_input_history()
    assert api.input_history() == []
    print("✅ API：limit/record/clear/参数校验")


def test_product_runtime_api_isolation_and_workdir_switch():
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.workspaces import add_workspace

    wd1, wd2 = _make_workdir(), _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **_k: _FakeAdapter()
    try:
        with scoped_user_config(prefix="ih_home_"):
            os.environ["FAKE_KEY"] = "k"
            add_workspace(str(wd1))
            add_workspace(str(wd2))
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(wd1), sandbox_mode="passthrough",
                                load_env=False)
            try:
                assert rt.input_history() == []
                before_events = list(rt.context.events)
                before_sessions = rt.session_mgr.list_sessions()
                before_messages = rt.context.build_messages(mark_sent=False)
                rt.record_input_history("IH-A")
                rt.record_input_history("IH-B")
                rt.record_input_history("IH-C")
                assert rt.input_history() == ["IH-B", "IH-C"]
                assert rt.input_history(limit=1) == ["IH-C"]
                # 配置 timeout 0.05 已透传到 runtime 的输入历史 API。
                with FileLock(_lock_path(wd1), timeout=1.0):
                    _expect_raises(InputHistoryError,
                                   lambda: rt.record_input_history("blocked"))
                assert list(rt.context.events) == before_events, \
                    "输入历史不得写 EventLog"
                assert rt.session_mgr.list_sessions() == before_sessions, \
                    "输入历史不得写 session"
                assert rt.context.build_messages(mark_sent=False) == \
                    before_messages, "输入历史不得进入模型上下文"
                assert not hasattr(rt, "input_history_path")
                assert not hasattr(rt, "input_history_file")
                assert _path(wd1).is_file()

                rt.clear_input_history()
                assert rt.input_history() == []
                rt.record_input_history("d1-only")
                res = rt.reload_workspace(str(wd2))
                assert res.get("ok") is True and not res.get("noop"), res
                assert os.path.realpath(rt.work_dir) == \
                    os.path.realpath(str(wd2))
                assert rt.input_history() == [], "切换后不得残留旧工作区历史"
                rt.record_input_history("d2-only")
                res2 = rt.reload_workspace(str(wd1))
                assert res2.get("ok") is True and not res2.get("noop"), res2
                assert rt.input_history() == ["d1-only"], "切回后旧工作区历史保留"
                assert rt.context.event_journal is None
                assert rt.session_mgr.list_sessions() == []
            finally:
                rt.close()
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)
        for d in (wd1, wd2):
            shutil.rmtree(d, ignore_errors=True)
    print("✅ ProductRuntime：API/隔离/limit/clear/work_dir 切换")


def _cli_env(api, wd: Path):
    return SimpleNamespace(
        input_history=api, work_dir=str(wd), session_mgr=object(),
        providers={}, args=SimpleNamespace(provider=""),
        session=SimpleNamespace(checkpoint=None), agent_presets={},
        loop_ref={}, components=None, toml_config={}, command_ctx=None,
        history=None,
    )


def test_cli_startup_and_rebind():
    from deeparche.product.cli import repl

    wd1 = _tmp("ih_cli1_")
    api1 = InputHistoryAPI(wd1)
    api1.record_input_history("cli-a")
    api1.record_input_history("cli-b")

    class _HistoryControl:
        """Harness 输入历史面（E4：CLI 只消费该面，无 work_dir 旁路）。"""

        def __init__(self, rows):
            self.rows = list(rows)

        def input_history_list(self, limit=200):
            rows = tuple(self.rows)
            return BoundedView(
                items=rows, total=len(rows), complete=True, bound=200)

        def input_history_record(self, text):
            self.rows.append(text)

    control = _HistoryControl(["cli-a", "cli-b"])
    wd2_rows = ["new-ws"]

    memory = repl._build_prompt_history(api1)
    assert list(memory.load_history_strings()) == ["cli-b", "cli-a"]

    class _FakeBuffer:
        def __init__(self, history):
            self.history = history
            self.reset_calls = 0

        def reset(self):
            self.reset_calls += 1

    class _FakeSession:
        def __init__(self, **kwargs):
            self.history = kwargs["history"]
            self.default_buffer = _FakeBuffer(self.history)

    old_has = repl.HAS_PROMPT_TOOLKIT
    old_completer = repl.DeepArcheCompleter
    old_session = repl.PromptSession
    old_kb = repl._build_prompt_keybindings
    repl.HAS_PROMPT_TOOLKIT = True
    repl.DeepArcheCompleter = lambda *_a, **_k: object()
    repl.PromptSession = _FakeSession
    repl._build_prompt_keybindings = lambda *_a, **_k: object()
    try:
        env = _cli_env(api1, wd1)
        env.control = control
        env.input_history = repl._HarnessInputHistory(control)
        repl._setup_prompt_stack(env)
        assert env.prompt_session is not None
        assert list(env.prompt_session.history.load_history_strings()) == [
            "cli-b", "cli-a"]

        # /cd（或会话切换）后：control 已指向新工作区历史 ⇒ 重绑即换源
        control.rows = list(wd2_rows)
        repl._rebind_cli_input_history(env)
        assert env.input_history.input_history() == ["new-ws"]
        assert list(env.prompt_session.history.load_history_strings()) == [
            "new-ws"]
        assert env.prompt_session.default_buffer.history is \
            env.prompt_session.history
        assert env.prompt_session.default_buffer.reset_calls == 1, \
            "/cd 后必须 reset buffer，旧 _working_lines 不得残留"
        repl._record_cli_input(env, "cli-c")
        assert env.input_history.input_history() == ["new-ws", "cli-c"]
        assert control.rows == ["new-ws", "cli-c"]
    finally:
        repl.HAS_PROMPT_TOOLKIT = old_has
        repl.DeepArcheCompleter = old_completer
        repl.PromptSession = old_session
        repl._build_prompt_keybindings = old_kb
    print("✅ CLI：启动加载/提交记录//cd 切换 InMemoryHistory")


def test_cli_record_failure_visible_and_no_prompt_toolkit():
    from deeparche.product.cli import repl

    class _BadAPI:
        def record_input_history(self, _text):
            raise RuntimeError("disk full")

    env = SimpleNamespace(input_history=_BadAPI())
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        repl._record_cli_input(env, "x")
    assert "输入历史保存失败" in buf.getvalue()

    api = InputHistoryAPI(_tmp("ih_fallback_"))
    old_has = repl.HAS_PROMPT_TOOLKIT
    repl.HAS_PROMPT_TOOLKIT = False
    try:
        env2 = _cli_env(api, _tmp("ih_fallback_ws_"))
        pastes, known = repl._setup_prompt_stack(env2)
        assert pastes == [] and known == set()
        assert env2.prompt_session is None and env2.completer is None
        repl._record_cli_input(env2, "fallback")
        assert api.input_history() == ["fallback"]
    finally:
        repl.HAS_PROMPT_TOOLKIT = old_has
    print("✅ CLI：记录失败可见 + prompt_toolkit 缺失降级仍记录")


def test_legacy_package_history_not_read():
    cli_root = Path(code_dir) / "deeparche" / "product" / "cli"
    for name in ("repl.py", "main.py"):
        src = (cli_root / name).read_text(encoding="utf-8")
        assert "FileHistory" not in src, f"{name} 仍引用 FileHistory"
        assert ".deeparche_history" not in src, f"{name} 仍引用旧包目录历史"
    service_src = (Path(code_dir) / "deeparche" / "product" / "orch"
                   / "input_history.py").read_text(encoding="utf-8")
    assert "from prompt_toolkit" not in service_src
    assert "import prompt_toolkit" not in service_src
    assert "FileHistory" not in service_src

    wd = _tmp()
    svc = InputHistoryService(wd)
    svc.append("workspace-only")
    legacy = wd / ".deeparche_history"
    legacy.write_text("legacy-only\n", encoding="utf-8")
    assert svc.load() == ["workspace-only"], "不得读取旧路径文件"
    assert _path(wd).is_file()
    print("✅ 旧包目录 .deeparche_history 零引用/不读取")


def test_cli_wiring_source():
    repl_src = (Path(code_dir) / "deeparche" / "product" / "cli"
                / "repl.py").read_text(encoding="utf-8")
    main_src = (Path(code_dir) / "deeparche" / "product" / "cli"
                / "main.py").read_text(encoding="utf-8")
    assert "_record_cli_input(env, user_input)" in repl_src
    assert main_src.count("_rebind_cli_input_history(") >= 2, \
        "启动与 /cd 都必须重新绑定输入历史"
    print("✅ CLI 接线：提交记录 + 启动//cd 重绑")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_service_path_read_append_multiline_empty,
        test_service_limits,
        test_service_corrupt_fail_visible,
        test_service_clear_and_atomicity,
        test_service_concurrent_append,
        test_service_lock_timeout_and_stale_file,
        test_service_cross_process_append,
        test_file_lock_released_on_process_exit,
        test_config_lock_timeout_defaults_and_bounds,
        test_config_keys,
        test_api_facade,
        test_product_runtime_api_isolation_and_workdir_switch,
        test_cli_startup_and_rebind,
        test_cli_record_failure_visible_and_no_prompt_toolkit,
        test_legacy_package_history_not_read,
        test_cli_wiring_source,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:                          # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n输入历史测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n输入历史测试全部通过 ✅（{len(tests)} 项）")
