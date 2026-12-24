#!/usr/bin/env python3
"""批 A 产品硬化测试（2026-09-18）：sandbox_failure + providers fallback。

覆盖（设计：默认行为不变 + 显式配置才改变 + 单源 + 无静默直连）：
1. sandbox failure 策略解析（默认/显式/非法 fail-visible）；
2. build_sandbox：raise 原样上抛；fallback → None + 告警（禁止静默直连）；
3. CLI 注册面：默认可见降级继续注册（warn）；显式 raise → 失败；
4. Runtime 面：默认 raise（构造失败）；显式 fallback → 构造成功 + warnings；
5. fallback 链：未配置 = 原路径（非 FallbackLLM）；显式 = 装配单点注入
   （主 + 备、连接参数按 spec、loop.llm 为链）；非法配置 fail-visible；
6. rebuild_llm 对链的主连接切换（避免 /provider 静默无效）。

运行：python tests/test_product_hardening.py
"""

import os
import sys
import tempfile
import warnings
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
sys.path.insert(0, str(code_dir / "deeparche" / "tests"))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

import deeparche.core.sandbox as sandbox_mod  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.orch.sandbox_policy import (  # noqa: E402
    build_sandbox,
    resolve_sandbox_failure,
)

_MOCK_TOML = """\
[agent]
provider = "mock"
model = "m1"

[providers.mock]
base_url = "https://example.invalid/v1"
api_key = "${HD_MOCK_KEY}"
protocol = "compatible"
default_model = "m1"
"""


class _Raising:
    """替换 create_sandbox：固定抛出（模拟不可用）。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        raise ValueError("模拟沙箱不可用")


def test_sandbox_failure_policy():
    """策略解析：默认按面 / 显式覆盖 / 非法 fail-visible。"""
    assert resolve_sandbox_failure({}, face_default="fallback") == "fallback"
    assert resolve_sandbox_failure({}, face_default="raise") == "raise"
    assert resolve_sandbox_failure({"failure": "RAISE"},
                                   face_default="fallback") == "raise"
    assert resolve_sandbox_failure({"failure": " fallback "},
                                   face_default="raise") == "fallback"
    try:
        resolve_sandbox_failure({"failure": "ignore"}, face_default="raise")
        assert False, "非法值应报错"
    except ValueError as exc:
        assert "[sandbox].failure" in str(exc)

    # build_sandbox：raise 原样上抛；fallback → None + 告警
    fake = _Raising()
    real = sandbox_mod.create_sandbox
    msgs: list[str] = []
    try:
        sandbox_mod.create_sandbox = fake
        try:
            build_sandbox(mode="docker", work_dir=".", max_capability_level="write",
                          failure="raise", warn=msgs.append)
            assert False, "raise 策略应上抛"
        except ValueError as exc:
            assert "模拟沙箱不可用" in str(exc)
        got = build_sandbox(mode="docker", work_dir=".",
                            max_capability_level="write", failure="fallback",
                            warn=msgs.append)
        assert got is None and msgs and "shell 直连" in msgs[0], msgs
    finally:
        sandbox_mod.create_sandbox = real
    print("✅ sandbox 策略（默认按面 / 显式覆盖 / 非法报错 / 降级必告警）")


def test_cli_registration_face():
    """CLI 注册面：默认降级可继续（warn）；显式 raise → 失败。"""
    from deeparche.product.orch.app import _make_register_builtin_tools

    fake = _Raising()
    real = sandbox_mod.create_sandbox
    try:
        sandbox_mod.create_sandbox = fake
        # 默认（未配置）→ fallback：注册继续 + 告警
        # （F3 2026-10-13：工厂返回**二元组** `(register_tools, assemble_child_tools)`）
        emitted: list[str] = []
        wd = tempfile.mkdtemp(prefix="cli_reg_face_")   # 显式工作区（不锚 cwd）
        make, assemble_child = _make_register_builtin_tools(
            {"sandbox": {"mode": "docker"}},
            SimpleNamespace(sandbox=None, work_dir=wd),
            {"paths": []}, frozenset(), {"ctx": None},
            emit=lambda text, level="info": emitted.append(f"[{level}] {text}"))
        reg = ToolRegistry()
        make(reg)
        assert "shell_execute" in reg.names, "降级后仍应注册直连 shell"
        assert any("[warn]" in m and "沙箱不可用" in m for m in emitted), emitted

        # F3：CLI 面的**子实例装配回调**必须真的按子实例绑定（不是"结构就位"）
        from deeparche.core.context import ContextManager
        from deeparche.product.orch import paths as _paths
        from deeparche.product.tools._state import session_state_dir
        child_reg = ToolRegistry()
        make(child_reg)                                  # 平台侧会先拷入父视图全量
        assemble_child(child_reg, session_id="sub-x1",
                       context=ContextManager(system_message="子"))
        _todo_out = child_reg.get("todo").fn("add", description="子任务")
        assert "已添加任务" in _todo_out, _todo_out
        # 任务 ID 与中文括号之间有一个空格（token 两侧可双击）
        assert _todo_out.startswith("已添加任务: todo-"), _todo_out
        assert _todo_out.endswith(" （子任务）"), _todo_out
        child_state = (session_state_dir(Path(wd) / _paths.SESSIONS_DIR, "sub-x1")
                       / "todo.json")
        assert child_state.is_file(), f"子实例装配未按子会话绑定：{child_state}"
        assert not (Path(wd) / _paths.SESSIONS_DIR / "None" / ".state").exists()
        assert not (Path(wd) / _paths.SESSIONS_DIR / "None.state").exists()

        # 显式 raise → 注册回调抛出
        make2, _ = _make_register_builtin_tools(
            {"sandbox": {"mode": "docker", "failure": "raise"}},
            SimpleNamespace(sandbox=None, work_dir=wd), {"paths": []}, frozenset(),
            {"ctx": None}, emit=lambda text, level="info": None)
        try:
            make2(ToolRegistry())
            assert False, "failure=raise 时注册应失败"
        except ValueError as exc:
            assert "模拟沙箱不可用" in str(exc)
    finally:
        sandbox_mod.create_sandbox = real
    print("✅ CLI 面（默认 warn+直连继续 / 显式 raise 失败）")


def _write_min_toml(work: Path, extra: str = "") -> None:
    write_config(work, "deeparche.toml",
        _MOCK_TOML + extra, encoding="utf-8")


def test_runtime_face_default_raise():
    """Runtime 面：默认 fail fast；显式 fallback → 构造成功 + warnings。"""
    from deeparche.product.api.runtime import ProductRuntime

    fake = _Raising()
    real = sandbox_mod.create_sandbox
    old_key = os.environ.get("HD_MOCK_KEY")
    os.environ["HD_MOCK_KEY"] = "dummy"
    try:
        sandbox_mod.create_sandbox = fake
        work = Path(tempfile.mkdtemp(prefix="hd_rt_"))
        _write_min_toml(work)
        try:
            ProductRuntime(work_dir=str(work), load_env=False)
            assert False, "默认应 fail fast（沙箱创建失败上抛）"
        except ValueError as exc:
            assert "模拟沙箱不可用" in str(exc)

        work2 = Path(tempfile.mkdtemp(prefix="hd_rt2_"))
        _write_min_toml(work2, '\n[sandbox]\nmode = "docker"\nfailure = "fallback"\n')
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            rt = ProductRuntime(work_dir=str(work2), load_env=False)
        assert rt.sandbox is None, "fallback 应降级为直连"
        assert any("沙箱不可用" in str(w.message) for w in caught), \
            [str(w.message) for w in caught]
        rt.close()
    finally:
        sandbox_mod.create_sandbox = real
        if old_key is None:
            os.environ.pop("HD_MOCK_KEY", None)
        else:
            os.environ["HD_MOCK_KEY"] = old_key
    print("✅ Runtime 面（默认 raise；显式 fallback → None + warnings）")


def _fallback_cfg(work: str, fallback: list | None, *, bad: str = ""):
    """装配配置：真实 ProviderSpec（主 + 备）——可注入 fallback 配置。"""
    import test_assembly
    from deeparche.orch.providers import ProviderSpec

    cfg = test_assembly.make_config(work)
    primary = ProviderSpec(id="primary", name="主", base_url="https://p.invalid/v1",
                           api_key="${HD_PRIMARY_KEY}", protocol="compatible",
                           default_model="mp")
    backup = ProviderSpec(id="backup", name="备", base_url="https://b.invalid/v1",
                          api_key="${HD_BACKUP_KEY}", protocol="compatible",
                          default_model="mb")
    cfg.active_spec = primary
    cfg.providers = {"primary": primary, "backup": backup}
    cfg.start_model = "mp"
    agent: dict = {}
    if fallback is not None:
        agent["fallback_providers"] = fallback
    cfg.toml_config = dict(cfg.toml_config or {}, agent=agent)
    if bad:
        cfg.toml_config = dict(cfg.toml_config, agent={"fallback_providers": bad})
    return cfg


def test_fallback_chain_assembly():
    """fallback 链：默认不启用；显式单点注入；非法 fail-visible。"""
    from deeparche.llm.fallback import FallbackLLM
    from deeparche.product.orch.assembly import assemble_session

    os.environ["HD_PRIMARY_KEY"] = "k1"
    os.environ["HD_BACKUP_KEY"] = "k2"
    work = tempfile.mkdtemp(prefix="hd_fb_")

    # ① 默认：原路径（LLMClient——非链）
    r0 = assemble_session(_fallback_cfg(work, None))
    assert not isinstance(r0.components.llm, FallbackLLM), "默认不应启用链"
    assert r0.components.loop.llm is r0.components.llm

    # ② 显式：链（主 + 备；连接按 spec；代际参数全链同参）
    r1 = assemble_session(_fallback_cfg(work, ["backup"]))
    chain = r1.components.llm
    assert isinstance(chain, FallbackLLM)
    assert len(chain.providers) == 2
    assert chain.providers[0].adapter.base_url.rstrip("/") == "https://p.invalid/v1"
    assert chain.providers[1].adapter.base_url.rstrip("/") == "https://b.invalid/v1"
    assert chain.providers[0].adapter.model == "mp"
    assert chain.providers[1].adapter.model == "mb", "备模型 = default_model"
    assert r1.components.loop.llm is chain

    # ③ 非法：未知 id / 重复 / 含主 / 非列表——fail-visible
    for bad, kw in ((None, {"bad": ["ghost"]}), (None, {"bad": ["backup", "backup"]}),
                    (None, {"bad": ["primary"]}), (None, {"bad": "backup"})):
        try:
            assemble_session(_fallback_cfg(work, None, **kw))
            assert False, f"非法配置应报错: {kw}"
        except ValueError:
            pass

    # ④ rebuild_llm 切换链主连接（避免 /provider 静默无效）
    from deeparche.llm.adapter import ThinkingConfig
    from deeparche.orch.providers import ProviderSpec, rebuild_llm
    target = ProviderSpec(id="backup", name="备", base_url="https://c.invalid/v1",
                          api_key="${HD_BACKUP_KEY}", protocol="compatible")
    rebuild_llm(r1.components, target, "mc",
                thinking=ThinkingConfig(enabled=True, effort="high"),
                max_output_tokens=None)
    assert chain.providers[0].adapter.base_url.rstrip("/") == "https://c.invalid/v1"
    assert r1.components.adapter is chain.providers[0].adapter
    print("✅ fallback 链（默认原路径 / 显式注入 / 非法报错 / 切换链主）")



def test_model_switch_rebuilds_chain():
    """S1（2026-09-19）：/model 与 /provider 经 rebuild_llm **整链重建**。

    - 链身份不变（就地重建——loop/压缩器/子代理的引用安全）
    - 主连接 = 目标 spec/model；备连接按各自 default_model 重建
    - 切到备供应商 → 去重（不出现 [p, p] 死链；_active 复位）
    - 未配置链：单客户端路径行为不变
    """
    from deeparche.llm.adapter import ThinkingConfig
    from deeparche.llm.fallback import FallbackLLM
    from deeparche.orch.providers import rebuild_llm
    from deeparche.product.orch.assembly import assemble_session

    os.environ["HD_PRIMARY_KEY"] = "k1"
    os.environ["HD_BACKUP_KEY"] = "k2"
    work = tempfile.mkdtemp(prefix="hd_s1_")
    cfg = _fallback_cfg(work, ["backup"])
    primary, backup = cfg.active_spec, cfg.providers["backup"]
    r = assemble_session(cfg)
    chain = r.components.llm
    assert isinstance(chain, FallbackLLM)
    assert r.components.loop.llm is chain

    # ① /model（同供应商换模型）：主更新；链身份/备模型不变
    rebuild_llm(r.components, primary, "mp2",
                thinking=ThinkingConfig(enabled=True, effort="high"),
                max_output_tokens=None)
    assert r.components.llm is chain, "整链重建应就地（身份保持）"
    assert r.components.loop.llm is chain
    assert chain.providers[0].adapter.model == "mp2"
    assert chain.providers[1].adapter.model == "mb", "备按自身 default_model"
    assert chain.primary_id == "primary"
    assert [s.id for s in chain.fallback_specs] == ["backup"]
    assert r.components.adapter is chain.providers[0].adapter

    # ② /provider 切到备供应商 → 去重（不再 [p, p]）
    rebuild_llm(r.components, backup, "mb2",
                thinking=ThinkingConfig(enabled=True, effort="high"),
                max_output_tokens=None)
    assert chain.providers[0].adapter.base_url.rstrip("/") == "https://b.invalid/v1"
    assert chain.providers[0].adapter.model == "mb2"
    assert len(chain.providers) == 1, "切到备后不应保留自身副本（死链）"
    assert chain.fallback_specs == [] and chain.primary_id == "backup"

    # ③ 未配置链：单客户端路径不变
    r0 = assemble_session(_fallback_cfg(work, None))
    assert not isinstance(r0.components.llm, FallbackLLM)
    rebuild_llm(r0.components, primary, "mp3",
                thinking=ThinkingConfig(enabled=True, effort="high"),
                max_output_tokens=None)
    assert r0.components.llm.adapter.model == "mp3"
    print("✅ S1 /model×fallback（整链重建/身份保持/去重/默认路径不变）")


def _tool_closure(tool, name):
    """读取工具闭包自由变量（断言 runner 闭包确实跟随新沙箱）。"""
    fn = tool.fn
    for var, cell in zip(fn.__code__.co_freevars, fn.__closure__ or ()):
        if var == name:
            return cell.cell_contents
    raise AssertionError(f"工具 {getattr(tool, 'name', '')!r} 未捕获 {name!r}")


def test_cli_sandbox_mode_tool_view_follow():
    """OUT-000240 D：`/sandbox mode` 后 master 与当前工具视图都换成新 runner。

    历史缺陷：`_rebuild_sandbox` 只重注册 master；`loop.tools` /
    `command_ctx.tools` 是 `agent_tools_view` 克隆 ⇒ 显示已切换，真实 shell
    仍走旧 runner。
    """
    from deeparche.product.orch.agents import agent_tools_view
    from deeparche.product.orch.app import _make_register_builtin_tools

    wd = tempfile.mkdtemp(prefix="cli_sandbox_view_")
    preset = SimpleNamespace(name="code", tool_policy=None)

    class _Loop:
        tools = None

    loop = _Loop()
    cmd_ctx = SimpleNamespace(start_preset=preset, tools=None, loop=loop,
                              current_session_id=None)
    ctx_ref = {"ctx": None, "command_ctx": cmd_ctx}
    make, _ = _make_register_builtin_tools(
        {"sandbox": {"mode": "passthrough"}},
        SimpleNamespace(sandbox=None, work_dir=wd),
        {"paths": []}, frozenset(), ctx_ref,
        emit=lambda text, level="info": None)
    reg = ToolRegistry()
    make(reg)

    old_view = agent_tools_view(reg, preset)
    cmd_ctx.tools = old_view
    loop.tools = old_view
    out = ctx_ref["rebuild_sandbox"]("subprocess")
    assert out.get("ok") is True and out.get("runner") == "SubprocessSandbox", out
    assert cmd_ctx.tools is loop.tools, \
        "loop.tools / command_ctx.tools 必须同源（同一视图对象）"
    assert cmd_ctx.tools is not old_view, "必须从 master 重建新视图（不得沿用旧克隆）"
    assert out["view"] is cmd_ctx.tools, \
        "OUT-000241：hook 必须把新视图交回命令层（result.view）"
    view_sandbox = _tool_closure(cmd_ctx.tools.get("shell_execute"), "sandbox")
    master_sandbox = _tool_closure(reg.get("shell_execute"), "sandbox")
    assert view_sandbox is ctx_ref["sandbox_runner"], \
        "当前视图的 shell_execute 未捕获新 runner"
    assert master_sandbox is view_sandbox, \
        "master 与视图的 shell_execute 必须指向同一新 runner"
    # 真实执行（不只闭包身份）：新视图的 shell 真跑，输出可见
    output = cmd_ctx.tools.get("shell_execute").fn("echo sandbox-switch-ok")
    assert "sandbox-switch-ok" in str(output), output
    print("✅ OUT-000240 D：/sandbox mode 后 master/view 工具都走新 runner（真实执行）")


def test_cli_sandbox_view_failure_does_not_publish():
    """OUT-000241：CLI 视图重建失败 ⇒ 不发布 ctx_ref 新 mode/runner/source。"""
    from deeparche.product.orch import agents as agents_mod
    from deeparche.product.orch.app import _make_register_builtin_tools

    wd = tempfile.mkdtemp(prefix="cli_sandbox_view_fail_")
    preset = SimpleNamespace(name="code", tool_policy=None)

    class _Loop:
        tools = "old-loop-tools"

    loop = _Loop()
    cmd_ctx = SimpleNamespace(start_preset=preset, tools="old-view", loop=loop,
                              current_session_id=None)
    ctx_ref = {"ctx": None, "command_ctx": cmd_ctx}
    make, _ = _make_register_builtin_tools(
        {"sandbox": {"mode": "passthrough"}},
        SimpleNamespace(sandbox=None, work_dir=wd),
        {"paths": []}, frozenset(), ctx_ref,
        emit=lambda text, level="info": None)
    reg = ToolRegistry()
    make(reg)

    old = (ctx_ref["sandbox_mode"], ctx_ref["sandbox_runner"],
           ctx_ref["sandbox_source"])
    old_shell = reg.get("shell_execute")
    assert old_shell is not None, "测试前置：master 应有 shell_execute"
    orig = agents_mod.agent_tools_view

    def _boom(*args, **kwargs):
        raise RuntimeError("view boom")

    agents_mod.agent_tools_view = _boom
    try:
        try:
            ctx_ref["rebuild_sandbox"]("subprocess")
        except RuntimeError as exc:
            assert "view boom" in str(exc)
        else:
            raise AssertionError("视图重建失败必须上抛")
    finally:
        agents_mod.agent_tools_view = orig
    assert (ctx_ref["sandbox_mode"], ctx_ref["sandbox_runner"],
            ctx_ref["sandbox_source"]) == old, "失败后不得发布新沙箱状态"
    assert cmd_ctx.tools == "old-view", "失败后不得发布新视图"
    assert loop.tools == "old-loop-tools", "失败后不得发布 loop 新视图"
    assert reg.get("shell_execute") is old_shell, \
        "视图失败后 master 必须恢复旧 shell 闭包（不得残留新 runner）"
    print("✅ OUT-000242：CLI 视图失败 ⇒ master 恢复旧闭包 + 不发布状态")


if __name__ == "__main__":
    tests = [
        test_sandbox_failure_policy,
        test_cli_registration_face,
        test_runtime_face_default_raise,
        test_fallback_chain_assembly,
        test_model_switch_rebuilds_chain,
        test_cli_sandbox_mode_tool_view_follow,
        test_cli_sandbox_view_failure_does_not_publish,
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
        print(f"\n批 A 产品硬化测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\n批 A 产品硬化测试全部通过 ✅（{len(tests)} 项）")
