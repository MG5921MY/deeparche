#!/usr/bin/env python3
"""CLI `--channel` 动态渠道启动测试（L1）。

覆盖：
- ChannelRegistry enabled 渠道 → argparse choices / --help
- `--channel cli` 默认值
- 非 CLI 渠道经 HarnessService + SessionHandle 启动（process 注入 runtime）
- channel tools 由 process 安装/卸载/回滚（Display 无工具 API）
- 未知/禁用/缺 entry/任务参数 fail-visible
- 非 CLI host 不调用 legacy assemble/ChannelHost
- product.host / product.process 依赖边界
"""

import contextlib
import inspect
import io
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.product.channels import (  # noqa: E402
    KIND_MANIFEST,
    ChannelLaunchError,
    build_channel_registry,
)
from deeparche.product.process import (  # noqa: E402
    ChannelHostLifecycle,
    ChannelHostOptions,
    ChannelInterruptSupervisor,
    launch_host,
)
from deeparche.product.harness import (  # noqa: E402
    Attachment,
    HarnessService,
    SessionHandle,
    SessionRef,
)
from deeparche.product.cli.main import main  # noqa: E402


class _RecordingDisplay:
    """记录 host stop 注册/停止调用（不真实起 UI）。"""

    def __init__(self, *, auto_stop: str | None = None) -> None:
        self.host_stop = None
        self.wait_called = False
        self.stop_calls = 0
        self.auto_stop = auto_stop

    def set_host_stop(self, callback) -> None:
        self.host_stop = callback
        if self.auto_stop is not None:
            callback(self.auto_stop)

    def wait(self) -> None:
        self.wait_called = True

    def stop(self) -> None:
        self.stop_calls += 1


class _HarnessRuntime:
    """假 ProductRuntime：满足 HarnessHost pending 会话最小契约。"""

    instances: list["_HarnessRuntime"] = []
    fail_install = False
    slow_close: threading.Event | None = None

    def __init__(self, **kwargs) -> None:
        self.kwargs = dict(kwargs)
        self.calls: list[dict] = []
        self.closed = False
        self.work_dir = str(kwargs.get("work_dir") or "")
        self.generation = 1
        session_id = str(kwargs.get("session_id") or "")
        if not session_id:
            session_id = f"fake-session-{len(self.instances) + 1}"
        self._ref = SessionRef(self.work_dir, session_id, 1)
        self._attachments: list[Attachment] = []
        _HarnessRuntime.instances.append(self)

    @property
    def session_ref(self) -> SessionRef:
        return self._ref

    def attach(self, role: str = "controller") -> Attachment:
        attachment = Attachment(
            attachment_id=f"att-{len(self._attachments) + 1}",
            session_ref=self._ref, role=role, lease_id="")
        self._attachments.append(attachment)
        return attachment

    def detach_all(self) -> None:
        self._attachments.clear()

    def install_channel_tools(self, name, root_path, config=None):
        self.calls.append({
            "action": "install", "name": str(name),
            "root_path": str(root_path), "config": dict(config or {})})
        if _HarnessRuntime.fail_install:
            raise RuntimeError("install boom")
        return ["channel_probe"]

    def uninstall_channel_tools(self, name):
        self.calls.append({"action": "uninstall", "name": str(name)})

    def close(self) -> None:
        if _HarnessRuntime.slow_close is not None:
            _HarnessRuntime.slow_close.wait(10)
        self.closed = True
        self.calls.append({"action": "close"})


def _reset_runtime_cls() -> None:
    _HarnessRuntime.instances.clear()
    _HarnessRuntime.fail_install = False
    _HarnessRuntime.slow_close = None


def _disabled_pack(work: Path) -> None:
    chans = work / ".deeparche" / "channels" / "off"
    chans.mkdir(parents=True, exist_ok=True)
    (chans / "channel.toml").write_text(
        '[channel]\nenabled = false\ndescription = "disabled probe"\n',
        encoding="utf-8")


def _demo_pack(work: Path, name: str = "demo") -> Path:
    """临时 demo 渠道包（替代已归档的 active webui-test）。"""
    pack = work / ".deeparche" / "channels" / name
    pack.mkdir(parents=True, exist_ok=True)
    (pack / "channel.toml").write_text(
        f'[channel]\nname = "{name}"\nsource = "{name}"\n'
        f'description = "临时 demo 渠道"\n',
        encoding="utf-8")
    return pack


def _options(**over) -> ChannelHostOptions:
    base = dict(work_dir="/tmp/work", channel="demo", sandbox="passthrough",
                approval_presenter="local")
    base.update(over)
    return ChannelHostOptions(**base)


def _registry(descriptor):
    class _Registry:
        def get(self, name):
            return descriptor if name == descriptor.name else None
    return _Registry()


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    """运行公共 CLI main()，捕获 help/parse-error 的 SystemExit。"""
    out, err = io.StringIO(), io.StringIO()
    old = sys.argv
    sys.argv = argv
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                main()
            except SystemExit as exc:
                return int(exc.code or 0), out.getvalue(), err.getvalue()
            return 0, out.getvalue(), err.getvalue()
    finally:
        sys.argv = old


def test_channel_choices_come_from_registry():
    """--help choices 来自 enabled Registry；禁用渠道不在 choices。"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        write_config(work, "deeparche.toml", "")
        _demo_pack(work)
        _disabled_pack(work)
        code, out, err = _run_main([
            "deeparche", "--work-dir", str(work), "--help"])
        assert code == 0, (code, out, err)
        assert "--channel {cli,demo}" in out, out
        assert "{cli,demo,off}" not in out, "禁用渠道不应进入 choices"

        code, out, err = _run_main([
            "deeparche", "--work-dir", str(work), "--channel", "off"])
        assert code == 2, (code, out, err)
        assert "invalid choice" in err, err

        code, out, err = _run_main([
            "deeparche", "--work-dir", str(work),
            "--channel", "demo", "--task", "x"])
        assert code == 2, (code, out, err)
        assert "非 CLI 渠道不支持" in err, err
    print("✅ --channel choices 来自 enabled ChannelRegistry（--help/禁用/任务参数）")


def test_channel_directories_from_config():
    """[channels].directories：外部渠道目录进入 --channel choices 与 Registry。"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        write_config(work, "deeparche.toml",
                     '[channels]\ndirectories = ["ext"]\n')
        demo = work / "ext" / "demo"
        demo.mkdir(parents=True)
        (demo / "channel.toml").write_text(
            '[channel]\nname = "demo"\nsource = "demo"\n'
            'description = "external demo"\n',
            encoding="utf-8")
        code, out, err = _run_main([
            "deeparche", "--work-dir", str(work), "--help"])
        assert code == 0, (code, out, err)
        assert "--channel {cli,demo}" in out, out

        # external descriptor：外部目录的 channel.toml 被解析为 manifest 渠道
        registry = build_channel_registry(str(work), extra_dirs=["ext"])
        descriptor = registry.get("demo")
        assert descriptor is not None, registry.names()
        assert descriptor.kind == KIND_MANIFEST, descriptor.kind
        assert descriptor.origin == "manifest", descriptor.origin
        assert descriptor.source == "demo", descriptor.source
        assert descriptor.enabled is True
        assert Path(descriptor.path).resolve() == \
            (demo / "channel.toml").resolve()
    print("✅ [channels].directories 外部渠道进入 choices + external descriptor")


def test_host_lifecycle_first_stop_idempotent():
    """H3/H4：首次 request_stop 生效；重复 request 幂等；force 只置位。"""
    host = ChannelHostLifecycle()
    assert host.state == "running"
    assert host.wait(0.01) is False
    assert host.request_stop("ui") is True
    assert host.wait(0.01) is True
    assert host.stop_reason == "ui"
    assert host.state == "stopping"
    assert host.request_stop("terminal") is False, "重复 request 必须幂等"
    assert host.request_stop("ui") is False
    assert host.stop_reason == "ui", "第一次 reason 不应被覆盖"
    host.request_force()
    assert host.force_requested.is_set()
    host.mark_stopped()
    assert host.state == "stopped"
    assert host.request_stop("terminal") is False
    print("✅ host lifecycle：首次停止 / 幂等 / force / stopped")


def test_console_guard_warns_once():
    """console mode guard 失败只 warning 一次（不刷屏）。"""
    if sys.platform != "win32":
        print("⏭️ 非 win32，跳过 console guard 测试")
        return
    host = ChannelHostLifecycle()
    supervisor = ChannelInterruptSupervisor(
        host, "demo", console_guard_interval=0.05)
    err = io.StringIO()
    with mock.patch("ctypes.windll.kernel32.SetConsoleCtrlHandler",
                    return_value=1), \
            mock.patch("deeparche.product.orch.console."
                       "set_console_processed", return_value=False), \
            contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        supervisor.install()
        time.sleep(0.2)
        supervisor.uninstall()
    text = err.getvalue()
    assert text.count("控制台 processed 模式设置失败") == 1, text
    print("✅ console guard：设置失败只 warning 一次")


def test_non_cli_uses_harness_host():
    """非 CLI 渠道：process 经 HarnessService + SessionHandle 启动；host 收口。"""
    _reset_runtime_cls()
    with tempfile.TemporaryDirectory() as tools_tmp:
        descriptor = SimpleNamespace(
            name="demo", enabled=True, tools="tools",
            tools_root=Path(tools_tmp))
        registry = _registry(descriptor)
        # UI shutdown 立即请求宿主停止（避免 host.wait 阻塞）
        display = _RecordingDisplay(auto_stop="ui")
        launcher = mock.MagicMock()
        launcher.activate.return_value = display
        options = _options()
        out = io.StringIO()
        with mock.patch("deeparche.product.api.ProductRuntime",
                        _HarnessRuntime), \
                mock.patch("deeparche.product.channels.ChannelLauncher",
                           return_value=launcher) as launcher_cls, \
                mock.patch("deeparche.product.process.lifecycle."
                           "ChannelInterruptSupervisor.install"), \
                mock.patch("deeparche.product.process.lifecycle."
                           "ChannelInterruptSupervisor.uninstall") as uninstall, \
                contextlib.redirect_stdout(out):
            rc = launch_host(options, registry=registry)
    assert rc == 0
    assert len(_HarnessRuntime.instances) == 1
    runtime = _HarnessRuntime.instances[0]
    kwargs = runtime.kwargs
    assert kwargs["work_dir"] == os.path.realpath("/tmp/work")
    assert kwargs["load_env"] is False
    assert kwargs["trust_policy"] == "explicit"
    kwargs = launcher_cls.call_args.args
    assert isinstance(kwargs[0], HarnessService), "process 必须传 harness 公共面"
    assert kwargs[1] is registry
    activate = launcher.activate.call_args
    assert activate.args[0] == "demo"
    assert activate.kwargs["approval_presenter"] == "local"
    handle = activate.kwargs["session"]
    assert isinstance(handle, SessionHandle)
    assert handle.session_ref.session_id == runtime.session_ref.session_id
    assert display.host_stop is not None, "host 必须注册 stop 请求入口"
    assert display.wait_called is False, "host 不再依赖 display.wait()"
    assert display.stop_calls == 0, "host 主线程不得直接调用 display.stop"
    launcher.stop.assert_called_once_with(display)
    assert runtime.closed is True
    assert [call["action"] for call in runtime.calls] == [
        "install", "uninstall", "close"]
    assert runtime.calls[0]["name"] == "demo"
    assert uninstall.called
    assert "stopped reason=ui" in out.getvalue(), out.getvalue()
    print("✅ 非 CLI 渠道：process 经 harness + 句柄启动；建/卸/关顺序保持")


def test_channel_host_ctrl_c_handler():
    """handler 首次只 request_stop（不 heavy stop）；第二次 force。"""
    if sys.platform != "win32":
        print("⏭️ 非 win32，跳过控制台 handler 测试")
        return
    _reset_runtime_cls()
    descriptor = SimpleNamespace(name="demo", enabled=True)
    launcher = mock.MagicMock()
    display = _RecordingDisplay()
    launcher.activate.return_value = display
    captured: dict = {}
    out = io.StringIO()

    def _set_handler(handler, add):
        if add:
            captured["handler"] = handler
            # 首次 Ctrl+C：只 request_stop（不执行 heavy stop）
            assert handler(0) == 1
            assert launcher.stop.call_count == 0, \
                "handler 首次不得执行 display/launcher 停止"
            # 第二次 Ctrl+C：force（返回 0 交给默认）
            assert handler(0) == 0
        return 1

    with mock.patch("deeparche.product.api.ProductRuntime",
                    _HarnessRuntime), \
            mock.patch("deeparche.product.channels.ChannelLauncher",
                       return_value=launcher), \
            mock.patch("ctypes.windll.kernel32.SetConsoleCtrlHandler",
                       side_effect=_set_handler), \
            mock.patch("deeparche.product.orch.console."
                       "set_console_processed", return_value=True), \
            contextlib.redirect_stdout(out):
        rc = launch_host(
            _options(), registry=_registry(descriptor))
    assert rc == 0
    assert captured.get("handler") is not None, "host 未安装控制台 handler"
    text = out.getvalue()
    assert "停止中" in text, text
    assert "强制退出" in text, text
    assert "stopped reason=terminal" in text, text
    assert display.wait_called is False
    launcher.stop.assert_called_once_with(display)
    assert _HarnessRuntime.instances[0].closed is True
    print("✅ 渠道 Ctrl+C handler：首次 request / 第二次 force / host 单次 stop")


def test_host_runtime_close_is_bounded():
    """channel_host finally：runtime.close 在 daemon 线程，最多等 3s。"""
    _reset_runtime_cls()
    descriptor = SimpleNamespace(name="demo", enabled=True)
    registry = _registry(descriptor)
    release = threading.Event()
    _HarnessRuntime.slow_close = release

    display = _RecordingDisplay(auto_stop="ui")
    launcher = mock.MagicMock()
    launcher.activate.return_value = display
    err = io.StringIO()
    started = time.monotonic()
    try:
        with mock.patch("deeparche.product.api.ProductRuntime",
                        _HarnessRuntime), \
                mock.patch("deeparche.product.channels.ChannelLauncher",
                           return_value=launcher), \
                mock.patch("deeparche.product.process.lifecycle."
                           "ChannelInterruptSupervisor.install"), \
                mock.patch("deeparche.product.process.lifecycle."
                           "ChannelInterruptSupervisor.uninstall"), \
                contextlib.redirect_stderr(err):
            rc = launch_host(_options(), registry=registry)
    finally:
        release.set()
    elapsed = time.monotonic() - started
    assert rc == 0
    assert elapsed < 4.5, f"runtime.close 阻塞退出: {elapsed:.2f}s"
    assert "runtime.close()" in err.getvalue(), err.getvalue()
    launcher.stop.assert_called_once_with(display)
    print(f"✅ runtime.close 有界（{elapsed:.2f}s < 4.5s，超时 warning）")


def test_non_cli_fail_visible():
    """未知/禁用/缺 entry 全部 fail-visible，且不伪造 runtime。"""
    _reset_runtime_cls()
    with mock.patch("deeparche.product.api.ProductRuntime",
                    _HarnessRuntime):
        rc = launch_host(
            _options(),
            registry=_registry(SimpleNamespace(name="demo", enabled=False)))
        assert rc == 2
        assert _HarnessRuntime.instances == []

        rc = launch_host(
            _options(channel="missing"),
            registry=_registry(SimpleNamespace(name="demo", enabled=True)))
        assert rc == 2
        assert _HarnessRuntime.instances == []

    launcher = mock.MagicMock()
    launcher.activate.side_effect = ChannelLaunchError("缺少 entry 工厂")
    with mock.patch("deeparche.product.api.ProductRuntime",
                    _HarnessRuntime), \
            mock.patch("deeparche.product.channels.ChannelLauncher",
                       return_value=launcher):
        rc = launch_host(
            _options(),
            registry=_registry(SimpleNamespace(name="demo", enabled=True)))
    assert rc == 1
    assert _HarnessRuntime.instances[0].closed is True
    print("✅ 未知/禁用/缺 entry fail-visible")


def test_channel_tools_process_owned():
    """渠道工具安装失败回滚关闭；Display 启动失败先卸载再关闭。"""
    _reset_runtime_cls()
    with tempfile.TemporaryDirectory() as tools_tmp:
        descriptor = SimpleNamespace(
            name="demo", enabled=True, tools="tools",
            tools_root=Path(tools_tmp))
        registry = _registry(descriptor)

        _HarnessRuntime.fail_install = True
        launcher = mock.MagicMock()
        with mock.patch("deeparche.product.api.ProductRuntime",
                        _HarnessRuntime), \
                mock.patch("deeparche.product.channels.ChannelLauncher",
                           return_value=launcher), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            rc = launch_host(_options(), registry=registry)
        assert rc == 1
        runtime = _HarnessRuntime.instances[0]
        assert runtime.closed is True, "工具安装失败必须关闭半成品 runtime"
        assert [call["action"] for call in runtime.calls] == [
            "install", "close"]
        launcher.activate.assert_not_called()

        _reset_runtime_cls()
        launcher = mock.MagicMock()
        launcher.activate.side_effect = ChannelLaunchError("Display 启动失败")
        with mock.patch("deeparche.product.api.ProductRuntime",
                        _HarnessRuntime), \
                mock.patch("deeparche.product.channels.ChannelLauncher",
                           return_value=launcher), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            rc = launch_host(_options(), registry=registry)
        assert rc == 1
        runtime = _HarnessRuntime.instances[0]
        assert runtime.closed is True
        assert [call["action"] for call in runtime.calls] == [
            "install", "uninstall", "close"]
    print("✅ channel tools process 所有权（安装失败回滚/启动失败卸载）")


def test_no_arg_and_explicit_cli_stay_legacy():
    """无参 / --channel cli 都进入 legacy，且不构造 ProductRuntime/Launcher。"""
    class _LegacyReached(Exception):
        pass

    seen: list[str] = []

    def _assemble(target, *, args, emit=None, startup=True):
        seen.append(args.channel)
        raise _LegacyReached()

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        write_config(work, "deeparche.toml", "")
        old = sys.argv
        try:
            with mock.patch(
                    "deeparche.product.cli.main._startup_trust_gate",
                    return_value=SimpleNamespace(allowed=True, paths=())), \
                    mock.patch(
                        "deeparche.product.cli.main._start_session",
                        side_effect=_assemble), \
                    mock.patch("deeparche.product.api.ProductRuntime") as runtime_cls, \
                    mock.patch("deeparche.product.channels.ChannelLauncher") as launcher_cls:
                for argv in (
                        ["deeparche", "--work-dir", str(work)],
                        ["deeparche", "--work-dir", str(work), "--channel", "cli"]):
                    sys.argv = argv
                    try:
                        main()
                    except _LegacyReached:
                        pass
        finally:
            sys.argv = old

    assert seen == ["cli", "cli"], seen
    runtime_cls.assert_not_called()
    launcher_cls.assert_not_called()
    print("✅ 无参/--channel cli 保持 legacy，不构造 ProductRuntime/Launcher")


def test_host_process_import_boundaries():
    """host/process 依赖边界：host 只留运行时宿主；process 不依赖 cli/host。"""
    pkg = Path(__file__).parent.parent / "product"

    def _pkg_text(sub: str) -> str:
        return "\n".join(
            p.read_text(encoding="utf-8") for p in (pkg / sub).glob("*.py"))

    host_text = _pkg_text("host")
    assert "deeparche.product.cli" not in host_text, "host 不得 import CLI"
    assert "deeparche.product.process" not in host_text, \
        "host 不得 import process（低层运行时宿主只被 harness 使用）"

    process_text = _pkg_text("process")
    assert "deeparche.product.cli" not in process_text, \
        "process 不得 import CLI"
    assert "deeparche.product.host" not in process_text, \
        "process 不得 import host（host 只被 harness 使用）"

    for sub in ("api", "channels"):
        for py in (pkg / sub).rglob("*.py"):
            text = py.read_text(encoding="utf-8")
            assert "deeparche.product.host" not in text, \
                f"{py} 不得 import product.host"
            assert "deeparche.product.process" not in text, \
                f"{py} 不得 import product.process"

    harness_text = _pkg_text("harness")
    assert "deeparche.product.process" not in harness_text, \
        "harness 不得 import process（process 依赖 harness）"
    print("✅ host/process 边界：process ↛ cli/host；"
          "api/channels ↛ host/process；harness ↛ process")


def test_non_cli_host_has_no_legacy_path():
    """非 CLI host 源码不得调用 legacy assemble/ChannelHost/第二 API facade。"""
    src = inspect.getsource(launch_host)
    body = src.split('"""', 2)[2] if '"""' in src else src
    assert "_do_assemble(" not in body
    assert "ChannelHost.for_loop(" not in body
    assert "ChannelApiHandle" not in body
    assert "--webui-" not in body and "--feishu-" not in body
    print("✅ 非 CLI host 无 legacy assemble/ChannelHost/渠道私有参数")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_channel_choices_come_from_registry,
        test_channel_directories_from_config,
        test_host_lifecycle_first_stop_idempotent,
        test_console_guard_warns_once,
        test_non_cli_uses_harness_host,
        test_channel_host_ctrl_c_handler,
        test_host_runtime_close_is_bounded,
        test_non_cli_fail_visible,
        test_channel_tools_process_owned,
        test_no_arg_and_explicit_cli_stay_legacy,
        test_host_process_import_boundaries,
        test_non_cli_host_has_no_legacy_path,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nCLI channel 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nCLI channel 测试全部通过 ✅（{len(tests)} 项）")
