"""智能体预设（Agent Preset）测试——发现/加载/解析/注入三态/内置 Builder。

覆盖：
1. discover_presets / load_preset（agent.toml + system.md；非法目录跳过）
2. 模式解析（仅 primary/all；subagent/未知 fail-visible）
3. identity 固定 system（旧 prompt_mode 设计不存在）
4. wrap/unwrap（标记段切分——稳定层不受污染）
5. 内置 builder（mode=all / 无 tools.policy / 指向真源）
6. preset_to_subagent_config（mode 过滤）
7. /agent-new 删除（零兼容；生成/写盘路径无残留）
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.product.orch.agents import (
    TOOLS_DESCRIPTION,
    AgentCatalog,
    AgentPreset,
    agent_options,
    discover_agent_options,
    discover_presets,
    load_preset,
    preset_to_subagent_config,
    unwrap_agent_prompt,
    wrap_agent_prompt,
)


def _make_preset_dir(parent: Path, name: str, toml_text: str, system_md: str = "") -> Path:
    """构建预设目录（parent/name/{agent.toml, system.md}）。"""
    d = parent / name
    d.mkdir(parents=True)
    (d / "agent.toml").write_text(toml_text, encoding="utf-8")
    if system_md:
        (d / "system.md").write_text(system_md, encoding="utf-8")
    return d


def test_discover_anchored_and_extra():
    """发现锚定+声明（2026-08-16 明确化）：裸目录不扫 / 锚定扫 / 声明追加。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 裸目录 cwd/agents：默认不扫（用户主动配置才扫）
        bare = root / "agents" / "bare"
        bare.mkdir(parents=True)
        (bare / "agent.toml").write_text(
            '[agent]\ndescription = "裸目录"\nmode = "all"\n', encoding="utf-8")
        # 锚定 cwd/.deeparche/agents：默认扫
        anchored = root / ".deeparche" / "agents" / "anchored"
        anchored.mkdir(parents=True)
        (anchored / "agent.toml").write_text(
            '[agent]\ndescription = "锚定"\nmode = "all"\n', encoding="utf-8")
        # 声明目录：extra 追加（相对 work_dir 解析）
        declared = root / "custom" / "declared"
        declared.mkdir(parents=True)
        (declared / "agent.toml").write_text(
            '[agent]\ndescription = "声明"\nmode = "all"\n', encoding="utf-8")

        presets = discover_presets(str(root))
        assert "bare" not in presets, "cwd/agents 裸目录默认不扫"
        assert "anchored" in presets, "cwd/.deeparche/agents 锚定应扫"
        assert "declared" not in presets, "未声明不扫"
        presets2 = discover_presets(str(root), extra_dirs=["custom"])
        assert "declared" in presets2, "extra_dirs 声明应追加"
    print("✅ 发现锚定+声明（裸目录不扫 / 锚定扫 / 声明追加）")


def test_discover_replace_omits_default_anchors():
    """OUT-000311：replace 只扫显式目录，不追加 project/user/builtin 锚定。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        anchored = root / ".deeparche" / "agents" / "anchored_only"
        anchored.mkdir(parents=True)
        (anchored / "agent.toml").write_text(
            '[agent]\ndescription = "锚定"\nmode = "all"\n', encoding="utf-8")
        declared = root / "custom" / "declared_only"
        declared.mkdir(parents=True)
        (declared / "agent.toml").write_text(
            '[agent]\ndescription = "声明"\nmode = "all"\n', encoding="utf-8")

        # extend（默认）：project 锚定 + 声明
        extended = discover_presets(
            str(root), extra_dirs=["custom"], include_defaults=True)
        assert "anchored_only" in extended
        assert "declared_only" in extended

        # replace：只声明目录；project 锚定不出现
        replaced = discover_presets(
            str(root), extra_dirs=["custom"], include_defaults=False)
        assert "declared_only" in replaced
        assert "anchored_only" not in replaced
        assert set(replaced) == {"declared_only"}, sorted(replaced)

        # replace + []：空集合（不加载任何默认锚定）
        assert discover_presets(
            str(root), extra_dirs=[], include_defaults=False) == {}
    print("✅ agents replace 只扫显式目录；extend 保持锚定")


def test_discover_agent_options_default_extend_live():
    """live helper：默认锚定 / [agents].directories extend / 每次重扫目录。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        anchor = root / ".deeparche" / "agents"
        _make_preset_dir(anchor, "live_anchor",
                         '[agent]\ndescription = "锚定 live"\nmode = "all"\n')
        _make_preset_dir(root / "extra", "live_extra",
                         '[agent]\ndescription = "声明 live"\nmode = "all"\n')

        default_names = [n for n, _ in discover_agent_options(str(root))]
        assert "live_anchor" in default_names, default_names
        assert "live_extra" not in default_names, \
            "未声明目录不得进入候选（扫描根 = 默认锚定 + 显式配置）"

        extend_cfg = {"agents": {"directories": ["extra"]}}
        opts = discover_agent_options(str(root), extend_cfg)
        names = [n for n, _ in opts]
        assert "live_anchor" in names and "live_extra" in names, names
        assert dict(opts)["live_extra"] == "声明 live", opts

        # 每次调用重新发现：新增/删除立即反映（无缓存）
        _make_preset_dir(root / "extra", "live_added",
                         '[agent]\ndescription = "新增"\nmode = "all"\n')
        assert "live_added" in [
            n for n, _ in discover_agent_options(str(root), extend_cfg)]
        import shutil
        shutil.rmtree(anchor / "live_anchor")
        assert "live_anchor" not in [
            n for n, _ in discover_agent_options(str(root), extend_cfg)]
    print("✅ discover_agent_options：默认锚定 + extend 声明 + 每次重扫（live）")


def test_discover_agent_options_replace_omits_default_anchors():
    """replace 模式只扫显式目录：默认锚定/内置一律不追加。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _make_preset_dir(root / ".deeparche" / "agents", "live_default_anchor",
                         '[agent]\ndescription = "默认"\nmode = "all"\n')
        _make_preset_dir(root / "only", "live_replace_only",
                         '[agent]\ndescription = "仅声明"\nmode = "all"\n')
        cfg = {"agents": {
            "directories": ["only"],
            "directories_mode": "replace",
        }}
        opts = discover_agent_options(str(root), cfg)
        assert [n for n, _ in opts] == ["live_replace_only"], opts
    print("✅ discover_agent_options：replace 只扫显式目录（默认锚点不追加）")


def test_discover_agent_options_dedup_and_no_code_synthesis():
    """候选构造仍走 agent_options 单源：同名去重、不合成 code。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _make_preset_dir(root / "extra", "live_dup",
                         '[agent]\ndescription = "先声明"\nmode = "all"\n')
        _make_preset_dir(root / "extra2", "live_dup",
                         '[agent]\ndescription = "后声明"\nmode = "all"\n')
        cfg = {"agents": {"directories": ["extra", "extra", "extra2"]}}
        opts = discover_agent_options(str(root), cfg)
        names = [n for n, _ in opts]
        assert names.count("live_dup") == 1, names
        assert dict(opts)["live_dup"] == "先声明", opts

        replace_cfg = {"agents": {
            "directories": ["extra"],
            "directories_mode": "replace",
        }}
        names_r = [n for n, _ in discover_agent_options(str(root), replace_cfg)]
        assert "code" not in names_r, \
            f"settings 路径不得合成 code: {names_r}"
        assert "code" in [
            n for n, _ in discover_agent_options(str(root))], \
            "默认锚定应包含内置 code（与手工 agent_options 语义一致）"
    print("✅ discover_agent_options：同名去重 / replace 无 code 合成")


def test_discover_agent_options_does_not_touch_catalog():
    """helper 是纯发现：不 refresh AgentCatalog、不写盘；快照与 live 可分歧。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        anchor = root / ".deeparche" / "agents"
        _make_preset_dir(anchor, "live_snap_before",
                         '[agent]\ndescription = "快照前"\nmode = "all"\n')
        catalog = AgentCatalog.discover(str(root))
        snapshot_before = catalog.snapshot
        before_names = set(catalog)
        assert "live_snap_before" in before_names

        _make_preset_dir(anchor, "live_snap_after",
                         '[agent]\ndescription = "快照后"\nmode = "all"\n')
        files_before_call = sorted(
            str(p.relative_to(root)) for p in root.rglob("*"))
        names = [n for n, _ in discover_agent_options(str(root))]
        files_after_call = sorted(
            str(p.relative_to(root)) for p in root.rglob("*"))

        assert "live_snap_after" in names, "live 发现应看到新增预设"
        assert "live_snap_after" not in catalog, \
            "helper 不得 refresh AgentCatalog 快照"
        assert catalog.snapshot is snapshot_before, "快照对象不得被替换"
        assert set(catalog) == before_names
        assert files_after_call == files_before_call, \
            f"helper 不得写盘: {set(files_after_call) - set(files_before_call)}"
    print("✅ discover_agent_options：不改 AgentCatalog 快照 / 不写盘")


def test_discover_agent_options_config_errors_visible():
    """非法 [agents] 配置沿用 ConfigComposeError（不吞成空候选）。"""
    from deeparche.product.orch.config_compose import ConfigComposeError

    with tempfile.TemporaryDirectory() as tmp:
        bad_configs = (
            {"agents": {"directories": "not-a-list"}},
            {"agents": {"directories": ["x"], "directories_mode": "weird"}},
            {"agents": {"inline": {}}},
            {"agents": "not-a-table"},
        )
        for cfg in bad_configs:
            try:
                discover_agent_options(tmp, cfg)
            except ConfigComposeError:
                pass
            else:
                raise AssertionError(f"非法 [agents] 配置必须 fail-visible: {cfg}")
    print("✅ discover_agent_options：非法 [agents] 配置 fail-visible（不吞）")


def test_agent_catalog_refresh_is_atomic_replacement():
    """AgentCatalog：refresh 整体替换快照；删除/改名后菜单一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        catalog = AgentCatalog.discover(str(root))
        assert catalog.resolve("catalog_probe") is None
        assert "code" in [n for n, _ in agent_options(catalog)], \
            "内置 code 仍应由 options 兜底"

        _make_preset_dir(
            root / ".deeparche" / "agents", "catalog_probe",
            '[agent]\ndescription = "catalog probe"\nmode = "all"\n')
        catalog.refresh()
        assert catalog.resolve("catalog_probe") is not None, \
            "refresh 后新增预设必须出现在同一 catalog"
        assert "catalog_probe" in [n for n, _ in agent_options(catalog)]

        # 改名（删除旧目录 + 新建）：旧名必须从快照消失，不留 update 合并残影
        import shutil
        shutil.rmtree(root / ".deeparche" / "agents" / "catalog_probe")
        _make_preset_dir(
            root / ".deeparche" / "agents", "catalog_renamed",
            '[agent]\ndescription = "renamed"\nmode = "all"\n')
        catalog.refresh()
        assert catalog.resolve("catalog_probe") is None
        assert catalog.resolve("catalog_renamed") is not None
        names = [n for n, _ in agent_options(catalog)]
        assert "catalog_renamed" in names and "catalog_probe" not in names

        # refresh 失败：旧快照保持（不半更新/不迁移）
        import deeparche.product.orch.agents as agents_mod
        old_discover = agents_mod.discover_presets

        def _boom(*args, **kwargs):
            raise RuntimeError("catalog discovery failed")

        agents_mod.discover_presets = _boom
        try:
            try:
                catalog.refresh()
                assert False, "refresh 应向上抛出"
            except RuntimeError as exc:
                assert "catalog discovery failed" in str(exc)
            assert catalog.resolve("catalog_renamed") is not None, \
                "refresh 失败必须保留旧快照"
        finally:
            agents_mod.discover_presets = old_discover
    print("✅ AgentCatalog refresh 原子替换（新增/删除/改名 + 失败保留旧快照）")


def test_discover_and_load():
    """发现与加载：agent.toml + system.md；非法/无 toml 目录跳过。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        anchor = root / ".deeparche" / "agents"  # 锚定目录（2026-08-16 语义）
        _make_preset_dir(anchor, "engineer",
                         '[agent]\nname = "engineer"\ndescription = "工程 Agent"\n'
                         'mode = "all"\nmax_turns = 50\n'
                         '[tools.policy]\nonly_tools = ["read", "write"]\n',
                         "你是工程 Agent。\n工作原则：先调查再判断。")
        (anchor / "bad").mkdir()  # 无 agent.toml —— 跳过
        (anchor / "broken").mkdir()
        (anchor / "broken" / "agent.toml").write_text("not [valid toml", encoding="utf-8")

        presets = discover_presets(str(root))
        assert "engineer" in presets, list(presets)
        assert "bad" not in presets and "broken" not in presets
        p = presets["engineer"]
        assert p.name == "engineer"
        assert p.description == "工程 Agent"
        assert p.mode == "all"
        assert p.tool_policy is not None
        assert p.tool_policy.only_tools == ("read", "write")
        # 2026-09-14 死字段收口：[safety] 整段无效——AgentPreset 不再有
        # default_level（此前"仅解析保留"= 死字段）
        assert not hasattr(p, "default_level"), "死字段应已删除"
        assert p.max_turns == 50
        assert "先调查再判断" in p.system_prompt
    print("✅ 预设发现与加载（含非法目录跳过）")


def test_agent_options_dedupes_code():
    """菜单候选：discovered code 优先、code-agent 保留、缺失 code 不 fallback。"""
    from types import SimpleNamespace

    opts = agent_options({
        "code": SimpleNamespace(description="编程 Agent 主提示词——test"),
        "code-agent": SimpleNamespace(description="自定义"),
    })
    assert [n for n, _ in opts] == ["code", "code-agent"], opts
    assert opts[0][1] == "编程 Agent 主提示词——test", opts
    assert len([n for n, _ in opts if n == "code"]) == 1, opts

    no_code = agent_options({
        "code-agent": SimpleNamespace(description="自定义"),
    })
    assert no_code == [("code-agent", "自定义")], \
        f"内置 code 缺失时不得合成菜单项: {no_code}"

    builtin = load_preset(code_dir / "deeparche" / "product" / "agents" / "code")
    assert builtin is not None
    builtin_opts = agent_options({"code": builtin})
    assert builtin_opts == [("code", builtin.description)], builtin_opts
    print("✅ agent_options：code 去重 / code-agent 保留 / 无 fallback / 当前描述")


def test_agent_menu_uses_shared_helper():
    """REPL 与 /agent 命令不得各自构造候选；来源单一（E4/E4b）。"""
    import inspect
    from deeparche.product.cli import repl
    from deeparche.product.orch.actions import agent as agent_actions

    repl_src = inspect.getsource(repl)
    action_src = inspect.getsource(agent_actions)
    # 命令面仍用 agent_options 单源；CLI 侧读 harness agents.options
    # （E4b：live 重扫公共面——不直连 discover_presets/agent_options 业务模块，
    # 也不再从 caps 快照取候选）。
    assert "agent_options(" in action_src, agent_actions.__name__
    assert "agent_options" in repl_src, repl.__name__
    assert "service.agents.options" in repl_src, \
        "CLI 补全必须走 harness agents.options（live 公共投影）"
    assert 'getattr(env, "toml_config", {})' in repl_src, \
        "CLI getter 必须透传当前会话 toml_config（[agents] 目录设置）"
    assert "discover_agent_options" not in repl_src, \
        "repl 不得自拼 discover（harness 单源）"
    assert "caps.agent_options" not in repl_src, \
        "CLI 补全不得退回 caps.agent_options 快照"
    assert "discover_presets" not in repl_src, "repl 不得直连预设扫描"
    for source in (repl_src, action_src):
        assert "code（内置默认）" not in source
        assert '["code", *' not in source, "不得前置合成 code"
    print("✅ REPL(harness live) / actions.agent 共用单源"
          "（无第二套 fallback / 无 code 前置）")


def test_agent_unmatched_list_matches_agent_options():
    """DEC-000107 D2：未命中提示 == agent_options 名字序；不合成 code。"""
    from types import SimpleNamespace

    from deeparche.product.orch.actions.agent import cmd_agent

    feedback: list[str] = []
    presets = {
        "alpha": SimpleNamespace(description="A"),
        "beta": SimpleNamespace(description="B"),
    }
    ctx = SimpleNamespace(
        agent_presets=presets,
        emit=lambda t, l="info": feedback.append(t),
    )
    result = cmd_agent(ctx, "missing")
    assert result.status == "user_error" and result.code == "not_found", result
    expected = [n for n, _ in agent_options(presets)]
    assert expected == ["alpha", "beta"], expected
    assert any(f"可用: {', '.join(expected)}" in t for t in feedback), feedback
    assert all("code" not in t for t in feedback), \
        f"catalog 无 code 时不得合成 code: {feedback}"

    with_code = {"code": SimpleNamespace(description="C"), **presets}
    feedback.clear()
    ctx.agent_presets = with_code
    cmd_agent(ctx, "missing")
    expected = [n for n, _ in agent_options(with_code)]
    assert expected == ["code", "alpha", "beta"], expected
    assert any(f"可用: {', '.join(expected)}" in t for t in feedback), feedback
    print("✅ /agent 未命中列表 == agent_options（不合成 code）")


def test_default_start_agent_is_code():
    """code 仍是内置默认 agent：装配配置默认启动名不变（公共类型契约）。"""
    import dataclasses

    from deeparche.product.orch.assembly import AssemblyConfig

    default = next(
        f.default for f in dataclasses.fields(AssemblyConfig)
        if f.name == "start_preset_name")
    assert default == "code", default
    print("✅ 默认启动仍为 code（装配默认启动名不变）")


def test_mode_validation():
    """D16：mode 仅 primary|all；非法值（含 subagent）fail-visible 并跳过。"""
    import contextlib
    import io

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, mode in (("weird", "whatever"), ("legacy", "subagent")):
            d = root / ".deeparche" / "agents" / name
            d.mkdir(parents=True)
            p = d / "agent.toml"
            p.write_text(f'[agent]\nname = "{name}"\nmode = "{mode}"\n',
                         encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                assert load_preset(d) is None, f"mode={mode!r} 应 fail-visible"
            assert "mode" in err.getvalue(), err.getvalue()
        presets = discover_presets(str(root))
        assert "weird" not in presets and "legacy" not in presets, presets
    print("✅ mode 校验 fail-visible（仅 primary|all）")


def test_identity_transition_matrix():
    """0.46：identity 永远 system 原位；不再有 user 锚点/双身份。"""
    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.product.orch.agents import apply_identity_transition

    class _Session:
        def __init__(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()
            self.checkpoint = {}

        def _bind_system_spec(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()

    class _Loop:
        def __init__(self, ctx):
            self.context = ctx

        def bind_context(self, ctx):
            self.context = ctx

    class _Preset:
        name = "matrix"
        description = "矩阵测试"
        path = None

    spec = SystemPromptSpec.from_sections({
        "identity": wrap_agent_prompt("A 提示词"),
        "environment": "Environment:\n- OS: X",
    })
    ctx = ContextManager("", spec=spec)
    session = _Session(spec)
    loop = _Loop(ctx)

    apply_identity_transition(loop, ctx, session, _Preset(), "B 提示词")
    assert "B 提示词" in ctx.system_message
    assert "A 提示词" not in ctx.system_message
    assert (ctx.system_message.index("B 提示词")
            < ctx.system_message.index("Environment:"))
    assert not [p for p in ctx.list_persistent() if "agent-prompt" in p["text"]]
    assert session.system_message == ctx.system_message
    print("✅ identity 位置（system 原位；无 user 锚点）")


def test_tools_description_names_exist():
    """R5：TOOLS_DESCRIPTION 提到的工具名必须在实际 registry 中存在。"""
    import re
    import tempfile

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.registry import register_product_tools

    names = set(re.findall(r"\b[a-z]+_[a-z_]+\b", TOOLS_DESCRIPTION))
    names.discard("background_task")          # 占位符，不是工具
    for name in ("read", "write", "edit", "grep", "glob"):
        assert re.search(rf"\b{name}\b", TOOLS_DESCRIPTION), \
            f"TOOLS_DESCRIPTION 缺裸动作名: {name}"
        names.add(name)
    for legacy in ("file_read", "file_write", "file_edit",
                   "file_grep", "file_glob"):
        assert legacy not in TOOLS_DESCRIPTION, legacy
    work = tempfile.mkdtemp(prefix="tools_desc_")
    reg = ToolRegistry()
    register_product_tools(reg, work)
    missing = names - set(reg.names)
    assert not missing, f"TOOLS_DESCRIPTION 提到未注册工具: {sorted(missing)}"
    print("✅ 工具使用指引中的工具名均在 registry（五裸名；无旧名）")


def test_system_spec_order_and_omit():
    """0.45.8：order 可子集/可省略；默认 byte-equal；save/resume 保持。"""
    import tempfile

    from deeparche.core.context import (
        DEFAULT_SECTION_ORDER,
        ContextManager,
        SystemPromptSpec,
    )
    from deeparche.orch.session import Session

    sections = {
        "identity": "ID", "environment": "ENV", "shell_notes": "SH",
        "recommended_tools": "RT", "tool_guidance": "TG",
    }
    default = SystemPromptSpec.from_sections(sections)
    explicit = SystemPromptSpec.from_sections(
        sections, order=DEFAULT_SECTION_ORDER)
    assert default.render() == explicit.render()
    assert default.render() == "ID\n\nENV\n\nSH\n\nRT\n\nTG"

    custom = SystemPromptSpec.from_sections(
        sections, order=("environment", "identity"))
    assert custom.render() == "ENV\n\nID"

    omit = SystemPromptSpec.from_sections(
        sections, order=("identity", "environment"))
    assert "SH" not in omit.render() and "TG" not in omit.render()

    restored = SystemPromptSpec.from_dict(custom.to_dict())
    assert restored is not None
    assert restored.order == ("environment", "identity")
    assert restored.render() == custom.render()
    bad = custom.to_dict()
    bad.pop("order")
    assert SystemPromptSpec.from_dict(bad) is None       # fail closed

    work = tempfile.mkdtemp(prefix="spec_order_")
    s = Session.create("default", work, sections=sections,
                       order=("environment", "identity"))
    assert s.system_spec.order == ("environment", "identity")
    assert s.system_message == "ENV\n\nID"

    from deeparche.product.orch.agents import apply_identity_transition

    class _S:
        def __init__(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()

        def _bind_system_spec(self, spec):
            self.system_spec = spec
            self.system_message = spec.render()

    class _L:
        def __init__(self, ctx):
            self.context = ctx

        def bind_context(self, ctx):
            self.context = ctx

    class _P:
        name = "p"
        description = ""
        path = None

    no_identity = SystemPromptSpec.from_sections(
        sections, order=("environment",))
    ctx2 = ContextManager("", spec=no_identity)
    try:
        apply_identity_transition(
            _L(ctx2), ctx2, _S(no_identity), _P(), "ID")
    except ValueError as exc:
        assert "identity" in str(exc), exc
    else:
        raise AssertionError("system 模式缺 identity 必须拒绝")

    # 初始装配（Session.create，system 模式）缺 identity ⇒ 立即拒绝
    try:
        Session.create("default", work, sections=sections,
                       order=("environment",),
                       )
    except ValueError as exc:
        assert "identity" in str(exc), exc
    else:
        raise AssertionError("初始 system 模式缺 identity 必须拒绝")
    print("✅ order 子集/省略/默认 byte-equal/save-resume/配置/初始与切换 identity 校验")


def test_wrap_unwrap():
    """标记包裹/切分：稳定层不受污染；无标记原样返回。"""
    stable = "框架提示词\n环境信息"
    prompt = "你是工程师。\n约束：先验证。"
    wrapped = wrap_agent_prompt(prompt)
    assert "<!-- agent-prompt" in wrapped
    s2, p2 = unwrap_agent_prompt(f"{stable}\n\n{wrapped}")
    assert p2 == prompt, p2
    assert s2 == stable, s2
    # 无标记
    s3, p3 = unwrap_agent_prompt(stable)
    assert s3 == stable and p3 == ""
    print("✅ 倾向标记包裹/切分（稳定层零污染）")


def test_builder_preset_contract():
    """内置 builder：mode=all；无 agent 级 tools.policy；system.md 指向真源。"""
    builder_dir = code_dir / "deeparche" / "product" / "agents" / "builder"
    preset = load_preset(builder_dir)
    assert preset is not None, "内置 builder 预设应可加载"
    assert preset.name == "builder"
    assert preset.mode == "all", preset.mode
    assert preset.tool_policy is None, "builder 不声明 agent 级 [tools.policy]"
    prompt = preset.system_prompt
    for needle in ("config_info", "`read`", "examples/config",
                   "tools_audit", "repo_map"):
        assert needle in prompt, (needle, prompt[:200])
    for legacy in ("file_read", "file_write", "file_edit",
                   "file_grep", "file_glob"):
        assert legacy not in prompt, legacy
    # 不复制 schema/默认值/示例全文：不出现配置节/策略键示例
    for forbidden in ("[tools.policy]", "only_tools", "[agent]",
                      "execution_mode"):
        assert forbidden not in prompt, forbidden
    with tempfile.TemporaryDirectory() as tmp:
        presets = discover_presets(tmp)
        assert "builder" in presets, sorted(presets)
        assert presets["builder"].mode == "all"
        assert presets["builder"].tool_policy is None
    print("✅ 内置 builder（mode=all / 无 tools.policy / 指向真源 / 可发现）")


def test_preset_to_subagent_config():
    """D16：仅 mode="all" 可作子代理；primary/非法值 → None。"""
    from deeparche.product.tools.policy import PolicySpec

    _pol = PolicySpec(only_tools=("read",))
    all_cfg = preset_to_subagent_config(AgentPreset(
        name="a", mode="all", tool_policy=_pol))
    assert all_cfg is not None and all_cfg.tool_policy is _pol
    assert preset_to_subagent_config(AgentPreset(name="p", mode="primary")) is None
    assert preset_to_subagent_config(
        AgentPreset(name="s", mode="subagent")) is None, \
        "mode=subagent 已退役，不得再转为子代理配置"
    print("✅ 预设 → 子代理配置（仅 all；primary/subagent → None）")


def test_user_level_presets():
    """用户级全局智能体（2026-08-16）：~/.deeparche/agents/ 任意项目可发现。

    背景：用户级"配置文件目录形式"的智能体（如 code-agent）需全局可用——
    发现机制追加用户级候选（远端最后——项目级同名预设仍优先覆盖）。
    """
    import os

    saved_home = os.environ.get("HOME", "")
    saved_profile = os.environ.get("USERPROFILE", "")
    try:
        with tempfile.TemporaryDirectory() as fake_home:
            # 跨平台（Windows 读 USERPROFILE / POSIX 读 HOME）
            os.environ["USERPROFILE"] = fake_home
            os.environ["HOME"] = fake_home
            _make_preset_dir(Path(fake_home) / ".deeparche" / "agents", "code-agent",
                             '[agent]\ndescription = "全局编程智能体"\nmode = "primary"',
                             "你是全局编程智能体。")
            with tempfile.TemporaryDirectory() as other_cwd:
                presets = discover_presets(other_cwd)
            assert "code-agent" in presets, list(presets)
            p = presets["code-agent"]
            assert p.mode == "primary", p.mode
            assert p.description == "全局编程智能体", p.description
            assert p.system_prompt == "你是全局编程智能体。"
            # 项目级同名预设优先（近目录覆盖用户级——配置三层同语义）
            with tempfile.TemporaryDirectory() as proj:
                _make_preset_dir(Path(proj) / ".deeparche" / "agents", "code-agent",
                                 '[agent]\ndescription = "项目级覆盖"\nmode = "primary"',
                                 "项目级 system")
                presets2 = discover_presets(proj)
            assert presets2["code-agent"].description == "项目级覆盖", \
                "项目级应优先于用户级"
    finally:
        if saved_home:
            os.environ["HOME"] = saved_home
        else:
            os.environ.pop("HOME", None)
        if saved_profile:
            os.environ["USERPROFILE"] = saved_profile
        else:
            os.environ.pop("USERPROFILE", None)
    print("✅ 用户级全局智能体（~/.deeparche/agents/ 任意项目可发现 + 项目级优先）")


def test_no_read_only_primitive():
    """智能体级 read_only 原语已移除（2026-08-25——能力管理走 tools 管理器）。

    背景：read_only=true 是 2026-08-24 的粗粒度视图原语（按工具性质一刀切
    过滤——plan 智能体连计划文件都写不了——设计缺陷）——用户定稿移除——
    能力管理统一走 [tools.policy]（工具级 only/exclude）+ 智能体级专用工具。
    """
    import dataclasses
    # 1. AgentPreset 无 read_only 字段（移除锁定——防复活）
    field_names = [f.name for f in dataclasses.fields(AgentPreset)]
    assert "read_only" not in field_names, f"AgentPreset 不应有 read_only: {field_names}"
    # 0.50.0 D24/D25：agent 不再指定模型；loop_messages 随 [prompts] 整表；
    # 摘要随 [model_calls] section 覆盖。
    for gone in ("model", "loop_messages", "summary_prompt"):
        assert gone not in field_names, f"AgentPreset 不应有 {gone}: {field_names}"
    assert {"prompts", "model_calls"} <= set(field_names), field_names
    # 2. 内置 plan 预设改用 [tools.policy] exclude_tools 黑名单（工具级——精确表达）
    import os
    from deeparche.product.orch.agents import load_preset
    plan_dir = Path(__file__).parent.parent / "product" / "agents" / "plan"
    if plan_dir.is_dir():
        preset = load_preset(plan_dir)
        assert preset is not None, "内置 plan 预设应可加载"
        assert preset.tool_policy is not None, "plan 应声明 [tools.policy]"
        for denied in ("write", "edit", "shell_execute"):
            assert denied in preset.tool_policy.exclude_tools, \
                f"写工具 {denied} 应被 exclude"
        for legacy in ("file_write", "file_edit"):
            assert legacy not in preset.tool_policy.exclude_tools, legacy
        assert not hasattr(preset, "read_only"), "预设不应有 read_only 属性"
        # 智能体级专用计划工具声明（唯一写通道）
        assert any("plan_writer" in t for t in preset.tools), \
            f"plan 应声明 plan_writer 工具: {preset.tools}"
    print("✅ 智能体级 read_only 移除（AgentPreset 无字段 + plan 走 exclude_tools + plan_writer）")


def test_agent_new_removed_without_compat():
    """0 兼容：/agent-new 不再注册；单次 JSON 生成/写盘符号已删除。"""
    import deeparche.product.orch.actions as actions_mod
    import deeparche.product.orch.actions.agent as agent_actions
    import deeparche.product.orch.agents as agents_mod
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands

    reg = ToolRegistry()
    register_commands(reg)
    assert reg.find_command("/agent-new") is None
    assert "/agent-new" not in reg.command_names()
    for gone in ("GENERATE_AGENT_PROMPT", "preset_to_toml",
                 "resolve_agent_write_root"):
        assert not hasattr(agents_mod, gone), f"{gone} 应已删除"
    assert not hasattr(actions_mod, "cmd_agent_new")
    assert not hasattr(agent_actions, "cmd_agent_new")
    print("✅ /agent-new 删除（零兼容；生成/写盘符号无残留）")


def test_subagent_tool_names_match_family():
    """防漂移守卫（2026-09-14 P9.3）：注册名集合 == SUBAGENT_TOOL_NAMES。

    行为方式（优先——非正则读源码）：以最小假 manager 调用注册回调
    register_subagent_tool，枚举 ToolRegistry 实际注册的工具名集合。
    背景：orch/tool_families.py 的族名单此前靠人工同步（无机制校验）——
    注册侧新增/改名会静默漂移（过滤侧前缀误伤或漏过滤）。
    """
    from deeparche.builtin.subagent_tool import register_subagent_tool
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.tool_families import SUBAGENT_TOOL_NAMES

    class _MinimalManager:
        """最小假 manager：注册回调仅 duck-typing 读 list_types/开关
        （执行路径 fn 不被触发——无需真实 SubAgentManager）。"""
        def list_types(self) -> list:
            return []

    registry = ToolRegistry()
    register_subagent_tool(registry, _MinimalManager())
    # 管理族 = 名以 subagent 开头的工具（本回调不注册其他前缀）
    registered = {n for n in registry.names if n.startswith("subagent")}
    assert registered == set(SUBAGENT_TOOL_NAMES), (
        f"注册名与族名单漂移——注册: {sorted(registered)} / "
        f"名单: {sorted(SUBAGENT_TOOL_NAMES)}")
    # 当前期望值锁定（11 个——新增/改名须同步 orch/tool_families.py）
    assert registered == {
        "subagent", "subagent_wait", "subagent_status", "subagent_cancel",
        "subagent_session", "subagent_list", "subagent_cancel_all",
        "subagent_steer", "subagent_update", "subagent_remove",
        "subagent_delete"}
    print("✅ subagent 工具族名单守卫（注册名 == SUBAGENT_TOOL_NAMES）")


def test_tool_policy_merge_and_admission():
    """effective policy：only 交集（warning）/ exclude 并集 / exclude 胜出。"""
    import warnings as _w

    from deeparche.product.tools.namespace import PackageRef
    from deeparche.product.tools.policy import (
        PolicySpec,
        merge_policies,
    )

    global_pol = PolicySpec(
        only_resources=("builtin", "product"),
        only_packages=(PackageRef.parse("builtin:file"),
                       PackageRef.parse("builtin:todo")),
        only_tools=("read", "write"),
        exclude_tools=("shell_execute",),
    )
    agent_pol = PolicySpec(
        only_resources=("builtin", "user"),
        only_packages=(PackageRef.parse("builtin:file"),
                       PackageRef.parse("product:goal")),
        only_tools=("write", "shell_extra"),
        exclude_tools=("read",),
    )
    with _w.catch_warnings(record=True) as caught:
        _w.simplefilter("always")
        eff = merge_policies(global_pol, agent_pol, agent_source="preset x")
    assert eff.only_resources == ("builtin",), eff.only_resources
    assert eff.only_packages == (PackageRef.parse("builtin:file"),)
    assert eff.only_tools == ("write",), eff.only_tools
    assert set(eff.exclude_tools) == {"shell_execute", "read"}
    msgs = [str(c.message) for c in caught]
    assert any("read" in m or "shell_extra" in m for m in msgs), msgs
    # exclude 胜出（同一项 only + exclude）
    both = PolicySpec(only_tools=("read",), exclude_tools=("read",))
    assert both.allowed_tool_names({"read", "write"}) == set()
    # only=[] 空集；only 缺省全量
    assert PolicySpec(only_tools=()).allowed_tool_names({"a"}) == set()
    assert PolicySpec().allowed_tool_names({"a"}) == {"a"}
    # 资源/包准入：exclude 胜出、only 为白名单
    assert not global_pol.admit_package("user:my-tool")
    assert global_pol.admit_package("builtin:file")
    assert not global_pol.admit_package("builtin:process")
    denied = PolicySpec(exclude_packages=(PackageRef.parse("builtin:file"),))
    assert not denied.admit_package("builtin:file")
    print("✅ [tools.policy] merge/admission（only 交集 / exclude 并集并胜出）")


def test_preset_policy_old_keys_fail_visible():
    """agent.toml 旧 [tools] allow/deny 与非法 policy 键必须失败（不静默）。"""
    from deeparche.product.orch.agents import load_preset
    from deeparche.product.tools.policy import PolicySpec

    for bad in ("[tools]\nallow = [\"file_read\"]\n",
                "[tools]\ndeny = [\"file_write\"]\n",
                "[tools.policy]\nonly_tools = [\"bad name\"]\n",
                "[tools.policy]\nunknown = []\n"):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "agents" / "bad"
            d.mkdir(parents=True)
            (d / "agent.toml").write_text(
                "[agent]\nname = \"bad\"\n" + bad, encoding="utf-8")
            assert load_preset(d) is None, bad
    try:
        PolicySpec.from_tools_config({"disabled_packages": ["builtin:file"]})
    except ValueError:
        pass
    else:
        raise AssertionError("[tools].disabled_packages 必须 fail-visible")
    print("✅ 旧 policy 键 fail-visible（预设发现跳过 + 全局配置报错）")


def test_policy_denied_package_skips_commands():
    """包级拒绝整包跳过：todo 工具与 /todo 命令都不注册；全局命令保留。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import PackageRef
    from deeparche.product.tools.policy import PolicySpec
    from deeparche.product.tools.registry import register_builtin_packages

    with tempfile.TemporaryDirectory() as work:
        reg = ToolRegistry()
        register_builtin_packages(
            reg, work,
            policy=PolicySpec(exclude_packages=(
                PackageRef.parse("builtin:todo"),)))
        assert "todo" not in reg.names, reg.names
        assert "/todo" not in reg.command_names(), reg.command_names()
        assert "/tools" in reg.command_names(), reg.command_names()
        # 资源级（kind）拒绝：整个 builtin 资源不注册
        reg_res = ToolRegistry()
        register_builtin_packages(
            reg_res, work,
            policy=PolicySpec(exclude_resources=("builtin",)))
        assert "read" not in reg_res.names, reg_res.names
        assert "shell_execute" not in reg_res.names, reg_res.names
        assert "/tools" in reg_res.command_names(), reg_res.command_names()
        # 包级白名单（only_packages）：未列出的 builtin 包整包跳过
        reg_only = ToolRegistry()
        register_builtin_packages(
            reg_only, work,
            policy=PolicySpec(only_packages=(
                PackageRef.parse("builtin:todo"),)))
        assert "todo" in reg_only.names, reg_only.names
        assert "read" not in reg_only.names, reg_only.names
    print("✅ 策略拒绝整包跳过（资源/包级；工具 + 命令随包；全局命令不受影响）")


if __name__ == "__main__":
    test_discover_anchored_and_extra()
    test_discover_replace_omits_default_anchors()
    test_discover_agent_options_default_extend_live()
    test_discover_agent_options_replace_omits_default_anchors()
    test_discover_agent_options_dedup_and_no_code_synthesis()
    test_discover_agent_options_does_not_touch_catalog()
    test_discover_agent_options_config_errors_visible()
    test_agent_catalog_refresh_is_atomic_replacement()
    test_discover_and_load()
    test_agent_options_dedupes_code()
    test_agent_menu_uses_shared_helper()
    test_agent_unmatched_list_matches_agent_options()
    test_default_start_agent_is_code()
    test_mode_validation()
    test_identity_transition_matrix()
    test_tools_description_names_exist()
    test_system_spec_order_and_omit()
    test_wrap_unwrap()
    test_builder_preset_contract()
    test_preset_to_subagent_config()
    test_user_level_presets()
    test_no_read_only_primitive()
    test_agent_new_removed_without_compat()
    test_subagent_tool_names_match_family()
    test_tool_policy_merge_and_admission()
    test_preset_policy_old_keys_fail_visible()
    test_policy_denied_package_skips_commands()
    print("\n全部智能体预设测试通过 ✅")
