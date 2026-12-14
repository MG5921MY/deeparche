"""渠道注册表测试（批 C3——2026-09-22；2026-11-10 CLI-only）。

覆盖：
1. CLI 内置渠道预注册（kind=builtin-channel / source="cli" / 默认开——
   不靠用户 toml）；WebUI/desktop 不再是 active builtin
2. 注册表：注册/枚举（sorted）/sources/同名覆盖告警/未注册报错
3. channel.toml 适配器：声明注册（source 缺省 = 包名/可声明覆盖）、
   enabled=false 跳过（可见）、entry 记录不执行
4. 产品 packs 根发现（product/channels/packs——空根不报错）
5. 与 InputQueue 对齐：CLI 入队 source == 注册表 CLI source（机械一致）
6. 零行为变化：装配注册表不改运行时（渠道模型可见化）
7. ChannelAddress 的 webui 地址仍可解析（地址 ≠ 渠道预设）

运行：python tests/test_channels.py
"""

import io
import json
import os
import sys
import tempfile
import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.product.channels import (  # noqa: E402
    BUILTIN_CLI_NAME,
    BUILTIN_CLI_SOURCE,
    KIND_BUILTIN,
    KIND_MANIFEST,
    ChannelCapabilities,
    ChannelDescriptor,
    ChannelLaunchError,
    ChannelLauncher,
    ChannelRegistry,
    ChannelSpec,
    build_channel_registry,
    builtin_cli_channel,
    channel_packs_root,
    channel_scan_roots,
)


def _channel_pkg(root: Path, dirname: str, body: str) -> Path:
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / "channel.toml").write_text(body, encoding="utf-8")
    return d


@contextlib.contextmanager
def _empty_product_packs():
    """隔离产品 packs 根（CLI-only 断言不把内置测试 pack 当空工作区结果）。"""
    with tempfile.TemporaryDirectory() as tmp:
        empty_root = Path(tmp) / "packs"   # 不存在 = 空根
        with mock.patch(
                "deeparche.product.channels.registry.channel_packs_root",
                return_value=empty_root):
            yield


_DISPLAY_FACTORY_SRC = (
    "class Display:\n"
    "    def __init__(self, ctx):\n"
    "        self.ctx = ctx\n"
    "    def start(self):\n"
    "        pass\n"
    "    def stop(self):\n"
    "        pass\n"
    "def factory(ctx):\n"
    "    return Display(ctx)\n")


def _local_channel_workdir(work: Path, module_name: str) -> Path:
    """工作区脚手架：本地级 deeparche.toml + channels/probe 包（返回包目录）。"""
    cfg = work / ".deeparche"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "deeparche.toml").write_text("max_turns = 3\n", encoding="utf-8")
    pkg = _channel_pkg(cfg / "channels", "probe",
                       '[channel]\nsource = "probe"\n'
                       f'entry = "{module_name}.py:factory"\n')
    (pkg / f"{module_name}.py").write_text(
        _DISPLAY_FACTORY_SRC, encoding="utf-8")
    return pkg


def test_builtin_cli_preregistered():
    """CLI 内置渠道：预注册（不靠 toml）/默认开/可枚举。"""
    ch = builtin_cli_channel()
    assert isinstance(ch, ChannelDescriptor)
    assert ch.name == BUILTIN_CLI_NAME == "cli"
    assert ch.source == BUILTIN_CLI_SOURCE == "cli"
    assert ch.kind == KIND_BUILTIN and ch.enabled is True and ch.path is None
    assert ch.origin == "builtin"
    assert ch.capabilities.text is True
    assert ch.capabilities.approval_presenters == ("local", "bus")
    assert ch.capabilities.approval_modal is False
    with _empty_product_packs(), tempfile.TemporaryDirectory() as tmp:
        reg = build_channel_registry(tmp)   # 空工作区（无 channel.toml）
        assert reg.names() == ["cli"], reg.names()
        assert reg.sources() == ["cli"], reg.sources()
        cli = reg.get("cli")
        assert cli is not None and cli.kind == KIND_BUILTIN
        assert [c.name for c in reg.enabled_channels()] == ["cli"]
        assert reg.get("webui") is None, "WebUI 不再是 active builtin"
        assert reg.get("desktop") is None, "desktop 不再有渠道预设"
        assert not hasattr(reg, "start"), "Registry 只发现/登记，不启动"
    print("✅ CLI-only 内置渠道预注册（kind/source/默认开——不靠用户 toml）")


def test_registry_semantics():
    """注册表：同名覆盖告警 / 枚举 / source 去重（不负责启动）。"""
    reg = ChannelRegistry()
    reg.register(builtin_cli_channel())
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        reg.register(ChannelSpec(name="cli", source="cli", description="替换"))
    assert "重复注册" in err.getvalue(), err.getvalue()
    assert reg.get("cli").description == "替换"
    reg.register(ChannelSpec(name="off", source="off", enabled=False))
    # 枚举稳定（sorted）+ sources 去重
    assert reg.names() == ["cli", "off"]
    assert reg.sources() == ["cli", "off"]
    assert [c.name for c in reg.enabled_channels()] == ["cli"]
    assert not hasattr(reg, "start"), "Registry 不提供启动入口"
    print("✅ 注册表语义（覆盖告警/枚举 sorted/不启动）")


def test_manifest_channel_adapter():
    """channel.toml 适配：声明注册 + enabled 跳过 + entry 只记录。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        chans = root / ".deeparche" / "channels"
        chans.mkdir(parents=True)
        _channel_pkg(chans, "demo",
                     '[channel]\ndescription = "演示渠道"\n'
                     'source = "demo"\nentry = "runtime.py:start"\n'
                     '[channel.capabilities]\ntext = true\nimage = true\n'
                     'stream = true\nroles = ["controller", "observer"]\n'
                     'approval_presenters = ["local"]\n')
        _channel_pkg(chans, "source-default",
                     '[channel]\ndescription = "缺省 source"\n')
        _channel_pkg(chans, "offline",
                     '[channel]\ndescription = "禁用"\nenabled = false\n')
        err = io.StringIO()
        with _empty_product_packs(), contextlib.redirect_stderr(err):
            reg = build_channel_registry(tmp)
        assert reg.names() == ["cli", "demo", "source-default"], reg.names()
        fs = reg.get("demo")
        assert fs.kind == KIND_MANIFEST and fs.source == "demo"
        assert fs.entry == "runtime.py:start" and fs.path is not None
        assert fs.description == "演示渠道"
        assert fs.origin == "manifest"
        assert isinstance(fs.capabilities, ChannelCapabilities)
        assert fs.capabilities.text and fs.capabilities.image
        assert fs.capabilities.stream
        assert fs.capabilities.roles == ("controller", "observer")
        assert fs.capabilities.approval_presenters == ("local",)
        for bad in (["auto"], [], ["local", "nope"]):
            try:
                ChannelCapabilities(approval_presenters=bad)
                assert False, f"非法 approval_presenters 应拒绝: {bad}"
            except ValueError:
                pass
        assert reg.get("source-default").source == "source-default"  # 缺省=包名
        assert reg.get("offline") is None, "enabled=false 渠道应跳过"
        assert "enabled=false" in err.getvalue(), err.getvalue()
        assert reg.sources() == ["cli", "demo", "source-default"]
        # 发现阶段不 import entry；坏 entry 只在 activate 报错
        assert "runtime" not in sys.modules
        launcher = ChannelLauncher(harness=object(), registry=reg)
        try:
            launcher.activate("demo", session=object())
            assert False, "坏 entry 应在 activate 失败"
        except ChannelLaunchError as exc:
            assert "渠道工厂失败" in str(exc), exc
    print("✅ channel.toml 适配（声明注册/enabled 跳过/entry 延迟）")


def test_product_pack_root_discovery():
    """产品 packs 根：不存在不报错；存在时只按 channel.toml 发现并标 product-pack。"""
    from unittest import mock

    root = channel_packs_root()
    assert root.name == "packs" and root.parent.name == "channels", root
    with tempfile.TemporaryDirectory() as tmp:
        pack_root = Path(tmp) / "packs"
        with mock.patch(
                "deeparche.product.channels.registry.channel_packs_root",
                return_value=pack_root):
            # 根不存在 = 空根（不报错）
            empty = build_channel_registry(tmp)
            assert empty.names() == ["cli"], empty.names()
            roots = channel_scan_roots(tmp)
            assert roots[-1].path == pack_root and roots[-1].origin == "builtin"

            _channel_pkg(pack_root, "probe",
                         '[channel]\nsource = "probe"\n')
            reg = build_channel_registry(tmp)
        assert reg.names() == ["cli", "probe"], reg.names()
        probe = reg.get("probe")
        assert probe.kind == KIND_MANIFEST and probe.source == "probe"
        assert probe.origin == "product-pack", probe.origin
        assert probe.path is not None and "runtime" not in sys.modules
    print("✅ 产品 packs 根发现（空根容错 + product-pack origin）")


def test_launcher_factory_lifecycle_and_harness_context():
    """Launcher：发现不 import，activate 才 import；只 start/stop Display。"""
    mod_name = "chan_ext_probe"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        chans = root / ".deeparche" / "channels"
        chans.mkdir(parents=True)
        display_src = (
            "class Display:\n"
            "    def __init__(self, ctx):\n"
            "        self.ctx = ctx\n"
            "        self.started = False\n"
            "        self.stopped = False\n"
            "    def start(self):\n"
            "        self.started = True\n"
            "    def stop(self):\n"
            "        self.stopped = True\n"
            "def factory(ctx):\n"
            "    return Display(ctx)\n"
            "def bad_factory(ctx):\n"
            "    return None\n"
            "def fail_factory(ctx):\n"
            "    class Bad(Display):\n"
            "        def start(self):\n"
            "            raise RuntimeError('start boom')\n"
            "    return Bad(ctx)\n")
        for name, factory in (("probe", "factory"),
                              ("bad", "bad_factory"),
                              ("fail", "fail_factory")):
            body = (f'[channel]\nsource = "{name}"\n'
                    f'entry = "chan_ext_probe.py:{factory}"\n')
            if name == "probe":
                body += ('[channel.capabilities]\n'
                         'approval_presenters = ["bus"]\n')
            pkg = _channel_pkg(chans, name, body)
            (pkg / "chan_ext_probe.py").write_text(
                display_src, encoding="utf-8")
        _channel_pkg(chans, "escape",
                     '[channel]\nsource = "escape"\n'
                     'entry = "../evil.py:factory"\n')
        try:
            reg = build_channel_registry(tmp)
            assert mod_name not in sys.modules, "发现阶段不得 import entry"
            harness = SimpleNamespace(
                turn=object(), command=object(), event=object())
            handle = SimpleNamespace(session_ref=SimpleNamespace(
                session_id="ses-probe"))
            launcher = ChannelLauncher(harness=harness, registry=reg)
            display = launcher.activate(
                "probe", {"k": "v"}, approval_policy={"effective_mode": "manual"},
                approval_presenter="bus", can_decide=False, session=handle)
            assert display.started is True
            assert display.ctx.harness is harness, "harness 公共面必须原样传递"
            assert display.ctx.session is handle, "process 句柄必须原样传递"
            assert not hasattr(display.ctx, "api"), \
                "ChannelContext 不得再暴露 ProductRuntime/API handle"
            assert display.ctx.config == {"k": "v"}
            assert display.ctx.descriptor.name == "probe"
            assert display.ctx.approval_policy == {"effective_mode": "manual"}
            assert display.ctx.approval_presenter == "bus"
            assert display.ctx.can_decide is False
            launcher.stop(display)
            assert display.stopped is True
            assert launcher.active() == {}

            for bad, needle in (("local", "不支持"), ("auto", "未知")):
                try:
                    launcher.activate("probe", approval_presenter=bad,
                                      session=handle)
                    assert False, f"越界 presenter 应拒绝: {bad}"
                except ChannelLaunchError as exc:
                    assert needle in str(exc), exc

            try:
                launcher.activate("bad", session=handle)
                assert False, "坏 factory 应失败"
            except ChannelLaunchError as exc:
                assert "不是 Display" in str(exc), exc
            try:
                launcher.activate("fail", session=handle)
                assert False, "Display.start 失败应可见"
            except ChannelLaunchError as exc:
                assert "Display 启动失败" in str(exc), exc
            try:
                launcher.activate("escape", session=handle)
                assert False, "越界 entry 应拒绝"
            except ChannelLaunchError as exc:
                assert "越界" in str(exc), exc
            assert launcher.active() == {}, "失败不得留下 active Display"
        finally:
            sys.modules.pop(mod_name, None)
    print("✅ Launcher（延迟 import/harness 公共面/start/stop/失败清理）")


def test_channel_tools_declaration_and_process_install():
    """渠道 tools：相对解析/越界拒绝；process 解析/安装/卸载；Launcher 无工具面。"""
    display_src = (
        "class Display:\n"
        "    def __init__(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def start(self):\n"
        "        pass\n"
        "    def stop(self):\n"
        "        pass\n"
        "def factory(ctx):\n"
        "    return Display(ctx)\n")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        chans = root / ".deeparche" / "channels"
        chans.mkdir(parents=True)
        tooled = _channel_pkg(
            chans, "tooled",
            '[channel]\nsource = "tooled"\n'
            'entry = "chan_ext_probe.py:factory"\ntools = "tools/packs"\n')
        (tooled / "tools" / "packs" / "probe").mkdir(parents=True)
        (tooled / "chan_ext_probe.py").write_text(
            display_src, encoding="utf-8")
        _channel_pkg(
            chans, "escape_tools",
            f'[channel]\nsource = "escape_tools"\n'
            f'tools = "{(root / "outside").as_posix()}"\n')
        _channel_pkg(
            chans, "escape_rel",
            '[channel]\nsource = "escape_rel"\ntools = "../outside"\n')
        (chans / "outside").mkdir()
        (root / "outside").mkdir()

        reg = build_channel_registry(tmp)
        tooled_desc = reg.get("tooled")
        assert tooled_desc.tools == "tools/packs"
        assert tooled_desc.tools_root == (tooled / "tools" / "packs").resolve()

        from deeparche.product.process.channel_tools import (
            ChannelToolError,
            ChannelToolPack,
        )

        pack = ChannelToolPack.resolve(tooled_desc)
        assert pack.declared is True and pack.channel == "tooled"
        assert pack.root == (tooled / "tools" / "packs").resolve()

        class _Runtime:
            def __init__(self):
                self.calls = []

            def install_channel_tools(self, name, root_path, config=None):
                self.calls.append(("install", name, str(root_path),
                                   dict(config or {})))
                return ["probe"]

            def uninstall_channel_tools(self, name):
                self.calls.append(("uninstall", name))

        runtime = _Runtime()
        assert pack.install(runtime, {"role": "controller"}) == ["probe"]
        pack.uninstall(runtime)
        assert runtime.calls == [
            ("install", "tooled",
             str((tooled / "tools" / "packs").resolve()),
             {"role": "controller"}),
            ("uninstall", "tooled")], runtime.calls

        for name, needle in (("escape_tools", "相对"),
                             ("escape_rel", "越界")):
            desc = reg.get(name)
            try:
                ChannelToolPack.resolve(desc)
                assert False, f"{name} tools 应 fail-visible"
            except ChannelToolError as exc:
                assert needle in str(exc), exc
        _channel_pkg(
            chans, "badtype",
            '[channel]\nsource = "badtype"\ntools = 3\n')
        try:
            build_channel_registry(tmp)
            assert False, "非字符串 tools 应在发现期拒绝"
        except ValueError as exc:
            assert "tools" in str(exc), exc

        # Launcher 只激活 Display：不安装/卸载工具，不暴露工具 API。
        launcher = ChannelLauncher(harness=SimpleNamespace(), registry=reg)
        assert not hasattr(launcher, "api")
        assert not hasattr(launcher, "_install_tools")
        assert not hasattr(launcher, "_rollback_tools")
        display = launcher.activate("tooled", session=object())
        launcher.stop(display)
    print("✅ 渠道 tools：声明解析 + process 安装/卸载 + Launcher 无工具面")


def test_cli_has_no_private_queue_source():
    """T5：CLI 不再持有私有 InputQueue/source 第二真源。

    渠道注册表仍是 `cli` source 的唯一声明（`build_channel_registry`）；
    CLI 输入路由经 Harness 单源（不复制 source 字面量、不安装第二队列）。
    """
    with tempfile.TemporaryDirectory() as tmp:
        reg = build_channel_registry(tmp)
        assert reg.get("cli").source == BUILTIN_CLI_SOURCE
        cli_dir = Path(code_dir) / "deeparche" / "product" / "cli"
        for path in cli_dir.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "install_cli_input_queue" not in text, \
                f"{path.name} 不得安装 CLI 私有输入队列"
            assert "InputQueue" not in text, \
                f"{path.name} 不得直接持有 InputQueue"
    print("✅ CLI 无私有队列 source（渠道注册表 cli source 单源）")


def test_no_runtime_change():
    """零行为变化：装配注册表不触碰运行时对象/工具面。"""
    with _empty_product_packs(), tempfile.TemporaryDirectory() as tmp:
        reg = build_channel_registry(tmp)
        # 渠道模型可见化——不产生任何注册副作用（工具/预设/队列均不受影响）
        assert isinstance(reg, ChannelRegistry)
        assert len(reg.channels()) == 1
        assert {c.name for c in reg.channels()} == {"cli"}
        assert all(c.kind == KIND_BUILTIN for c in reg.channels())
    print("✅ 零行为变化（渠道模型可见化——无运行时副作用）")


def test_channel_address_contract():
    """S6：ChannelAddress（kind/id/extra + to_handle）序列化 + 逆解析。"""
    from deeparche.product.channels import (
        ADDRESS_CHANNEL,
        ADDRESS_DM,
        ADDRESS_KINDS,
        ADDRESS_WEBUI,
        ChannelAddress,
        parse_handle,
    )

    a = ChannelAddress(kind=ADDRESS_DM, id="oc_x", extra={"chat_type": "p2p"})
    assert a.to_handle() == "dm:oc_x"
    assert a == ChannelAddress(ADDRESS_DM, "oc_x", {"chat_type": "p2p"})
    d = a.to_dict()
    assert d == {"kind": "dm", "id": "oc_x", "extra": {"chat_type": "p2p"}}, d
    assert ChannelAddress.from_dict(d) == a, "字典往返应保真（含 extra）"
    assert ChannelAddress.from_dict({"kind": ADDRESS_WEBUI, "id": "s1"}) == \
        ChannelAddress(ADDRESS_WEBUI, "s1", None), "地址 kind ≠ 渠道预设"
    # 句柄不含 extra（回复路由稳定）；逆解析只切首个冒号（id 可含冒号）
    assert parse_handle(a.to_handle()) == ChannelAddress("dm", "oc_x", None)
    assert parse_handle("channel:oc_g:tail") == \
        ChannelAddress("channel", "oc_g:tail", None)
    for bad in ("", "nosep", ":x", "x:"):
        try:
            parse_handle(bad)
            assert False, bad
        except ValueError:
            pass
    for kind in (ADDRESS_DM, ADDRESS_CHANNEL, "webhook", "console", "webui"):
        assert kind in ADDRESS_KINDS, kind
    print("✅ ChannelAddress（handle/字典往返 + 首冒号逆解析）")


def test_capability_matrix_single_source():
    """S6：能力矩阵与 source 单源对齐 + 文档逐字一致（CLI-only）。"""
    from deeparche.product.channels import (
        BUILTIN_CLI_SOURCE,
        CAPABILITY_CARD_FULL,
        CAPABILITY_CARD_NONE,
        CHANNEL_CAPABILITIES,
        QUEUE_INPUT_QUEUE,
        render_capability_matrix_md,
    )

    keys = [c.key for c in CHANNEL_CAPABILITIES]
    assert keys == ["cli"], keys
    assert len(set(keys)) == len(keys), "键唯一"
    sources = {c.source for c in CHANNEL_CAPABILITIES}
    assert sources == {BUILTIN_CLI_SOURCE}, sources
    # 注册面（生产装配：CLI-only）——source/descriptor 与矩阵一致
    with _empty_product_packs(), tempfile.TemporaryDirectory() as tmp:
        reg = build_channel_registry(tmp)
    assert set(reg.names()) == {"cli"}
    assert set(reg.sources()) == sources, (reg.sources(), sources)
    # 队列列唯一写法；card 档位值合法
    assert all(c.queue == QUEUE_INPUT_QUEUE for c in CHANNEL_CAPABILITIES)
    card_vals = {c.card for c in CHANNEL_CAPABILITIES}
    assert card_vals <= {CAPABILITY_CARD_FULL, CAPABILITY_CARD_NONE}, card_vals
    # 文档逐字一致（文档块 = 常量渲染——漂移即断）
    # 仓库根：DACH_REPO_ROOT（run_all_tests 注入——WSL 本地副本为平铺布局，
    # docs/ 须回真实仓库根读）；直跑回退 code_dir.parent（真实仓库根）。
    repo_root = Path(os.environ.get("DACH_REPO_ROOT") or Path(code_dir).parent)
    doc = (repo_root / "docs" /
           "渠道能力矩阵-20260927.md").read_text(encoding="utf-8")
    assert render_capability_matrix_md() in doc, \
        "文档矩阵与常量漂移（重跑 render_capability_matrix_md）"
    print("✅ 能力矩阵单源（CLI-only · source 对齐 · 文档逐字一致）")


def test_channel_tool_master_physical_isolation():
    """OUT-394：channel 工具只进独立 registry；master 永不出现。"""
    from deeparche.core.types import StreamEvent, Usage
    from deeparche.product.api import ProductRuntime
    from deeparche.product.tools.namespace import package_catalog_snapshot

    class _MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done", usage=Usage(
                input_tokens=1, output_tokens=1))

        def complete(self, messages, tools=None, capabilities=None):
            return ("ok", None, None, None, None)

    def _pack(root: Path, tool: str) -> None:
        p = root / "pack"
        p.mkdir(parents=True)
        (p / "tool.toml").write_text(
            f'[tool]\nname="pack"\ntools=["{tool}"]\ncommands=[]\n'
            'entry="entry.py:register"\n', encoding="utf-8")
        (p / "entry.py").write_text(
            'def register(registry, *, work_dir, tools_config=None):\n'
            f'    registry.add(name="{tool}", description="x", '
            'parameters={"type":"object","properties":{}}, '
            'fn=lambda: "x", read_only=True)\n', encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="channel_iso_") as td:
        work = Path(td)
        cfg = work / ".deeparche"
        cfg.mkdir()
        (cfg / "deeparche.toml").write_text(
            '[providers.mock]\nname="Mock"\nbase_url="https://mock.local"\n'
            'api_key="${MOCK_KEY}"\nprotocol="compatible"\n'
            'models=["mock-model"]\ndefault_model="mock-model"\n'
            '[model_calls.title]\nenabled=false\n', encoding="utf-8")
        os.environ.setdefault("MOCK_KEY", "mock")
        roots = {}
        for name, tool in (("a", "channel_a"), ("b", "channel_b")):
            roots[name] = work / "packs" / name
            _pack(roots[name], tool)
        rt = ProductRuntime(work_dir=str(work), load_env=False,
                            provider="mock", llm=_MockLLM())
        try:
            base = set(rt.master_tools.names)
            rt.install_channel_tools("a", roots["a"])
            rt.install_channel_tools("b", roots["b"])
            # P2a：tools manager 聚合 channel roots（生命周期仍归 install/uninstall）
            src_mgr = getattr(rt.components, "tool_source_manager", None)
            assert src_mgr is not None, "装配应提供 ToolSourceManager"
            assert src_mgr.owner_scopes().get("channel") == (
                "channel:a", "channel:b"), src_mgr.owner_scopes()
            # 重装配投影（/cd 等价：新 master 作宿主）后聚合仍跟随 channel 账本
            new_master_for_reconcile = rt.master_tools.clone()
            rt._reconcile_channel_tools(registry=new_master_for_reconcile)
            assert src_mgr.owner_scopes().get("channel") == (
                "channel:a", "channel:b"), src_mgr.owner_scopes()
            assert "channel_a" not in rt.master_tools.names
            assert "channel_b" not in rt.master_tools.names
            assert set(rt.master_tools.names) == base
            view = rt.components.tools
            assert {"channel_a", "channel_b"} <= set(view.names)
            assert set(rt._channel_tools["a"]["registry"].names) == {"channel_a"}
            assert set(rt._channel_tools["b"]["registry"].names) == {"channel_b"}
            assert not any(
                e["package_ref"].startswith("channel:")
                for e in package_catalog_snapshot(rt.master_tools))
            # /cd 的等价投影：新 master 只作为宿主，channel 重建到新独立 registry。
            new_master = rt.master_tools.clone()
            rt._register_channel_record(
                "a", rt._channel_tools["a"], registry=new_master)
            assert "channel_a" not in new_master.names
            assert set(rt._channel_tools["a"]["registry"].names) == {"channel_a"}
            # uninstall 只清 channel registry；master/view 保持正确。
            a_reg = rt._channel_tools["a"]["registry"]
            rt.uninstall_channel_tools("a")
            assert a_reg.names == []
            current = rt.components.tools
            assert "channel_a" not in current.names
            assert "channel_b" in current.names
            assert set(rt.master_tools.names) == base
            assert src_mgr.owner_scopes().get("channel") == ("channel:b",), \
                src_mgr.owner_scopes()
            rt.uninstall_channel_tools("b")
            assert set(rt.master_tools.names) == base
            assert not ({"channel_a", "channel_b"} & set(rt.components.tools.names))
            assert "channel" not in src_mgr.owner_scopes(), \
                src_mgr.owner_scopes()
        finally:
            rt.close()
    print("✅ channel 物理隔离：master 无 channel / 独立 registry / uninstall 只清 channel")


def _channel_root_config_workdir(work: Path, tools_toml: str = "") -> None:
    """写临时工作区配置（provider + 可选 [tools] 段）。"""
    cfg = work / ".deeparche"
    cfg.mkdir()
    (cfg / "deeparche.toml").write_text(
        '[providers.mock]\nname="Mock"\nbase_url="https://mock.local"\n'
        'api_key="${MOCK_KEY}"\nprotocol="compatible"\n'
        'models=["mock-model"]\ndefault_model="mock-model"\n'
        '[model_calls.title]\nenabled=false\n' + tools_toml,
        encoding="utf-8")


def _channel_probe_pack(root: Path) -> None:
    """临时渠道工具 pack：捕获 scoped tools_config 并注册 probe_tool。"""
    pack = root / "probe"
    pack.mkdir(parents=True)
    (pack / "tool.toml").write_text(
        '[tool]\nname="probe"\ntools=["probe_tool"]\ncommands=[]\n'
        'entry="entry.py:register"\n', encoding="utf-8")
    (pack / "entry.py").write_text(
        'import json\n'
        'from pathlib import Path\n\n'
        'def register(registry, *, work_dir, tools_config=None):\n'
        '    Path(work_dir, "captured.json").write_text(\n'
        '        json.dumps(tools_config, ensure_ascii=False, sort_keys=True),\n'
        '        encoding="utf-8")\n'
        '    registry.add(name="probe_tool", description="x",\n'
        '                 parameters={"type": "object", "properties": {}},\n'
        '                 fn=lambda: "x", read_only=True)\n',
        encoding="utf-8")


def _captured_tools_config(work: Path) -> dict:
    return json.loads((work / "captured.json").read_text(encoding="utf-8"))


def _channel_mock_llm() -> object:
    from deeparche.core.types import StreamEvent, Usage

    class _MockLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done", usage=Usage(
                input_tokens=1, output_tokens=1))

        def complete(self, messages, tools=None, capabilities=None):
            return ("ok", None, None, None, None)

    return _MockLLM()


def test_channel_tools_default_root_tools_config():
    """DEC-000132：渠道 pack 默认读根 [tools.<pack>]；显式配置完全接管。"""
    from deeparche.product.api import ProductRuntime

    old_key = os.environ.get("MOCK_KEY")
    os.environ["MOCK_KEY"] = "mock"
    try:
        with tempfile.TemporaryDirectory(prefix="channel_root_cfg_") as td:
            work = Path(td)
            _channel_root_config_workdir(
                work,
                '\n[tools.policy]\n'
                'only_resources = ["builtin", "product", "user", "agent", '
                '"channel"]\n'
                '[tools.probe]\ntimeout_s = 10\n'
                '[tools.other]\nsecret = "x"\n')
            packs = work / "packs"
            _channel_probe_pack(packs)
            rt = ProductRuntime(work_dir=str(work), load_env=False,
                                provider="mock", llm=_channel_mock_llm())
            try:
                names = rt.install_channel_tools("a", packs)
                assert names == ["probe_tool"], names
                # A：根 [tools.probe] 进入渠道 pack 的 scoped 视图；
                # D：其他 [tools.<name>] 的字段不进入该 pack 视图。
                assert _captured_tools_config(work) == {
                    "probe": {"timeout_s": 10}}, _captured_tools_config(work)
                reg = rt._channel_tools["a"]["registry"]
                assert set(reg.names) == {"probe_tool"}
                assert reg.get("probe_tool").scope == "channel:a"
                assert "probe_tool" in rt.components.tools.names
                # D：渠道工具不进 master。
                assert "probe_tool" not in rt.master_tools.names
                # E：同 runtime 重复 install 只增引用计数。
                rt.install_channel_tools("a", packs)
                assert rt._channel_tools["a"]["refs"] == 2
                rt.uninstall_channel_tools("a")
                assert "probe_tool" in rt.components.tools.names
                # E：重装配投影（/cd 等价）后默认根配置仍进入 scoped 视图。
                rt._reconcile_channel_tools(
                    registry=rt.master_tools.clone())
                assert _captured_tools_config(work) == {
                    "probe": {"timeout_s": 10}}, _captured_tools_config(work)
                assert set(rt._channel_tools["a"]["registry"].names) == {
                    "probe_tool"}
                # D：归零后从当前视图与账本移除；master 始终无渠道工具。
                rt.uninstall_channel_tools("a")
                assert rt._channel_tools == {}
                assert "probe_tool" not in rt.components.tools.names
                assert "probe_tool" not in rt.master_tools.names
                # C：显式 {} = 明确空配置（不替换为根 [tools]）。
                rt.install_channel_tools("empty", packs, {})
                assert _captured_tools_config(work) == {}
                rt.uninstall_channel_tools("empty")
                # C：显式 dict = 最终配置（不合并根 [tools] 的 10）。
                rt.install_channel_tools(
                    "override", packs, {"probe": {"timeout_s": 3}})
                assert _captured_tools_config(work) == {
                    "probe": {"timeout_s": 3}}, _captured_tools_config(work)
                rt.uninstall_channel_tools("override")
            finally:
                rt.close()
    finally:
        if old_key is None:
            os.environ.pop("MOCK_KEY", None)
        else:
            os.environ["MOCK_KEY"] = old_key
    print("✅ 渠道工具默认根 [tools.<pack>]：scoped 透传/显式接管/隔离/生命周期")


def test_channel_tools_no_root_tools_config():
    """B：根无 [tools] 时渠道 pack 得到空视图（使用 pack 自身默认）。"""
    from deeparche.product.api import ProductRuntime

    old_key = os.environ.get("MOCK_KEY")
    os.environ["MOCK_KEY"] = "mock"
    try:
        with tempfile.TemporaryDirectory(prefix="channel_no_root_cfg_") as td:
            work = Path(td)
            _channel_root_config_workdir(work)
            packs = work / "packs"
            _channel_probe_pack(packs)
            rt = ProductRuntime(work_dir=str(work), load_env=False,
                                provider="mock", llm=_channel_mock_llm())
            try:
                assert rt.install_channel_tools("a", packs) == ["probe_tool"]
                assert _captured_tools_config(work) == {}
                assert "probe_tool" in rt.components.tools.names
                rt.uninstall_channel_tools("a")
                assert "probe_tool" not in rt.components.tools.names
            finally:
                rt.close()
    finally:
        if old_key is None:
            os.environ.pop("MOCK_KEY", None)
        else:
            os.environ["MOCK_KEY"] = old_key
    print("✅ 渠道工具无根 [tools]：空视图、pack 默认、不异常")


def test_channel_runtime_host_install_failure_rolls_back():
    """E：安装失败仍回滚关闭 runtime（默认配置源不改变生命周期）。"""
    from deeparche.product.process.channel_runtime import ChannelRuntimeHost
    from deeparche.product.process.options import ChannelHostOptions

    class _Runtime:
        instances: list["_Runtime"] = []

        def __init__(self, **_kwargs):
            self.closed = False
            self.calls: list[str] = []
            _Runtime.instances.append(self)

        def install_channel_tools(self, name, root, config=None):
            self.calls.append("install")
            raise RuntimeError("probe install 失败")

        def close(self):
            self.calls.append("close")
            self.closed = True

    with tempfile.TemporaryDirectory(prefix="channel_host_rb_") as td:
        tools_root = Path(td) / "tools"
        tools_root.mkdir()
        descriptor = SimpleNamespace(
            name="demo", tools="tools", tools_root=tools_root)
        host = ChannelRuntimeHost(
            ChannelHostOptions(work_dir=td), descriptor)
        with mock.patch("deeparche.product.api.ProductRuntime", _Runtime):
            try:
                host.create(
                    SimpleNamespace(work_dir=td, session_id=""),
                    restore=False)
            except RuntimeError as exc:
                assert "probe install 失败" in str(exc), exc
            else:
                raise AssertionError("安装失败必须向上可见")
    runtime = _Runtime.instances[0]
    assert runtime.closed is True, "安装失败必须关闭半成品 runtime"
    assert runtime.calls == ["install", "close"], runtime.calls
    print("✅ 渠道 runtime 安装失败回滚（先可见失败，再关闭半成品）")


def test_channel_runtime_host_forwards_restore():
    """F4：渠道 host 按 open/resume 传入的 restore 构造 runtime（不固定）。"""
    from deeparche.product.process.channel_runtime import ChannelRuntimeHost
    from deeparche.product.process.options import ChannelHostOptions

    class _Runtime:
        instances: list["_Runtime"] = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            _Runtime.instances.append(self)

        def close(self):
            pass

    with tempfile.TemporaryDirectory(prefix="channel_host_restore_") as td:
        descriptor = SimpleNamespace(name="demo")
        host = ChannelRuntimeHost(
            ChannelHostOptions(work_dir=td), descriptor)
        with mock.patch("deeparche.product.api.ProductRuntime", _Runtime):
            host.create(
                SimpleNamespace(work_dir=td, session_id="ses-open"),
                restore=False)
            host.create(
                SimpleNamespace(work_dir=td, session_id="ses-resume"),
                restore=True)
            host.create(
                SimpleNamespace(work_dir=td, session_id=""),
                restore=True)
    opened, resumed, pending = _Runtime.instances
    assert opened.kwargs["restore_product_state"] is False, opened.kwargs
    assert resumed.kwargs["restore_product_state"] is True, resumed.kwargs
    assert "restore_product_state" not in pending.kwargs, pending.kwargs
    print("✅ 渠道 runtime host 转发 restore（open=False/resume=True/pending=False）")


def test_channel_disabled_ref_stays_isolated():
    """OUT-394：channel disabled refs 生效且不进入全局 catalog。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import (
        PackageCatalog,
        PackageRef,
        package_catalog_snapshot,
    )
    from deeparche.product.tools.policy import PolicySpec
    from deeparche.product.tools.registry import register_tool_pack_root

    with tempfile.TemporaryDirectory(prefix="channel_disabled_") as td:
        work = Path(td)
        pack = work / "packs" / "pack"
        pack.mkdir(parents=True)
        (pack / "tool.toml").write_text(
            '[tool]\nname="pack"\ntools=["probe"]\ncommands=[]\n'
            'entry="entry.py:register"\n', encoding="utf-8")
        (pack / "entry.py").write_text(
            'def register(registry, *, work_dir, tools_config=None):\n'
            '    registry.add(name="probe", description="x", '
            'parameters={"type":"object","properties":{}}, '
            'fn=lambda: "x", read_only=True)\n', encoding="utf-8")
        channel_reg = ToolRegistry()
        channel_catalog = PackageCatalog()
        names = register_tool_pack_root(
            channel_reg, work / "packs", source_prefix="channel:demo",
            work_dir=str(work), catalog=channel_catalog,
            policy=PolicySpec(exclude_packages=(
                PackageRef.parse("channel:demo/pack"),)))
        assert names == [] and channel_reg.names == []
        assert channel_catalog.get("channel:demo/pack").status == "disabled"
        assert package_catalog_snapshot(ToolRegistry()) == []
    print("✅ channel disabled refs：独立 catalog 生效、不进全局")


def test_channel_transaction_and_command_conflict():
    """B9：失败恢复 names/registry/catalog；同名 channel command 不静默覆盖。"""
    from deeparche.core.tools import CommandDef, ToolRegistry
    from deeparche.product.api.runtime import (
        WorkspaceAssembler,
        _restore_channel_state,
        _snapshot_channel_state,
    )
    from deeparche.product.tools.namespace import PackageCatalog

    master = ToolRegistry()
    master.add(name="global_tool", description="global",
               parameters={"type": "object", "properties": {}},
               fn=lambda: "g", read_only=True)
    master.add_command(CommandDef("/global", "global", lambda ctx, arg: None))

    channel_reg = ToolRegistry()
    channel_reg.add(name="channel_tool", description="channel",
                    parameters={"type": "object", "properties": {}},
                    fn=lambda: "c", read_only=True)
    channel_reg.add_command(CommandDef("/global", "channel", lambda ctx, arg: None))
    catalog = PackageCatalog()
    record = {"names": ["channel_tool"], "registry": channel_reg,
              "catalog": catalog, "refs": 1, "root": "R"}
    ledger = {"demo": record}
    state = _snapshot_channel_state(ledger)

    # 模拟失败装配的半成品，然后事务恢复。
    replacement = ToolRegistry()
    record["names"] = ["half"]
    record["registry"] = replacement
    record["catalog"] = PackageCatalog()
    catalog.entries["bad"] = object()
    _restore_channel_state(ledger, state)
    assert ledger["demo"]["names"] == ["channel_tool"]
    assert ledger["demo"]["registry"] is channel_reg
    assert ledger["demo"]["catalog"] is catalog
    assert "bad" not in catalog.entries

    comps = SimpleNamespace(tools=ToolRegistry(),
                            loop=SimpleNamespace(tools=ToolRegistry()))
    asm = SimpleNamespace(tools=comps.tools)
    fake = SimpleNamespace(_channel_tools=ledger, master_tools=master,
                           components=comps, assembly=asm)
    try:
        WorkspaceAssembler._rebuild_tool_view_from_master(fake)
    except ValueError as exc:
        assert "命令" in str(exc) and "/global" in str(exc), exc
    else:
        raise AssertionError("同名 channel command 必须 fail-visible")
    print("✅ B9：channel 事务全恢复 + 同名 command fail-visible")


def test_channel_host_commands_use_harness_command_service():
    """T7：ChannelHost.execute_command 只经公开 Harness CommandService。"""
    from deeparche.product.harness import (
        Attachment, CommandService, SessionHandle, SessionRef,
    )
    from deeparche.product.orch.channel import ChannelHost

    class _Runtime:
        def __init__(self):
            self.work_dir = "w"
            self.session_id = "ses-1"
            self.generation = 3
            self.calls = []

        @property
        def session_ref(self):
            return SessionRef(self.work_dir, self.session_id, self.generation)

        def command_context(self, *, emit=None, confirm=None, select=None,
                            render_history=None, **_kwargs):
            return SimpleNamespace(
                emit=emit or (lambda text, level="info": None),
                request_run="", last_command_result=None,
                confirm=confirm, select=select,
                render_history=render_history)

        def execute_command(self, attachment_id, text, *, ctx=None):
            self.calls.append((attachment_id, str(text)))
            if text == "/resume":
                self.session_id = "ses-2"
                ctx.last_command_result = SimpleNamespace(
                    status="ok", code="", message="")
                return True
            if text.startswith("/ok"):
                ctx.emit("line-1", "info")
                ctx.emit("line-2", "warn")
                ctx.last_command_result = SimpleNamespace(
                    status="ok", code="", message="")
                return True
            return False

        def _execute_command_internal(self, *_args, **_kwargs):
            raise AssertionError("ChannelHost 不得走私有命令旁路")

    runtime = _Runtime()
    ref = runtime.session_ref
    handle = SessionHandle(
        session_ref=ref,
        attachment=Attachment(attachment_id="att-1", session_ref=ref,
                              role="controller", lease_id="lease-1"),
        owner_id="channel", lease_id="lease-1")
    rekeys = []

    def _rekey(old, _runtime, new_ref):
        rekeys.append((old.session_ref, new_ref))
        n = len(rekeys) + 1
        return SessionHandle(
            session_ref=new_ref,
            attachment=Attachment(attachment_id=f"att-{n}",
                                  session_ref=new_ref, role="controller",
                                  lease_id=f"lease-{n}"),
            owner_id=old.owner_id, lease_id=f"lease-{n}")

    commands = CommandService(lambda _handle: runtime, rekey=_rekey)
    # 命令面与 typed Harness API 单源：同一 CommandService → 同一运行时命令 handler。
    typed = commands.execute(handle, "/ok")
    assert typed.ok is True and typed.last_command_result.status == "ok"
    assert [row.text for row in typed.output] == ["line-1", "line-2"]
    assert runtime.calls == [("att-1", "/ok")]

    host = ChannelHost.for_service(SimpleNamespace(command=commands), handle)
    lines = []
    assert host.execute_command(
        "/ok", emit=lambda text, level: lines.append((level, text))) is True
    assert runtime.calls == [("att-1", "/ok"), ("att-1", "/ok")]
    assert lines == [("info", "line-1"), ("warn", "line-2")]
    assert host.execute_command("/nope") is False
    assert host.execute_command("/resume") is True
    assert rekeys and rekeys[0][1].session_id == "ses-2"
    assert host.execute_command("/ok") is True
    assert runtime.calls[-1] == ("att-2", "/ok")
    assert host.execute_command("/ok") is True
    assert runtime.calls[-1] == ("att-2", "/ok"), "命令 rekey 后复用新句柄"
    print("✅ ChannelHost 命令只经 Harness CommandService（rekey 采用新句柄）")


def test_channel_host_command_requires_harness_binding():
    """T7：未绑定 Harness 句柄 ⇒ 可见报错（不回退私有旁路）。"""
    from deeparche.product.orch.channel import ChannelHost

    host = ChannelHost(runtime=SimpleNamespace())
    try:
        host.execute_command("/help")
    except RuntimeError as exc:
        assert "for_service" in str(exc), exc
    else:
        raise AssertionError("未绑定 Harness 命令面必须可见报错")
    try:
        ChannelHost(command_service=object())
    except ValueError:
        pass
    else:
        raise AssertionError("command_service/handle 必须成对绑定")
    print("✅ ChannelHost 命令面未绑定 ⇒ fail-visible（无私有旁路回退）")

def test_launcher_context_config_dir_snapshot():
    """T2：activate 快照 ChannelContext.config_dir；不创建、不读取、不注入。"""
    mod_name = "chan_cfg_probe"
    display_src = (
        "class Display:\n"
        "    def __init__(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def start(self):\n"
        "        pass\n"
        "    def stop(self):\n"
        "        pass\n"
        "def factory(ctx):\n"
        "    return Display(ctx)\n")
    with tempfile.TemporaryDirectory(prefix="chan_cfg_ctx_") as tmp:
        work = Path(tmp)
        cfg = work / ".deeparche"
        cfg.mkdir()
        (cfg / "deeparche.toml").write_text("max_turns = 3\n", encoding="utf-8")
        chans = cfg / "channels"
        pkg = _channel_pkg(chans, "probe",
                           '[channel]\nsource = "probe"\n'
                           'entry = "chan_cfg_probe.py:factory"\n')
        (pkg / "chan_cfg_probe.py").write_text(display_src, encoding="utf-8")
        legacy = chans / "probe.toml"
        legacy.write_text("[broken toml\n", encoding="utf-8")
        from deeparche.product.orch.config import channel_config_dir
        try:
            reg = build_channel_registry(tmp)
            assert reg.names() == ["cli", "probe"], reg.names()
            expected = channel_config_dir("probe", work_dir=tmp)
            assert expected == (cfg / "config" / "channels" / "probe"), expected
            launcher = ChannelLauncher(
                harness=SimpleNamespace(work_dir=tmp), registry=reg)
            with mock.patch.object(
                    Path, "read_text",
                    side_effect=AssertionError("激活期间不得读取配置内容")), \
                    mock.patch.object(
                        Path, "open",
                        side_effect=AssertionError("激活期间不得读取配置内容")):
                display = launcher.activate(
                    "probe", {"k": "v"}, session=object())
            ctx = display.ctx
            assert isinstance(ctx.config_dir, Path), ctx.config_dir
            assert ctx.config_dir == expected, (ctx.config_dir, expected)
            assert ctx.config_dir.is_absolute()
            assert ctx.config == {"k": "v"}, "config 必须只来自显式入参"
            assert not ctx.config_dir.exists(), "activate 不得创建配置目录"
            assert not (cfg / "config").exists(), "activate 不得创建 config/"
            launcher.stop(display)

            # 目录内预置伪配置：仍不读取、不注入；config 保持显式 dict。
            ctx.config_dir.mkdir(parents=True)
            (ctx.config_dir / "settings.toml").write_text(
                "[channel]\nmodel = 'evil'\n", encoding="utf-8")
            with mock.patch.object(
                    Path, "read_text",
                    side_effect=AssertionError("激活期间不得读取配置内容")), \
                    mock.patch.object(
                        Path, "open",
                        side_effect=AssertionError("激活期间不得读取配置内容")):
                display = launcher.activate("probe", session=object())
            assert display.ctx.config == {}, display.ctx.config
            assert display.ctx.config_dir == expected
            launcher.stop(display)
            # 旧扁平文件原样保留（不读/不迁移）。
            assert legacy.read_text(encoding="utf-8") == "[broken toml\n"

            # config/channels 下的 channel.toml 不构成渠道 pack（扫描根不变）。
            evil = cfg / "config" / "channels" / "evil"
            evil.mkdir()
            (evil / "channel.toml").write_text(
                '[channel]\nsource = "evil"\n', encoding="utf-8")
            reg2 = build_channel_registry(tmp)
            assert reg2.names() == ["cli", "probe"], reg2.names()
            assert reg2.get("evil") is None
        finally:
            sys.modules.pop(mod_name, None)
    print("✅ ChannelContext.config_dir（activate 快照/不创建/不读/不注入）")


def test_launcher_context_config_dir_workdir_boundary():
    """T2：harness.work_dir 缺失/非法 ⇒ 明确退到 cwd（与函数结果一致）。"""
    mod_name = "chan_cfg_fallback"
    display_src = (
        "class Display:\n"
        "    def __init__(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def start(self):\n"
        "        pass\n"
        "    def stop(self):\n"
        "        pass\n"
        "def factory(ctx):\n"
        "    return Display(ctx)\n")
    with tempfile.TemporaryDirectory(prefix="chan_cfg_cwd_") as tmp:
        root = Path(tmp)
        work = root / "harness-work"
        cwd = root / "cwd"
        for base in (work, cwd):
            (base / ".deeparche").mkdir(parents=True)
            (base / ".deeparche" / "deeparche.toml").write_text(
                "max_turns = 3\n", encoding="utf-8")
        chans = work / ".deeparche" / "channels"
        pkg = _channel_pkg(chans, "probe",
                           '[channel]\nsource = "probe"\n'
                           'entry = "chan_cfg_fallback.py:factory"\n')
        (pkg / "chan_cfg_fallback.py").write_text(display_src, encoding="utf-8")
        from deeparche.product.orch.config import channel_config_dir
        try:
            reg = build_channel_registry(str(work))
            launcher = ChannelLauncher(
                harness=SimpleNamespace(work_dir=str(work)), registry=reg)
            display = launcher.activate("probe", session=object())
            explicit = channel_config_dir("probe", work_dir=str(work))
            assert display.ctx.config_dir == explicit
            assert display.ctx.config_dir == (work / ".deeparche" / "config"
                                              / "channels" / "probe")
            launcher.stop(display)

            expected_cwd = channel_config_dir("probe", work_dir=str(cwd))
            assert expected_cwd != explicit
            for harness in (SimpleNamespace(),
                            SimpleNamespace(work_dir=""),
                            SimpleNamespace(work_dir="   "),
                            SimpleNamespace(work_dir=123)):
                launcher = ChannelLauncher(harness=harness, registry=reg)
                with mock.patch(
                        "deeparche.product.channels.launcher.os.getcwd",
                        return_value=str(cwd)):
                    display = launcher.activate("probe", session=object())
                assert display.ctx.config_dir == expected_cwd, \
                    (harness, display.ctx.config_dir, expected_cwd)
                launcher.stop(display)
        finally:
            sys.modules.pop(mod_name, None)
    print("✅ ChannelContext.config_dir 边界（work_dir 缺失/非法退 cwd）")


def test_channel_config_dir_cross_workdir_isolation():
    """T4：两个 work_dir 同名渠道各自激活；配置目录隔离、不创建、不迁移。"""
    from deeparche.product.orch.config import channel_config_dir

    mod_a, mod_b = "chan_cfg_multi_a", "chan_cfg_multi_b"
    with tempfile.TemporaryDirectory(prefix="chan_cfg_multi_") as tmp:
        root = Path(tmp)
        work1, work2 = root / "work1", root / "work2"
        pkg1 = _local_channel_workdir(work1, mod_a)
        pkg2 = _local_channel_workdir(work2, mod_b)
        user_home = root / "home" / ".deeparche"
        expected1 = channel_config_dir("probe", work_dir=str(work1))
        expected2 = channel_config_dir("probe", work_dir=str(work2))
        try:
            with _empty_product_packs(), \
                    mock.patch("deeparche.product.orch.config.user_config_dir",
                               return_value=user_home), \
                    mock.patch(
                        "deeparche.product.channels.registry.user_config_dir",
                        return_value=user_home):
                reg1 = build_channel_registry(str(work1))
                assert reg1.names() == ["cli", "probe"], reg1.names()
                launcher1 = ChannelLauncher(
                    harness=SimpleNamespace(work_dir=str(work1)),
                    registry=reg1)
                display1 = launcher1.activate("probe", session=object())
                ctx1 = display1.ctx
                assert ctx1.config_dir == expected1
                assert ctx1.config_dir == (work1 / ".deeparche" / "config"
                                           / "channels" / "probe")
                assert ctx1.config_dir.is_absolute()
                assert not ctx1.config_dir.exists(), "activate 不得创建配置目录"
                launcher1.stop(display1)

                # 旧工作区配置：第二次激活前后必须原样保留（不迁移/不删除）。
                ctx1.config_dir.mkdir(parents=True)
                keep = ctx1.config_dir / "settings.toml"
                keep.write_text("[channel]\nmodel = 'keep'\n",
                                encoding="utf-8")
                legacy = work1 / ".deeparche" / "channels" / "probe.toml"
                legacy.write_text("[broken toml\n", encoding="utf-8")

                reg2 = build_channel_registry(str(work2))
                assert reg2.names() == ["cli", "probe"], reg2.names()
                launcher2 = ChannelLauncher(
                    harness=SimpleNamespace(work_dir=str(work2)),
                    registry=reg2)
                display2 = launcher2.activate("probe", session=object())
                ctx2 = display2.ctx
                assert ctx2.config_dir == expected2
                assert ctx1.config_dir != ctx2.config_dir
                assert not ctx2.config_dir.exists(), "activate 不得创建配置目录"
                assert not (work2 / ".deeparche" / "config").exists()
                launcher2.stop(display2)

                for cfg_dir, pack_dir in ((expected1, pkg1),
                                          (expected2, pkg2)):
                    assert cfg_dir != pack_dir
                    assert not cfg_dir.is_relative_to(pack_dir), \
                        (cfg_dir, pack_dir)
                assert ctx1.config_dir == expected1, \
                    "旧快照不得被第二次激活改写"
                assert keep.read_text(encoding="utf-8") == \
                    "[channel]\nmodel = 'keep'\n"
                assert legacy.read_text(encoding="utf-8") == "[broken toml\n"
                assert not (ctx2.config_dir / "settings.toml").exists()

                # config/channels 下的 channel.toml 不进入 registry（扫描根不变）。
                for work in (work1, work2):
                    evil = (work / ".deeparche" / "config" / "channels" / "evil")
                    evil.mkdir(parents=True)
                    (evil / "channel.toml").write_text(
                        '[channel]\nsource = "evil"\n', encoding="utf-8")
                for work in (work1, work2):
                    reg = build_channel_registry(str(work))
                    assert reg.names() == ["cli", "probe"], (work, reg.names())
                    assert reg.get("evil") is None
                    assert all(
                        scan.path != (work / ".deeparche" / "config"
                                      / "channels")
                        for scan in channel_scan_roots(str(work))), work
        finally:
            sys.modules.pop(mod_a, None)
            sys.modules.pop(mod_b, None)
    print("✅ T4 跨 workdir：同名渠道配置目录隔离/不创建/不迁移/不进 registry")


def test_launcher_context_config_dir_snapshot_stable():
    """T4：config_dir 激活后稳定；后续路径函数/其他 workdir 激活不改快照。"""
    from dataclasses import FrozenInstanceError

    from deeparche.product.orch.config import channel_config_dir

    mod_a, mod_b = "chan_cfg_snap_a", "chan_cfg_snap_b"
    with tempfile.TemporaryDirectory(prefix="chan_cfg_snap_") as tmp:
        root = Path(tmp)
        work1, work2 = root / "work1", root / "work2"
        _local_channel_workdir(work1, mod_a)
        _local_channel_workdir(work2, mod_b)
        user_home = root / "home" / ".deeparche"
        expected1 = channel_config_dir("probe", work_dir=str(work1))
        expected2 = channel_config_dir("probe", work_dir=str(work2))
        assert expected1 != expected2
        try:
            with _empty_product_packs(), \
                    mock.patch("deeparche.product.orch.config.user_config_dir",
                               return_value=user_home), \
                    mock.patch(
                        "deeparche.product.channels.registry.user_config_dir",
                        return_value=user_home):
                launcher1 = ChannelLauncher(
                    harness=SimpleNamespace(work_dir=str(work1)),
                    registry=build_channel_registry(str(work1)))
                display1 = launcher1.activate("probe", session=object())
                ctx1 = display1.ctx
                snapshot = ctx1.config_dir
                assert snapshot == expected1
                assert not snapshot.exists()
                try:
                    ctx1.config_dir = expected2
                except FrozenInstanceError:
                    pass
                else:
                    raise AssertionError(
                        "ChannelContext.config_dir 不应可重新赋值")
                assert ctx1.config_dir == snapshot == expected1

                # 后续路径函数（其他 workdir）不改变已激活快照。
                assert channel_config_dir(
                    "probe", work_dir=str(work2)) == expected2
                assert channel_config_dir(
                    "probe", work_dir=str(work1)) == expected1
                assert ctx1.config_dir == snapshot == expected1

                # 其他 workdir 的激活同样不改变旧快照与旧目录状态。
                launcher2 = ChannelLauncher(
                    harness=SimpleNamespace(work_dir=str(work2)),
                    registry=build_channel_registry(str(work2)))
                display2 = launcher2.activate("probe", session=object())
                assert display2.ctx.config_dir == expected2
                assert ctx1.config_dir == snapshot == expected1
                assert not snapshot.exists(), "快照路径不因后续调用被创建"
                launcher2.stop(display2)
                launcher1.stop(display1)
                assert ctx1.config_dir == snapshot == expected1
        finally:
            sys.modules.pop(mod_a, None)
            sys.modules.pop(mod_b, None)
    print("✅ T4 快照：config_dir 激活后稳定（路径函数/其他 workdir 不改变）")


if __name__ == "__main__":
    tests = [
        test_builtin_cli_preregistered,
        test_registry_semantics,
        test_manifest_channel_adapter,
        test_product_pack_root_discovery,
        test_launcher_factory_lifecycle_and_harness_context,
        test_channel_tools_declaration_and_process_install,
        test_cli_has_no_private_queue_source,
        test_no_runtime_change,
        test_channel_address_contract,
        test_capability_matrix_single_source,
        test_channel_tool_master_physical_isolation,
        test_channel_tools_default_root_tools_config,
        test_channel_tools_no_root_tools_config,
        test_channel_runtime_host_install_failure_rolls_back,
        test_channel_runtime_host_forwards_restore,
        test_channel_disabled_ref_stays_isolated,
        test_channel_transaction_and_command_conflict,
        test_channel_host_commands_use_harness_command_service,
        test_channel_host_command_requires_harness_binding,
        test_launcher_context_config_dir_snapshot,
        test_launcher_context_config_dir_workdir_boundary,
        test_channel_config_dir_cross_workdir_isolation,
        test_launcher_context_config_dir_snapshot_stable,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n渠道注册表测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n渠道注册表测试全部通过 ✅（{len(tests)} 项）")
