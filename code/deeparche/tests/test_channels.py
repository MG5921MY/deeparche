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
        launcher = ChannelLauncher(api=object(), registry=reg)
        try:
            launcher.activate("demo")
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


def test_launcher_factory_lifecycle_and_api_handle():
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
            api = SimpleNamespace(closed=False)
            launcher = ChannelLauncher(api=api, registry=reg)
            display = launcher.activate(
                "probe", {"k": "v"}, approval_policy={"effective_mode": "manual"},
                approval_presenter="bus", can_decide=False)
            assert display.started is True
            assert display.ctx.api is api, "API handle 必须原样传递"
            assert display.ctx.config == {"k": "v"}
            assert display.ctx.descriptor.name == "probe"
            assert display.ctx.approval_policy == {"effective_mode": "manual"}
            assert display.ctx.approval_presenter == "bus"
            assert display.ctx.can_decide is False
            launcher.stop(display)
            assert display.stopped is True
            assert launcher.active() == {}
            assert api.closed is False, "Launcher 不得关闭 runtime/api"

            for bad, needle in (("local", "不支持"), ("auto", "未知")):
                try:
                    launcher.activate("probe", approval_presenter=bad)
                    assert False, f"越界 presenter 应拒绝: {bad}"
                except ChannelLaunchError as exc:
                    assert needle in str(exc), exc

            try:
                launcher.activate("bad")
                assert False, "坏 factory 应失败"
            except ChannelLaunchError as exc:
                assert "不是 Display" in str(exc), exc
            try:
                launcher.activate("fail")
                assert False, "Display.start 失败应可见"
            except ChannelLaunchError as exc:
                assert "Display 启动失败" in str(exc), exc
            try:
                launcher.activate("escape")
                assert False, "越界 entry 应拒绝"
            except ChannelLaunchError as exc:
                assert "越界" in str(exc), exc
            assert launcher.active() == {}, "失败不得留下 active Display"
        finally:
            sys.modules.pop(mod_name, None)
    print("✅ Launcher（延迟 import/API handle/start/stop/失败清理）")


def test_channel_tools_declaration_and_launcher():
    """渠道 tools：相对解析/越界拒绝；Launcher 安装/失败回滚/stop 卸载。"""
    display_src = (
        "class Display:\n"
        "    def __init__(self, ctx):\n"
        "        self.ctx = ctx\n"
        "    def start(self):\n"
        "        pass\n"
        "    def stop(self):\n"
        "        pass\n"
        "def factory(ctx):\n"
        "    return Display(ctx)\n"
        "def fail_factory(ctx):\n"
        "    class Bad(Display):\n"
        "        def start(self):\n"
        "            raise RuntimeError('start boom')\n"
        "    return Bad(ctx)\n")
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
        failing = _channel_pkg(
            chans, "failtools",
            '[channel]\nsource = "failtools"\n'
            'entry = "chan_ext_probe.py:fail_factory"\ntools = "tools/packs"\n')
        (failing / "tools" / "packs").mkdir(parents=True)
        (failing / "chan_ext_probe.py").write_text(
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
        for name, needle in (("escape_tools", "相对"),
                             ("escape_rel", "越界")):
            desc = reg.get(name)
            try:
                desc.tools_root
                assert False, f"{name} tools 应 fail-visible"
            except ValueError as exc:
                assert needle in str(exc), exc
        _channel_pkg(
            chans, "badtype",
            '[channel]\nsource = "badtype"\ntools = 3\n')
        try:
            build_channel_registry(tmp)
            assert False, "非字符串 tools 应在发现期拒绝"
        except ValueError as exc:
            assert "tools" in str(exc), exc

        class _Api:
            def __init__(self):
                self.calls = []

            def install_channel_tools(self, name, root_path, config=None):
                self.calls.append(("install", name, str(root_path),
                                   dict(config or {})))
                return ["probe"]

            def uninstall_channel_tools(self, name):
                self.calls.append(("uninstall", name))

        api = _Api()
        launcher = ChannelLauncher(api=api, registry=reg)
        display = launcher.activate("tooled", {"role": "controller"})
        assert api.calls == [("install", "tooled",
                              str((tooled / "tools" / "packs").resolve()),
                              {"role": "controller"})], api.calls
        launcher.stop(display)
        assert api.calls[-1] == ("uninstall", "tooled"), api.calls

        # API 不支持 install_channel_tools：有 tools 的渠道 fail-visible
        try:
            ChannelLauncher(api=SimpleNamespace(), registry=reg).activate(
                "tooled")
            assert False, "API 缺 install_channel_tools 应拒绝"
        except ChannelLaunchError as exc:
            assert "install_channel_tools" in str(exc), exc

        # start 失败：安装后必须回滚卸载
        api2 = _Api()
        try:
            ChannelLauncher(api=api2, registry=reg).activate("failtools")
            assert False, "start 失败应可见"
        except ChannelLaunchError as exc:
            assert "Display 启动失败" in str(exc), exc
        assert api2.calls == [
            ("install", "failtools",
             str((failing / "tools" / "packs").resolve()), {}),
            ("uninstall", "failtools")], api2.calls
    print("✅ 渠道 tools（相对解析/越界拒绝/安装/回滚/stop 卸载）")


def test_source_alignment_with_input_queue():
    """与 InputQueue 对齐：CLI 入队 source == 注册表 CLI source（单源）。"""
    from deeparche.product.cli.queue_wiring import install_cli_input_queue

    with tempfile.TemporaryDirectory() as tmp:
        reg = build_channel_registry(tmp)
        env = SimpleNamespace()
        q = install_cli_input_queue(env)
        from deeparche.product.orch.input_queue import KIND_USER_TEXT
        r = q.enqueue(KIND_USER_TEXT, {"text": "hi"},
                      source=BUILTIN_CLI_SOURCE)   # 入队即审计（不消费）
        assert r.accepted
        sources = {p.get("source") for _, e, p in env.input_queue_events
                   if e == "enqueue"}
        assert sources == {reg.get("cli").source}, sources
        # 单源守卫：CLI 侧不再有裸 "cli" source 字面量（防漂移）
        cli_dir = Path(code_dir) / "deeparche" / "product" / "cli"
        for fname in ("queue_wiring.py", "repl.py"):
            text = (cli_dir / fname).read_text(encoding="utf-8")
            assert 'source="cli"' not in text, f"{fname} 应引用 BUILTIN_CLI_SOURCE"
    print("✅ InputQueue source 对齐（CLI 入队 source == 注册表 cli source）")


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

if __name__ == "__main__":
    tests = [
        test_builtin_cli_preregistered,
        test_registry_semantics,
        test_manifest_channel_adapter,
        test_product_pack_root_discovery,
        test_launcher_factory_lifecycle_and_api_handle,
        test_channel_tools_declaration_and_launcher,
        test_source_alignment_with_input_queue,
        test_no_runtime_change,
        test_channel_address_contract,
        test_capability_matrix_single_source,
        test_channel_tool_master_physical_isolation,
        test_channel_disabled_ref_stays_isolated,
        test_channel_transaction_and_command_conflict,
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
