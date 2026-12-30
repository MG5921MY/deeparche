"""组合补全器测试——/provider /model /sessions resume 补全。"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # 任务E单源
    install_completer_test_registry, setup_stdout)

install_completer_test_registry()
from deeparche.tests.support.context_fixture import write_event_session


def make_providers():
    from deeparche.orch.providers import ProviderSpec

    return {
        "mimo": ProviderSpec(id="mimo", name="MiMo", base_url="https://api.xiaomimimo.com/v1",
                             api_key="${MIMO_API_KEY}", protocol="compatible", pricing="mimo",
                             models=("mimo-v2.5-pro", "mimo-v2.5"), default_model="mimo-v2.5-pro"),
        "deepseek": ProviderSpec(id="deepseek", name="DeepSeek",
                                 base_url="https://api.deepseek.com/v1", api_key="${D}",
                                 protocol="compatible", pricing="deepseek",
                                 models=("deepseek-v4-pro", "deepseek-flash"),
                                 default_model="deepseek-v4-pro"),
    }


def test_provider_completion():
    """/provider 空格 → 已注册供应商补全（id/display/端点）。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    c = DeepArcheCompleter(None, make_providers(), lambda: "mimo")
    items = list(c.get_completions(Document("/provider "), None))
    ids = [it.text for it in items]
    assert "mimo" in ids and "deepseek" in ids, ids
    assert any("MiMo" in str(it.display) for it in items)
    # 过滤
    items2 = list(c.get_completions(Document("/provider deep"), None))
    assert [it.text for it in items2] == ["deepseek"]


def test_model_completion_current_provider():
    """/model 空格 → 只补全当前供应商模型（跨供应商切换用显式语法，不进列表）。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    c = DeepArcheCompleter(None, make_providers(), lambda: "mimo")
    items = list(c.get_completions(Document("/model "), None))
    values = [it.text for it in items]
    # 当前供应商（mimo）→ 模型名；其他供应商模型不进补全列表
    assert "mimo-v2.5-pro" in values and "mimo-v2.5" in values
    assert "deepseek/deepseek-v4-pro" not in values
    assert "deepseek-v4-pro" not in values
    # 过滤
    items2 = list(c.get_completions(Document("/model v2.5-"), None))
    assert sorted(it.text for it in items2) == ["mimo-v2.5-pro"]
    # 切换当前供应商后（resume 场景）current_id 变化
    c2 = DeepArcheCompleter(None, make_providers(), lambda: "deepseek")
    items3 = list(c2.get_completions(Document("/model "), None))
    assert "deepseek-v4-pro" in [it.text for it in items3]
    assert "mimo-v2.5-pro" not in [it.text for it in items3]


def test_resume_completion_still_works():
    """/sessions resume 视图 + 会话补全不回归（第一位置只视图词）。"""
    from pathlib import Path as P
    from prompt_toolkit.document import Document
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.workspaces import WorkspaceEntry

    tmp = P(tempfile.mkdtemp(prefix="cmpl_"))
    mgr = FileSessionStore(sessions_dir=tmp)
    write_event_session(mgr, "ses_aaa111", "SYS", [{"role": "user", "content": "hi"}])
    c = DeepArcheCompleter(mgr, make_providers(), lambda: "mimo")
    views = {it.text for it in c.get_completions(Document("/sessions resume "), None)}
    assert views == {"main", "subagent", "all"}, views
    items = list(c.get_completions(
        Document("/sessions resume main "), None))
    assert "ses_aaa111" in [it.text for it in items]
    no_id_first = {it.text for it in c.get_completions(
        Document("/sessions resume ses_aaa"), None)}
    assert not no_id_first, no_id_first


def test_resume_completion_view_filters():
    """/sessions resume 第二位置按第一位置视图过滤（main/subagent/all）。"""
    from prompt_toolkit.document import Document
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.cli.main import DeepArcheCompleter

    tmp = Path(tempfile.mkdtemp(prefix="cmpl_view_"))
    mgr = FileSessionStore(sessions_dir=tmp)
    write_event_session(mgr, "ses_main111", "SYS",
                        [{"role": "user", "content": "hi"}], name="main111")
    write_event_session(
        mgr, "ses_sub111", "SYS", [{"role": "user", "content": "hi"}],
        checkpoint={"agent_type": "subagent", "parent": "ses_main111",
                    "root": "ses_main111", "lineage": ["ses_main111"]})
    c = DeepArcheCompleter(mgr, make_providers(), lambda: "mimo")

    def values(text):
        return [it.text for it in c.get_completions(Document(text), None)]

    assert set(values("/sessions resume main ")) == {"ses_main111"}
    assert set(values("/sessions resume subagent ")) == {"ses_sub111"}
    assert set(values("/sessions resume all ")) == {"ses_main111", "ses_sub111"}
    assert values("/sessions resume main sub") == []
    assert values("/sessions resume subagent ses_sub") == ["ses_sub111"]
    assert set(values("/sessions show ")) == {"ses_main111", "ses_sub111"}
    print("✅ /sessions resume 视图过滤（main/subagent/all；show 全量）")


def test_resume_completion_sessions_ttl_cache():
    """/sessions resume 会话列表 TTL 缓存（2026-09-14 P5）：按键级补全不重复扫盘。

    验证：同一 TTL 窗口内连续两次补全只调用一次 list_sessions；
    时钟越过 1.0s TTL 后再补全触发第二次读取（计数用包裹法观测）。
    """
    import types
    from prompt_toolkit.document import Document
    from deeparche.orch.session import FileSessionStore
    import deeparche.product.cli.input_stack as istack
    from deeparche.product.cli.main import DeepArcheCompleter

    tmp = tempfile.mkdtemp(prefix="cmpl_ttl_")
    mgr = FileSessionStore(sessions_dir=tmp)
    write_event_session(mgr, "ses_ttl111", "sys", [{"role": "user", "content": "hi"}],
             )

    calls = {"n": 0}
    _real = mgr.list_sessions

    def _counted():
        calls["n"] += 1
        return _real()

    mgr.list_sessions = _counted  # 观测点：TTL 命中时不应再次触达
    clock = {"t": 1000.0}
    orig_time = istack.time
    # 假时钟（免 sleep——TTL 语义等价验证）
    istack.time = types.SimpleNamespace(monotonic=lambda: clock["t"])
    try:
        c = DeepArcheCompleter(mgr, make_providers(), lambda: "mimo")
        items = list(c.get_completions(
            Document("/sessions resume main "), None))
        assert "ses_ttl111" in [it.text for it in items]
        # TTL 内（+0.5s）第二次补全——命中缓存，不再扫盘
        clock["t"] += 0.5
        list(c.get_completions(Document("/sessions resume main "), None))
        assert calls["n"] == 1, f"TTL 内应只读一次: {calls['n']}"
        # 越过 TTL（累计 +1.6s）——过期重读
        clock["t"] += 1.1
        list(c.get_completions(Document("/sessions resume main "), None))
        assert calls["n"] == 2, f"TTL 过期应重读: {calls['n']}"
    finally:
        istack.time = orig_time
    print("✅ /sessions resume 会话列表 TTL 缓存（1.0s 内复用、过期重读）")


def test_command_completion_delegation():
    """/ 命令补全委托 WordCompleter 不回归。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    reg = ToolRegistry()
    register_commands(reg)
    c = DeepArcheCompleter(None, make_providers(), lambda: "mimo",
                           registry_getter=lambda: reg)
    items = list(c.get_completions(Document("/sess"), None))
    assert any(it.text.startswith("/sessions") for it in items)
    assert not any(it.text.startswith("/revert") for it in items)


def test_command_completion_no_double_slash():
    """命令名补全带 `/` 前缀且不出现双斜杠（2026-08-25 回归固化）。

    命令清单单源 = **注册表 `command_names()`（已带 / 前缀）+ CLI 本地表**——
    此前把不带前缀的键包装成 `f"/{n}"` 产生过 `//skills`；现由
    `_all_command_names(registry)` 直接并入，本测试锁死该形状。
    """
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    c = DeepArcheCompleter(None, make_providers(), lambda: "mimo")
    items = list(c.get_completions(Document("/sand"), None))
    texts = [it.text for it in items]
    assert "/sandbox" in texts, texts
    assert not any(t.startswith("//") for t in texts), f"不应双斜杠: {texts}"
    # CLI 本地命令也在清单内（命令名补全仍覆盖本地表）
    items2 = list(c.get_completions(Document("/disp"), None))
    assert "/display" in [it.text for it in items2], [it.text for it in items2]
    print("✅ 命令名补全（注册表 + 本地表；带 / 前缀、无双斜杠）")


def _master_registry():
    """含内置命令的装配级注册表（/subagent 等随内置工具族注册）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.orch.app import register_subagent_tool

    class _Mgr:
        def list_active(self):
            return []

    reg = ToolRegistry()
    register_subagent_tool(reg, _Mgr(), providers={}, toml_config={},
                           cost_presets={})
    register_commands(reg)
    # `/mcp` 与 `/persistent` 的命令注册在 builtin 层（注册期只用闭包 ⇒ mock 足够）——
    # 2026-10-12 纳入本守卫的注册表：此前守卫只含 api/commands + subagent_tool
    # ⇒ 这两条的 `args_source` 声明**从未被覆盖**（`/goal` 的漏声明同因）。
    from deeparche.builtin.mcp import register_mcp_tools
    from deeparche.builtin.persistent_tool import register_persistent_tools
    # `/skills` 的命令注册在 builtin 层（**随技能工具族**）——2026-10-17 纳入：
    # 此前本守卫只注册 mcp/persistent ⇒ `/skills` 的 `args_sources` 声明与
    # help 字面**从未被覆盖**（与当年 `/goal` 漏声明同一种缺口——只是更隐蔽：
    # 命令在注册表里"看着有"，但守卫的注册表里根本没有它）。
    from deeparche.builtin.skills import SkillManager, register_skill_tools
    register_mcp_tools(reg, _Mgr())
    register_persistent_tools(reg, lambda: None)
    register_skill_tools(reg, SkillManager(directories=[], work_dir="."))
    return reg


def test_declared_args_source_all_have_candidates():
    """**声明即生效**：注册表为某位声明了候选源 ⇒ 该位必须有候选。

    锁定本轮根治的缺陷（用户实测）：`/approval` 输空格**没有候选**——因为
    `feat(cli)` 批次只在注册表里声明了候选源，而 CLI 补全器另有一串
    硬编码 `elif text.startswith("/xxx ")` 分支、**从不读注册表** ⇒ 声明的候选
    是死的（同一种病：同一概念两套定义）。

    2026-10-12 泛化：契约从单值 `args_source` 变为**位次元组** `args_sources`
    ⇒ 本守卫改为**逐位**检查（每一位都要有候选；中间位可用 `"none"` 显式占位）。
    """
    from prompt_toolkit.document import Document

    from deeparche.orch.session import FileSessionStore
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.workspaces import WorkspaceEntry

    reg = _master_registry()
    # PackageRef 动态源来自 registry 的 catalog；给一条真实记录，避免把
    # “当前无包”误报为死声明（与 check_command_completion 同款 mock 原则）。
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL, RegistrationUnit, package_catalog,
    )
    package_catalog(reg).record(RegistrationUnit(
        namespace="check", owner_key="check", source="builtin/check",
        package_ref="builtin:check", priority=PRIORITY_INTERNAL,
        tools=["check_tool"], commands=[], config_requires=[],
        registrar=None), "enabled")
    tmp = tempfile.mkdtemp(prefix="cmpl_src_")
    mgr = FileSessionStore(sessions_dir=tmp)
    write_event_session(mgr, "ses_src111", "sys", [{"role": "user", "content": "hi"}],
             )
    c = DeepArcheCompleter(
        mgr, make_providers(), lambda: "mimo",
        checkpoint_getter=lambda: {"points": [{"label": "v1"}],
                                   "revert_stack": [1, 2]},
        event_ids_getter=lambda: [
            ("evt-1", "evt-1 user hi", "seq 1 · user")],
        agents_getter=lambda: [("build", "内置")],
        # `/mcp restart <名称>` 与 `/workspace <子命令> <路径>` 第二位的数据源
        mcp_servers_getter=lambda: [{"name": "mock-server", "tools": 3}],
        workspaces_getter=lambda: [WorkspaceEntry(path="/tmp/ws-demo", alias="demo")],
        # 2026-10-17（子菜单补齐）：三个新动态源的 mock——**不给数据会被本守卫
        # 误报「死声明」**（环境无待批/无技能/无转录 ≠ 声明是死的）。
        approval_ids_getter=lambda: [
            {"id": "ap-0001", "tool": "shell_execute", "requester": "main"}],
        skill_names_getter=lambda: [("demo-skill", "演示技能")],
        transcript_getter=lambda: [(1, "tool_result")],
        todo_getter=lambda: [{"id": "todo-1", "status": "pending",
                              "description": "guard"}],
        feishu_targets_getter=lambda: ["team"],
        persistent_ids_getter=lambda: [
            {"id": "p-1", "level": "user", "text": "x"}],
        config_getter=lambda kind="deeparche": {
            "config_keys": ["display.verbose"],
            "config_sections": ["display"],
            "config_backups": ["deeparche.toml.bak.2026-01-01-00-00-00"],
        },
        cleanup_ops_getter=lambda: ["op-1"],
        registry_getter=lambda: reg)

    declared: list[tuple[str, tuple[str, ...], str]] = []
    for name in reg.command_names():
        spec = reg.find_command(name)
        grammar = getattr(spec, "grammar", None)
        assert grammar is not None, f"{name} 未声明 grammar"
        stack = [(grammar, ())]
        while stack:
            node, path = stack.pop()
            for arg in node.positionals:
                src = str(arg.source or "none")
                if src not in ("", "none") and not arg.free_text:
                    declared.append((name, path, src))
            for flag in node.flags.values():
                if flag.takes_value and flag.value_source:
                    declared.append((name, path, str(flag.value_source)))
            stack.extend((child, path + (sub,))
                         for sub, child in node.subcommands.items())
    assert len(declared) >= 10, declared          # 声明面本身要有规模（别静默变空）
    # 源名必须在值域内（静态拼写错误会静默空候选）
    from deeparche.product.orch.command_args import SOURCES
    bad = [row for row in declared if row[2] not in SOURCES]
    assert not bad, f"声明了值域外的源名（会静默无候选）：{bad}"
    # **声明即生效**（不是只看源名）：每个 grammar source 都必须有候选。
    # 这是旧 args_sources 逐位守卫的 grammar 等价物（路径级由
    # check_command_completion 的用户场景继续覆盖）。
    from deeparche.product.orch.completion_view import CompletionView
    _view = CompletionView(data_for=c._arg_data)
    # 阶段2：subagent_roster 是运行时候选面（ProductRuntime/Harness 注入
    # 产品 backend 只读数据）；CLI 本地回退不读取名单（无名单读取），
    # 因此该源在本地补全器为空候选属于设计内，不按死声明处理。
    runtime_only_sources = {"subagent_roster"}
    missing = [row for row in declared
               if row[2] not in runtime_only_sources
               and not _view.source_rows(row[2])]
    assert not missing, f"grammar 声明了候选源却没有候选（死声明）：{missing}"
    assert _view.source_rows("subagent_roster") == [], \
        "CLI 本地回退不得读取/注入子代理名单"
    Document = __import__("prompt_toolkit.document", fromlist=["Document"]).Document  # noqa: E501
    assert [it.text for it in
            c.get_completions(Document("/subagent remove "), None)] == [], \
        "CLI 本地回退 /subagent remove 应无候选（无名单读取）"
    assert [it.text for it in
            c.get_completions(Document("/sessions tag "), None)] == ["ses_src111"]
    assert [it.text for it in
            c.get_completions(Document("/sessions tag ses_src111 "), None)] \
        == ["main", "subagent"]
    # 用户实测的那几条，逐条点名（含过滤）。`presenter` 也含 "re"
    # （OUT-000240 新增第二位子命令），过滤结果按词表顺序。
    assert [it.text for it in c.get_completions(Document("/approval "), None)] \
        == ["status", "mode", "presenter"]
    assert [it.text for it in
            c.get_completions(Document("/approval mode re"), None)] \
        == ["reviewer", "reset"]
    for name in ("/approval", "/sandbox", "/workspace", "/config",
                 "/mcp", "/persistent", "/sessions"):
        assert list(c.get_completions(Document(name + " "), None)), name
    # OUT-000240：三级命令树 / 审批展示方的**第二位**逐值点名（不只"有候选"）
    from deeparche.core.sandbox import SANDBOX_MODES
    assert [it.text for it in c.get_completions(Document("/sandbox "), None)] \
        == ["status", "mode"]
    assert [it.text for it in
            c.get_completions(Document("/sandbox mode "), None)] \
        == list(SANDBOX_MODES)
    assert "presenter" in [it.text for it in
                           c.get_completions(Document("/approval "), None)]
    assert [it.text for it in
            c.get_completions(Document("/approval presenter "), None)] \
        == ["auto", "local", "bus", "status", "reset"]
    assert [it.text for it in
            c.get_completions(Document("/approval presenter "), None)] \
        == ["auto", "local", "bus", "status", "reset"]
    print(f"✅ grammar 声明完整（{len(declared)} 个位置/flag 数据源，全部在 SOURCES）")


def test_path_completion_both_separators():
    """E5：`/cd`/`/workspace add` 的路径位同时支持 `/` 与 `\\`。"""
    import tempfile
    from pathlib import Path as P
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    tmp = P(tempfile.mkdtemp(prefix="cmpl_path_"))
    (tmp / "alpha").mkdir()
    (tmp / "beta").mkdir()
    c = DeepArcheCompleter(None, {}, lambda: "", work_dir=str(tmp))

    slash = str(tmp).replace("\\", "/") + "/"
    items = [it.text for it in c.get_completions(
        Document(f"/cd {slash}"), None)]
    assert any("alpha" in item for item in items), items
    assert all(("\\" not in item) for item in items), items

    # 反斜杠仅在 Windows 是路径分隔符；POSIX 上 `\` 不是分隔符，
    # 强制断言会把合法文件名（含反斜杠）误判为目录（GitHub Ubuntu CI）。
    if os.name == "nt":
        back = str(tmp) + "\\"
        items2 = [it.text for it in c.get_completions(
            Document(f"/cd {back}"), None)]
        assert any("alpha" in item for item in items2), items2
        assert any("\\" in item for item in items2), items2

    items3 = [it.text for it in c.get_completions(
        Document(f"/workspace add {slash}"), None)]
    assert any("beta" in item for item in items3), items3
    print("✅ E5：路径补全支持 / 与 \\（/cd、/workspace add）")


def test_help_and_config_packages_candidates():
    """F17A-07：/help 含 CLI 本地命令；/config list 含 packages。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    c = DeepArcheCompleter(None, {}, lambda: "")
    helps = [it.text for it in c.get_completions(
        Document("/help /"), None)]
    for name in ("/clear", "/quit", "/display"):
        assert name in helps, (name, helps)
    configs = [it.text for it in c.get_completions(
        Document("/config list "), None)]
    assert "packages" in configs, configs
    print("✅ F17A-07：/help 本地命令 + /config list packages 候选")


def test_multilevel_arg_position_resolution():
    """**通用位次解析**（2026-10-12 泛化——**不设位数上限**）。

    用户裁定：不做"只支持第 2/3 位"的单开实现，而是通用的「位次 → 候选源」映射；
    位数由声明者决定（长度即声明），深序列的性能是展示层"按需只解析光标所在位"
    的事，不在契约层砍表达力。

    覆盖：
    - core tokenizer 的引号/深序列语义；
    - 第 0/1/2 位各自独立声明候选源；
    - 中间位用 `"none"` 占位（该位无候选、**后面的位仍有**）；
    - 超出声明长度的位 ⇒ 无候选。
    """
    from prompt_toolkit.document import Document

    from deeparche.core.tools import CommandDef, ToolRegistry
    from deeparche.core.command_grammar import A, G, parse, tokenize
    from deeparche.product.cli.display_state import DISPLAY_MODES
    from deeparche.product.cli.main import DeepArcheCompleter

    # ---- core lexer/parser（引号内多词不切、空尾 token、深序列）----
    _toks = tokenize('/t3 "a b" --flag', cursor=len('/t3 "a b" --flag'))
    assert [t.value for t in _toks] == ["/t3", "a b", "--flag"], _toks
    _toks2 = tokenize("/t3 research x ", cursor=len("/t3 research x "))
    assert _toks2[-1].value == "" and _toks2[-1].start == len("/t3 research x ")
    _parsed = parse(G(positionals=(A("none"), A("none"))), "/t3 research x")
    assert _parsed.positionals == ("research", "x"), _parsed

    # ---- 三位演示：第 0 位 agents · 第 1 位显式 none · 第 2 位 display_modes ----
    reg = ToolRegistry()
    reg.add_command(CommandDef(
        "/t3", "三位演示", lambda ctx, arg: None,
        grammar=G(positionals=(A("agents"), A("none"),
                               A("display_modes")))))
    c = DeepArcheCompleter(None, {}, lambda: "", registry_getter=lambda: reg,
                           agents_getter=lambda: [("research", "检索")])

    v0 = {it.text for it in c.get_completions(Document("/t3 "), None)}
    assert v0 == {"research"}, v0
    v1 = list(c.get_completions(Document("/t3 research "), None))
    assert v1 == [], f"中间位显式 none ⇒ 无候选（实得 {v1}）"
    v2 = {it.text for it in c.get_completions(Document("/t3 research x "), None)}
    assert v2 == set(DISPLAY_MODES), f"第三位仍应有候选（不设上限）：{v2}"
    v3 = list(c.get_completions(Document("/t3 research x y "), None))
    assert v3 == [], f"超出声明长度 ⇒ 无候选（实得 {v3}）"
    print("✅ 通用位次解析（0/1/2 位 + 中间位占位 + 深序列 + 越界无候选）")


def test_goal_subcommand_completion():
    """`/goal` 子命令补全（2026-10-12 修复）。

    锁定缺陷（用户实测）：`/goal` 注册时**未声明** `args_source`（默认 `none`）
    ⇒ 输 `/goal ` 按空格**没有任何候选**（`get_completions` 落到命令名补全分支，
    子命令只能靠记忆输入）。候选词表现在由 `command_args.py` 的 `goal_args` 提供，
    `entry.py` 侧只声明源名（**注册表是 args_source 的唯一声明处**）。
    """
    from prompt_toolkit.document import Document

    from deeparche.core.tools import CommandDef, ToolRegistry
    from deeparche.core.command_grammar import A, G
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.command_args import resolve_args

    # 词表与声明的**单源**检查：源名在值域内、且是固定词表源
    _values = [v for v, _label, _footer in resolve_args("goal_args")]
    assert len(_values) == 8, _values
    assert set(_values) == {"status", "set", "update", "resume",
                            "pause", "complete", "lock", "unlock"}, _values

    reg = ToolRegistry()
    reg.add_command(CommandDef(
        "/goal",
        "本会话目标：status|set|update|resume|pause|complete|lock|unlock",
        lambda ctx, arg: None,
        grammar=G(subs={
            "status": G(), "set": G(), "update": G(), "resume": G(),
            "pause": G(), "complete": G(), "lock": G(), "unlock": G(),
        }, label_source="goal_args")))
    c = DeepArcheCompleter(None, {}, lambda: "", registry_getter=lambda: reg)

    items = list(c.get_completions(Document("/goal "), None))
    values = [it.text for it in items]
    assert set(values) == set(_values), f"/goal 空格应给全部子命令: {values}"
    # 前缀过滤（value 与 label 都参与匹配——既有语义：`res` 同时命中 `resume`
    # 与 `set` 的用法说明 "…--no-progress…" ⇒ 断言用集合，不假设唯一）
    got_res = {it.text for it in c.get_completions(Document("/goal res"), None)}
    assert "resume" in got_res, got_res
    got_complete = [it.text for it in c.get_completions(Document("/goal comp"), None)]
    assert got_complete == ["complete"], got_complete
    # label 带用法说明（展示层单源——不另写一份文案）
    metas = {it.text: str(it.display_meta) for it in items}
    assert "预算" in metas["set"], metas["set"]
    print("✅ /goal 子命令补全（8 个子命令 + 前缀过滤 + 用法说明）")


def test_multilevel_declared_sources_have_candidates():
    """**多位声明的真实命令**（2026-10-12 位次泛化）：第二位候选确实生效。

    覆盖三种形态：
    - **静态词表第二位**：`/decide <id> allow|deny|remember`；
    - **动态源复用**：`/sessions copy <会话id>`（第 1 位复用 `sessions` 源）；
    - **显式占位**：`/workspace add `、`/mcp restart `（第 1 位声明 `none` ⇒ 无候选，
      不制造噪音——自由输入位就该安静）。
    """
    from prompt_toolkit.document import Document

    from deeparche.orch.session import FileSessionStore
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.workspaces import WorkspaceEntry

    reg = _master_registry()
    mgr = FileSessionStore(sessions_dir=tempfile.mkdtemp(prefix="cmpl_multi_"))
    write_event_session(mgr, "ses_multi1", "sys", [{"role": "user", "content": "hi"}],
             )
    c = DeepArcheCompleter(mgr, make_providers(), lambda: "mimo",
                           mcp_servers_getter=lambda: [{"name": "mock-server", "tools": 3}],
                           workspaces_getter=lambda: [
                               WorkspaceEntry(path="/tmp/ws-demo", alias="demo")],
                           registry_getter=lambda: reg)

    # 静态词表第二位
    dec_all = {it.text for it in c.get_completions(Document("/decide abc123 "), None)}
    assert dec_all == {"allow", "deny", "remember"}, dec_all
    dec_f = {it.text for it in c.get_completions(Document("/decide abc123 allow"), None)}
    assert dec_f == {"allow"}, dec_f
    # 动态源复用（第二位 = 会话 id）
    ses = {it.text for it in c.get_completions(Document("/sessions copy "), None)}
    assert "ses_multi1" in ses, ses
    # **动态第二位**（2026-10-12 接入）：`/mcp restart <名称>` 给服务器名；
    # `/workspace <子命令> <路径>` 给已登记工作区（测试环境无登记 ⇒ 允许空列表）
    mcp = {it.text for it in c.get_completions(Document("/mcp restart "), None)}
    assert "mock-server" in mcp, f"/mcp 第二位应给服务器名候选：{mcp}"
    assert isinstance(list(c.get_completions(Document("/workspace add "), None)), list)
    # 显式占位 ⇒ 无候选（不制造噪音）：用仍声明 `none` 的位验证（`/decide` 首位）
    assert list(c.get_completions(Document("/decide "), None)) == [], "占位位应无候选"
    print("✅ 多位声明（静态第二位 / 动态源复用 / 动态第二位 / 占位无噪音）")


def test_f2_completion_contract_edges():
    """F2：中间光标/重复 flag/后置 --file/完整 id 候选/只读 approvals。"""
    import tempfile
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.approval_api import FileApprovalBus

    reg = _master_registry()
    from deeparche.product.orch.workspaces import WorkspaceEntry
    c = DeepArcheCompleter(
        None, make_providers(), lambda: "mimo",
        registry_getter=lambda: reg,
        workspaces_getter=lambda: [
            WorkspaceEntry(path=r"C:\A B", alias="AB"),
            WorkspaceEntry(path=r"C:\A", alias="A")],
        config_getter=lambda kind="deeparche": {
            "config_keys": [f"{kind}.approval.tool_confirmation"],
            "config_sections": [kind], "config_backups": []})

    text = '/workspace use "C:\\A B"'
    cursor = len('/workspace use "C:\\A')
    got = [it for it in c.get_completions(
        Document(text, cursor_position=cursor), None)
        if it.text == r'"C:\A B"']
    assert got, [(it.text, it.start_position) for it in c.get_completions(
        Document(text, cursor_position=cursor), None)]
    assert got[0].start_position == -len(r'"C:\A B"'), (
        got[0].start_position, "光标在 token 中间必须替换整个 raw token")

    # 已用且 repeatable=False 的 flag 不再候选。
    used = [it.text for it in c.get_completions(
        Document("/config --file permissions "), None)]
    assert "--file" not in used, used

    # --file 在子命令后仍生效，且 keys 读 permissions 目标。
    for text in ("/config --file permissions show ",
                 "/config show --file permissions "):
        vals = [it.text for it in c.get_completions(Document(text), None)]
        assert "permissions.approval.tool_confirmation" in vals, (text, vals)

    # recent:N 批量选择已移除；会话候选只给完整 id。
    sessions = [it.text for it in c.get_completions(
        Document("/sessions copy "), None)]
    assert not any(x.startswith("recent:") for x in sessions), sessions

    # /pending /decide 补全只读：无总线目录也不创建。
    tmp = Path(tempfile.mkdtemp(prefix="cmpl_approval_"))
    assert FileApprovalBus(tmp).list_pending(ensure=False) == []
    assert not (tmp / ".deeparche").exists(), "补全读取不得创建 approvals 目录"
    print("✅ F2 completion：中间光标/flag 复用/后置 --file/完整 id/只读 approvals")


def test_completion_active_marker_contract():
    """active 由命令自有 extensions 提供；无/异常/未命中 ⇒ 空且候选不变。"""
    from types import SimpleNamespace

    from deeparche.core.command_grammar import A, G
    from deeparche.core.tools import CommandDef, ToolRegistry
    from deeparche.product.orch.command_completion import (
        COMPLETION_EXTENSION_KEY, resolve_completion)
    from deeparche.product.orch.completion_view import (
        CompletionContext, CompletionView)

    grammar = G(subs={
        "mode": G(positionals=(A("approval_mode_args"),)),
        "presenter": G(positionals=(A("approval_presenter_args"),)),
    })

    def registry(provider=None):
        reg = ToolRegistry()
        extensions = ({COMPLETION_EXTENSION_KEY: {"active": provider}}
                      if provider is not None else None)
        reg.add_command(CommandDef(
            "/approval", "active 契约演示", lambda ctx, arg: None,
            grammar=grammar, extensions=extensions))
        return reg

    context = CompletionContext(state=SimpleNamespace())
    plain = resolve_completion("/approval mode ", None, registry(),
                               CompletionView(context=context))
    assert plain.active == ()
    assert [value for value, _label, _detail in plain.rows] == [
        "full", "reviewer", "manual", "status", "reset"]

    seen = []
    seen_context = []

    def active_registry(values=("manual",), boom=False):
        def provider(provider_context, command, source, text=""):
            seen.append((command, source))
            seen_context.append(provider_context)
            if command != "/approval" or source != "approval_mode_args":
                return ()
            if boom:
                raise RuntimeError("active provider boom")
            return values
        return registry(provider)

    marked = resolve_completion("/approval mode ", None, active_registry(),
                                CompletionView(context=context))
    assert marked.active == ("manual",)
    assert marked.rows == plain.rows
    assert ("/approval", "approval_mode_args") in seen, seen
    assert seen_context and seen_context[0] is context, seen_context

    prefixed = resolve_completion(
        "/approval mode ma", None, active_registry(),
        CompletionView(context=context))
    assert [value for value, _label, _detail in prefixed.rows] == ["manual"]
    assert prefixed.active == ("manual",)

    missed = resolve_completion(
        "/approval mode ", None, active_registry(("not-a-candidate",)),
        CompletionView(context=context))
    assert missed.active == ()
    assert missed.rows == plain.rows

    broken = resolve_completion(
        "/approval mode ", None, active_registry(boom=True),
        CompletionView(context=context))
    assert broken.active == ()
    assert broken.rows == plain.rows

    other = resolve_completion(
        "/approval presenter ", None, active_registry(),
        CompletionView(context=context))
    assert other.active == ()
    assert [value for value, _label, _detail in other.rows] == [
        "auto", "local", "bus", "status", "reset"]
    print("✅ completion active 契约（命令自有 extensions；默认空/命中/过滤/"
          "未命中/异常）")


def test_command_owned_extensions_new_tool():
    """扩展契约：新工具只靠自己的 CommandDef.extensions 生效（不改 runtime）。"""
    from types import SimpleNamespace

    from deeparche.core.command_grammar import A, G
    from deeparche.core.tools import CommandDef, ToolRegistry
    from deeparche.product.orch.command_completion import (
        COMPLETION_EXTENSION_KEY, resolve_completion)
    from deeparche.product.orch.completion_view import (
        CompletionContext, CompletionView)

    calls = []

    class _State:
        # 新工具自己的只读状态面（runtime 不认识这个命令）。
        flavor = "off"

    def provider(context, command, source, text=""):
        calls.append((command, source, context.state.flavor))
        if source != "onoff_status":
            return ()
        return (context.state.flavor,)

    reg = ToolRegistry()
    reg.add_command(CommandDef(
        "/ext-flavor", "扩展演示（新工具自带 active provider）",
        lambda ctx, arg: None,
        grammar=G(positionals=(A("onoff_status",),)),
        extensions={COMPLETION_EXTENSION_KEY: {"active": provider}}))
    view = CompletionView(context=CompletionContext(state=_State()))
    result = resolve_completion("/ext-flavor ", None, reg, view)
    assert [value for value, _label, _detail in result.rows] == [
        "on", "off", "status"]
    assert result.active == ("off",)
    assert calls and calls[0][0] == "/ext-flavor", calls

    # 同一 source 的另一命令无 extensions ⇒ 不标（命令归属，不是源归属）。
    reg.add_command(CommandDef(
        "/plain-flavor", "无 provider", lambda ctx, arg: None,
        grammar=G(positionals=(A("onoff_status",),))))
    plain = resolve_completion("/plain-flavor ", None, reg, view)
    assert plain.active == ()

    # 别名解析到同一 CommandDef ⇒ 自己的 extensions provider 同样生效。
    alias_reg = ToolRegistry()
    alias_reg.add_command(CommandDef(
        "/ext-flavor", "别名演示", lambda ctx, arg: None,
        aliases=("/xf",),
        grammar=G(positionals=(A("onoff_status",),)),
        extensions={COMPLETION_EXTENSION_KEY: {"active": provider}}))
    alias = resolve_completion("/xf ", None, alias_reg, view)
    assert alias.active == ("off",)

    # provider 非法/异常/无上下文 ⇒ 空 active，候选不变（不阻断输入）。
    for bad in (None, "not-callable", lambda *a, **k: 1 / 0):
        bad_reg = ToolRegistry()
        bad_reg.add_command(CommandDef(
            "/bad-flavor", "非法 provider", lambda ctx, arg: None,
            grammar=G(positionals=(A("onoff_status",),)),
            extensions={COMPLETION_EXTENSION_KEY: {"active": bad}}))
        broken = resolve_completion(
            "/bad-flavor ", None, bad_reg,
            CompletionView(context=CompletionContext()))
        assert broken.active == ()
        assert [value for value, _label, _detail in broken.rows] == [
            "on", "off", "status"]
    no_state = resolve_completion("/ext-flavor ", None, reg, CompletionView())
    assert no_state.active == ()
    assert [value for value, _label, _detail in no_state.rows] == [
        "on", "off", "status"]
    print("✅ 命令自有 extensions（新工具零 runtime 修改；非法/异常/无上下文不标）")


def test_harness_completions_active_display_meta():
    """CLI active 只进 display_meta（"* detail"/"*"）；值/标签/插入不变。"""
    from deeparche.product.cli.main import DeepArcheCompleter

    payload = {
        "mode": "args", "prefix": "ma",
        "token_start": 15, "token_end": 17, "raw_prefix": "ma",
        "candidates": [
            {"value": "full", "label": "full", "detail": "完全权限"},
            {"value": "manual", "label": "manual", "detail": "人工审批",
             "active": True},
            {"value": "status", "label": "status", "detail": "",
             "active": True},
        ],
    }
    text = "/approval mode ma"
    def plain(fragments):
        return "".join(text for _style, text in fragments)

    items = list(DeepArcheCompleter._harness_completions(
        payload, text, len(text)))
    assert [item.text for item in items] == ["full", "manual", "status"]
    by_text = {item.text: item for item in items}
    assert plain(by_text["full"].display_meta) == "完全权限"
    assert plain(by_text["manual"].display_meta) == "* 人工审批"
    assert plain(by_text["status"].display_meta) == "*"
    for item in items:
        assert plain(item.display) == item.text
        assert "*" not in item.text
        assert "*" not in plain(item.display)
        assert item.start_position == -2
    print("✅ CLI active display_meta（仅展示前缀；值/标签/插入不变）")


def test_local_display_completion_active_marker():
    """P2：CLI 本地 `/display` 当前模式经 display_meta 标 "*"；值/标签不变。"""
    from prompt_toolkit.document import Document

    from deeparche.product.cli import display_state
    from deeparche.product.cli.main import DeepArcheCompleter

    def plain(fragments):
        return "".join(text for _style, text in fragments)

    c = DeepArcheCompleter(None, {}, lambda: "")
    old = display_state.DISPLAY_MODE
    try:
        def items(text):
            return list(c.get_completions(Document(text), None))

        for mode in display_state.DISPLAY_MODES:
            display_state.set_display_mode(mode)
            rows = items("/display ")
            assert [it.text for it in rows] == list(display_state.DISPLAY_MODES)
            metas = {it.text: plain(it.display_meta) for it in rows}
            assert metas[mode] == "* 显示模式", (mode, metas)
            for other in display_state.DISPLAY_MODES:
                if other != mode:
                    assert metas[other] == "显示模式", (mode, other, metas)
            for it in rows:
                assert "*" not in it.text
                assert "*" not in plain(it.display)
                assert it.start_position == 0

        # 过滤位：value/插入文本不变，active 仍只标当前模式。
        display_state.set_display_mode("verbose")
        filtered = items("/display co")
        assert [(it.text, plain(it.display_meta))
                for it in filtered] == [("compact", "显示模式")]
        assert filtered[0].start_position == -2
        current = items("/display ve")
        assert [(it.text, plain(it.display_meta))
                for it in current] == [("verbose", "* 显示模式")]

        # 补全只读：不执行 /display，模式不被改写。
        assert display_state.DISPLAY_MODE == "verbose"
        items("/display compact")
        assert display_state.DISPLAY_MODE == "verbose"
    finally:
        display_state.set_display_mode(old)

    # active 只对 command="/display" 生效：其他命令复用 display_modes 源不标。
    from deeparche.core.command_grammar import A, G
    from deeparche.core.tools import CommandDef, ToolRegistry
    reg = ToolRegistry()
    reg.add_command(CommandDef(
        "/t9", "display_modes 复用演示", lambda ctx, arg: None,
        grammar=G(positionals=(A("display_modes"),))))
    c2 = DeepArcheCompleter(None, {}, lambda: "",
                            registry_getter=lambda: reg)
    rows = list(c2.get_completions(Document("/t9 "), None))
    assert rows, "自定义命令仍应有 display_modes 候选"
    assert all(plain(it.display_meta) == "显示模式" for it in rows), \
        [plain(it.display_meta) for it in rows]
    print("✅ P2 /display 本地补全 active（当前模式 display_meta；值/标签不变）")


def test_resolve_completion_full_token_span_contract():
    """U4：完整 raw + cursor 解析；span 覆盖完整 token，prefix/过滤只看 cursor 前。"""
    from deeparche.core.command_grammar import quote_token
    from deeparche.product.orch.command_completion import resolve_completion
    from deeparche.product.orch.completion_view import CompletionView
    from deeparche.product.orch.workspaces import WorkspaceEntry

    reg = _master_registry()
    path_a = "C:\\中文 路径\\工作区 A"
    path_b = "C:\\A B"
    view = CompletionView.from_mapping({"workspaces": [
        WorkspaceEntry(path=path_b, alias="AB"),
        WorkspaceEntry(path=path_a, alias="中文 别名"),
    ]})

    def non_span(result):
        return (result.mode, result.command, result.position, result.prefix,
                result.rows, result.unknown_command)

    def check(text, cursor):
        new = resolve_completion(text, cursor, reg, view)
        old = resolve_completion(text[:cursor], None, reg, view)
        assert non_span(new) == non_span(old), (
            text, cursor, non_span(new), non_span(old))
        return new

    base = "/workspace use "
    token_a = quote_token(path_a)
    assert token_a.startswith('"') and token_a.endswith('"'), token_a
    full = base + token_a
    start, end = len(base), len(full)

    # 引号/反斜杠字面/中文/空格：cursor 在末尾。
    r_end = check(full, end)
    assert r_end.mode == "args" and r_end.command == "/workspace"
    assert (r_end.token_start, r_end.token_end) == (start, end)
    assert r_end.raw_prefix == token_a
    assert r_end.prefix == path_a
    assert path_a in [row[0] for row in r_end.rows]

    # cursor 在 token 中间：span 仍是完整 token，prefix/过滤只到 cursor。
    zh_at = token_a.index("中文")
    mid_offset = zh_at + len("中文")
    cursor = start + mid_offset
    mid_inner = token_a[1:mid_offset]
    r_mid = check(full, cursor)
    assert (r_mid.token_start, r_mid.token_end) == (start, end)
    assert r_mid.raw_prefix == token_a[:mid_offset]
    assert r_mid.prefix == mid_inner and "中" in r_mid.prefix
    assert "\\" in r_mid.prefix, "反斜杠字面必须保留"
    assert path_a in [row[0] for row in r_mid.rows]

    # cursor 在 token 起点：prefix 为空，span 仍为完整 token。
    r_start = check(full, start)
    assert (r_start.token_start, r_start.token_end) == (start, end)
    assert r_start.raw_prefix == "" and r_start.prefix == ""
    assert path_a in [row[0] for row in r_start.rows]

    # 单引号完整 token。
    single = base + f"'{path_a}'"
    r_single = check(single, len(single))
    assert (r_single.token_start, r_single.token_end) == (start, len(single))
    assert r_single.raw_prefix == f"'{path_a}'"
    assert r_single.prefix == path_a
    assert path_a in [row[0] for row in r_single.rows]

    # 未闭合引号：末尾与中间 cursor 都覆盖完整（到文本末尾）token。
    unclosed = base + f'"{path_a}'
    r_un = check(unclosed, len(unclosed))
    assert (r_un.token_start, r_un.token_end) == (start, len(unclosed))
    assert r_un.raw_prefix == f'"{path_a}'
    assert r_un.prefix == path_a
    assert path_a in [row[0] for row in r_un.rows]
    partial = path_a[:3]
    unclosed_mid = start + 1 + len(partial)
    r_un_mid = check(unclosed, unclosed_mid)
    assert (r_un_mid.token_start, r_un_mid.token_end) == (
        start, len(unclosed))
    assert r_un_mid.prefix == partial
    assert r_un_mid.raw_prefix == f'"{partial}'

    # 多 token：cursor 在第一个参数词中间/末尾，后续 token 不影响 span 与候选。
    rename_base = "/workspace rename "
    multi = f'{rename_base}{token_a} "新 别名"'
    r_multi = check(multi, len(rename_base) + mid_offset)
    assert (r_multi.token_start, r_multi.token_end) == (
        len(rename_base), len(rename_base) + len(token_a))
    assert r_multi.prefix == mid_inner
    assert path_a in [row[0] for row in r_multi.rows]
    r_multi_end = check(multi, len(rename_base) + len(token_a))
    assert (r_multi_end.token_start, r_multi_end.token_end) == (
        len(rename_base), len(rename_base) + len(token_a))
    assert r_multi_end.prefix == path_a

    # 命令名内中间 cursor：命令模式行为/span 保持既有（不误入 args）。
    r_cmd = check(full, len("/wor"))
    assert r_cmd.mode == "command"
    assert (r_cmd.token_start, r_cmd.token_end, r_cmd.raw_prefix) == (0, 0, "")

    # prefix/filter 只看 cursor 前：传入 source/data_for 的文本必须是 cursor 前缀，
    # 不得泄露 cursor 后的完整 token（否则 session view/--file 等会被提前过滤）。
    seen_texts: list[tuple[str, str]] = []

    def _data_for(source, text):
        seen_texts.append((source, text))
        if source == "workspaces":
            return {"workspaces": view.data.get("workspaces", [])}
        return {}

    view_filter = CompletionView(data_for=_data_for)
    multi_cursor = len(rename_base) + mid_offset
    old_multi = resolve_completion(
        multi[:multi_cursor], None, reg, view_filter)
    seen_texts.clear()
    new_multi = resolve_completion(multi, multi_cursor, reg, view_filter)
    assert non_span(new_multi) == non_span(old_multi)
    assert seen_texts and all(
        text == multi[:multi_cursor] for _, text in seen_texts), seen_texts
    print("✅ 完整 raw token span 契约（引号/反斜杠/中文/空格/多token/未闭合/光标中间与末尾）")


def test_path_completion_quote_and_rebind():
    """OUT-424：含空格路径插入自动引号；/cd 重装配后 resume 候选跟随新 mgr。"""
    import tempfile

    from prompt_toolkit.document import Document
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.workspaces import WorkspaceEntry

    reg = _master_registry()
    old = FileSessionStore(sessions_dir=tempfile.mkdtemp(prefix="cmpl_old_"))
    new = FileSessionStore(sessions_dir=tempfile.mkdtemp(prefix="cmpl_new_"))
    write_event_session(old, "ses_old", "sys",
                        [{"role": "user", "content": "old"}])
    write_event_session(new, "ses_new", "sys",
                        [{"role": "user", "content": "new"}])
    c = DeepArcheCompleter(
        old, make_providers(), lambda: "mimo",
        workspaces_getter=lambda: [
            WorkspaceEntry(path=r"C:\A B", alias="AB"),
            WorkspaceEntry(path=r"C:\A", alias="A")],
        config_getter=lambda kind="deeparche": {
            "config_backups": [("perm.bak" if kind == "permissions"
                               else "main.bak")]},
        registry_getter=lambda: reg)
    items = list(c.get_completions(Document("/workspace use "), None))
    path_items = [it for it in items if "A B" in it.text]
    assert path_items, [it.text for it in items]
    assert path_items[0].text == r'"C:\A B"', path_items[0].text
    assert "C:\\A B" in str(path_items[0].display_text), path_items[0].display_text
    cases = [
        ("/workspace use C:", -2),
        ('/workspace use "C:', -3),
        ('/workspace use "C:\\A B', -len('"C:\\A B')),
        ('/workspace use "C:\\A B"', -len('"C:\\A B"')),
    ]
    for text, pos in cases:
        got = [it for it in c.get_completions(Document(text), None)
               if it.text == r'"C:\A B"']
        assert got and got[0].start_position == pos, (
            text, pos, [(it.text, it.start_position) for it in got])
    # 完成引用后再打空格：该命令已无下一位候选，不得再插入一份。
    assert not [it for it in c.get_completions(
        Document('/workspace use "C:\\A B" '), None)
        if it.text == r'"C:\A B"']
    no_space = [it for it in c.get_completions(Document("/workspace use "), None)
                if it.text == r"C:\A"]
    assert no_space and no_space[0].start_position == 0, no_space
    perm = {it.text for it in c.get_completions(
        Document("/config --file permissions restore "), None)}
    main = {it.text for it in c.get_completions(Document("/config restore "), None)}
    assert perm == {"perm.bak"} and main == {"main.bak"}, (perm, main)
    old_items = {it.text for it in c.get_completions(
        Document("/sessions resume main "), None)}
    assert "ses_old" in old_items, old_items
    c.rebind(session_mgr=new)
    new_items = {it.text for it in c.get_completions(
        Document("/sessions resume main "), None)}
    assert "ses_new" in new_items and "ses_old" not in new_items, new_items
    print("✅ 路径补全引号插入 + rebind 后 /sessions resume 候选来自新 session_mgr")


def test_revert_completion():
    """/sessions revert 补全：scope-first + undo all + event_id/标签候选。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    reg = ToolRegistry()
    register_commands(reg)
    event_rows = [
        ("evt-aaaa1111", "evt-aaaa user: hello", "seq 1 · user"),
        ("evt-bbbb2222", "evt-bbbb user: next", "seq 3 · user"),
    ]
    c = DeepArcheCompleter(None, make_providers(), lambda: "mimo",
                           checkpoint_getter=lambda: {
                               "points": [{"label": "v1", "hash": "x"}, {"label": "v2", "hash": "y"}],
                               "revert_stack": [{"point": 5}, {"point": 3}],
                           },
                           event_ids_getter=lambda: event_rows,
                           registry_getter=lambda: reg)
    items = list(c.get_completions(Document("/sessions revert "), None))
    assert [it.text for it in items] == [
        "status", "undo", "context", "both", "files"], [it.text for it in items]
    modes = {it.text: str(it.display_meta) for it in items}
    assert modes["status"], modes
    scopes = list(c.get_completions(
        Document("/sessions revert both "), None))
    assert [it.text for it in scopes] == ["event", "turn", "checkpoint"], \
        [it.text for it in scopes]
    # turn：轮数 1..5
    targets = list(c.get_completions(
        Document("/sessions revert context turn "), None))
    assert [it.text for it in targets] == ["1", "2", "3", "4", "5"], \
        [it.text for it in targets]
    # event：可见安全 event_id；checkpoint：标签；undo：1..min(栈深,10)+all
    evs = list(c.get_completions(
        Document("/sessions revert context event "), None))
    assert [it.text for it in evs] == [v for v, _l, _f in event_rows], \
        [it.text for it in evs]
    assert all("seq " in str(it.display_meta) for it in evs)
    labels = list(c.get_completions(
        Document("/sessions revert files checkpoint "), None))
    assert [it.text for it in labels] == ["v1", "v2"], [it.text for it in labels]
    undos = list(c.get_completions(Document("/sessions revert undo "), None))
    assert [it.text for it in undos] == ["1", "2", "all"], \
        [it.text for it in undos]
    assert all("撤销" in str(it.display_meta) for it in undos)
    assert list(c.get_completions(
        Document("/sessions revert status "), None)) == []
    # 过滤：scope 位只出 scope；checkpoint 位过滤标签
    assert [it.text for it in c.get_completions(
        Document("/sessions revert con"), None)] == ["context"]
    items2 = list(c.get_completions(
        Document("/sessions revert both checkpoint v"), None))
    assert sorted(it.text for it in items2) == ["v1", "v2"]
    # 旧顺序（目标在 scope 前）不再有候选
    assert list(c.get_completions(
        Document("/sessions revert event "), None)) == []
    assert list(c.get_completions(
        Document("/sessions revert turn 1 "), None)) == []
    # fork：唯一子命令 event；event 位复用可见安全 event_id
    forks = list(c.get_completions(Document("/sessions fork "), None))
    assert [it.text for it in forks] == ["event"], [it.text for it in forks]
    fork_events = list(c.get_completions(
        Document("/sessions fork event "), None))
    assert [it.text for it in fork_events] == [v for v, _l, _f in event_rows]
    # 旧 /revert 命令已删除：不再有候选/解析
    assert list(c.get_completions(Document("/revert "), None)) == []


def test_visible_event_rows_filters_unsafe_events():
    """event_ids 数据源：仅可见 user turn start；排除 assistant/tool/control。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.cli.input_stack import visible_event_rows

    ctx = ContextManager("SYS")
    u1 = ctx.add_user("hello")
    tool_call = ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="fake_read",
        tool_arguments={"path": "a.txt"})]))
    tool_result = ctx.add_tool_result("c1", "fake_read", "ok")
    if tool_result is None:
        tool_result = ctx.events[-1]
    final = ctx.add_assistant(Turn(
        role="assistant", parts=[Part(type="text", text="done")]))
    u2 = ctx.add_user("next")
    rows = visible_event_rows(ctx.events)
    ids = [row[0] for row in rows]
    assert ids == [u1.event_id, u2.event_id], ids
    assert final.event_id not in ids, "assistant final 不是独立回滚坐标"
    assert tool_call.event_id not in ids, "assistant tool_call（residual）不得补全"
    assert tool_result.event_id not in ids, "tool result 不得补全"
    assert all("user" in row[1] for row in rows)
    assert all("· user" in row[2] for row in rows)
    assert len(visible_event_rows(ctx.events, limit=1)) == 1
    # reset 后旧事件不可见 ⇒ 无候选
    ctx.reset_with_turns([])
    assert visible_event_rows(ctx.events) == []
    print("✅ event_ids 数据源（可见安全过滤 + 上限 + reset 后不可见）")


def test_visible_event_page_pagination():
    """event target 分页：limit/before_seq/has_more/next_before_seq；非法拒绝。"""
    from deeparche.core.context import ContextManager
    from deeparche.product.orch.completion_view import (
        visible_event_page, visible_event_rows)

    ctx = ContextManager("SYS")
    users = [ctx.add_user(f"u{i}") for i in range(1, 6)]
    full_ids = [ev.event_id for ev in users]
    seqs = [int(ev.seq) for ev in users]

    page = visible_event_page(ctx.events, limit=2)
    assert [row[0] for row in page["rows"]] == full_ids[-2:], page
    assert page["has_more"] is True, page
    assert page["next_before_seq"] == seqs[-2], page

    older = visible_event_page(
        ctx.events, limit=2, before_seq=page["next_before_seq"])
    assert [row[0] for row in older["rows"]] == full_ids[1:3], older
    assert older["has_more"] is True, older
    assert older["next_before_seq"] == seqs[1], older

    first = visible_event_page(
        ctx.events, limit=2, before_seq=older["next_before_seq"])
    assert [row[0] for row in first["rows"]] == full_ids[:1], first
    assert first["has_more"] is False, first
    assert first["next_before_seq"] is None, first

    all_page = visible_event_page(ctx.events)
    assert [row[0] for row in all_page["rows"]] == full_ids, all_page
    assert all_page["has_more"] is False, all_page
    assert all_page["next_before_seq"] is None, all_page
    for bad in (0, -1, 501, True, "x"):
        try:
            visible_event_page(ctx.events, limit=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 limit 未拒绝: {bad!r}")
    for bad_cursor in (-1, True, "x"):
        try:
            visible_event_page(ctx.events, before_seq=bad_cursor)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 before_seq 未拒绝: {bad_cursor!r}")
    # 兼容：旧入口复用同一分页实现
    assert visible_event_rows(ctx.events, limit=2) == page["rows"]
    assert visible_event_rows(ctx.events) == all_page["rows"]
    print("✅ event target 分页（limit=2 游标翻页 + 非法参数拒绝）")


def test_event_ids_getter_harness_wiring():
    """真实 `_event_ids_getter(env)` 接线：control.event_targets → completer。"""
    from types import SimpleNamespace

    from prompt_toolkit.document import Document

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.cli.repl import _event_ids_getter
    from deeparche.product.harness import (
        EntityPageMeta, PageCursor, PageResult, TargetRow)

    rows = [
        ("evt-aaaa1111", "evt-aaaa user: hello", "seq 1 · user"),
        ("evt-bbbb2222", "evt-bbbb user: next", "seq 3 · user"),
    ]
    calls: list[tuple[int, object]] = []

    def _targets(rows, *, has_more=False, next_seq=None):
        cursor = (PageCursor(kind="seq", value=next_seq, direction="backward")
                  if next_seq is not None else None)
        return PageResult(
            items=tuple(TargetRow(event_id=e, label=label, footer=footer)
                        for e, label, footer in rows),
            page=EntityPageMeta(
                kind="entity", has_more=has_more, next_cursor=cursor))

    class _Control:
        def event_targets(self, *, limit=100, before_seq=None):
            calls.append((limit, before_seq))
            return _targets(rows)

    env = SimpleNamespace(control=_Control())
    assert _event_ids_getter(env) == rows
    assert calls == [(500, None)], calls

    reg = ToolRegistry()
    register_commands(reg)
    c = DeepArcheCompleter(
        None, make_providers(), lambda: "mimo",
        event_ids_getter=lambda: _event_ids_getter(env),
        registry_getter=lambda: reg)
    fork = [it.text for it in c.get_completions(
        Document("/sessions fork event "), None)]
    revert = [it.text for it in c.get_completions(
        Document("/sessions revert both event "), None)]
    expected = [value for value, _label, _footer in rows]
    assert fork == expected, fork
    assert revert == expected, revert

    class _Broken:
        def event_targets(self, **_kwargs):
            raise RuntimeError("harness down")

    assert _event_ids_getter(SimpleNamespace(control=_Broken())) == []
    assert _event_ids_getter(SimpleNamespace(control=None)) == []

    newer = [
        ("evt-cccc3333", "evt-cccc user: newer", "seq 5 · user"),
        ("evt-dddd4444", "evt-dddd user: newest", "seq 7 · user"),
    ]
    older = rows
    paged_calls: list[tuple[int, object]] = []

    class _Paged:
        def event_targets(self, *, limit=100, before_seq=None):
            paged_calls.append((limit, before_seq))
            if before_seq is None:
                return _targets(newer, has_more=True, next_seq=5)
            return _targets(older)

    assert _event_ids_getter(SimpleNamespace(control=_Paged())) == [
        *older, *newer]
    assert paged_calls == [(500, None), (500, 5)], paged_calls
    print("✅ 真实 event_ids getter 接线（显式分页循环/异常空候选）")


def test_thinking_display_completion():
    """/thinking 空格 → 档位；/display 空格 → 模式。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    c = DeepArcheCompleter(None, make_providers(), lambda: "mimo", efforts=("low", "high"))
    items = list(c.get_completions(Document("/thinking "), None))
    assert [it.text for it in items] == ["low", "high"]
    items2 = list(c.get_completions(Document("/display "), None))
    from deeparche.product.cli.display_state import DISPLAY_MODES
    assert [it.text for it in items2] == list(DISPLAY_MODES), \
        "补全候选应与 /display 的校验词表**同一常量**（单源）"


def test_feishu_target_projection_refreshes_without_reassembly():
    """#6：补全投影读取同一来源 TOML；stamp 缓存；enabled=false 排除。"""
    from unittest import mock
    from deeparche.product.cli import repl
    from deeparche.product.cli.repl import feishu_target_name_projection

    work = Path(tempfile.mkdtemp(prefix="fs_cmpl_"))
    cfg_dir = work / ".deeparche"
    cfg_dir.mkdir()
    toml = cfg_dir / "deeparche.toml"

    def write(extra: str = "") -> None:
        toml.write_text(
            "[tools.feishu_notify.targets.team]\n"
            "kind = \"chat\"\n"
            "id = \"${FEISHU_TEAM_CHAT_ID}\"\n"
            "label = \"团队\"\n"
            "[tools.feishu_notify.targets.off]\n"
            "kind = \"chat\"\n"
            "id = \"${FEISHU_OFF_CHAT_ID}\"\n"
            "label = \"禁用\"\n"
            "enabled = false\n" + extra, encoding="utf-8")

    write()
    fallback_calls: list[int] = []
    proj = feishu_target_name_projection(
        work, lambda: fallback_calls.append(1) or ["fallback"])
    with mock.patch.object(repl, "load_toml", wraps=repl.load_toml) as load:
        assert proj() == ["team"]
        assert proj() == ["team"]
        assert load.call_count == 1, "stamp 未变应使用缓存"
        write("\n[tools.feishu_notify.targets.new]\n"
              "kind = \"user\"\nid = \"${FEISHU_NEW_USER_ID}\"\n"
              "label = \"新用户\"\n")
        assert proj() == ["team", "new"], "配对写 TOML 后投影应立即可见"
        assert load.call_count == 2, "stamp 变化应重读"
    assert fallback_calls == [], "文件可读时不应回退"
    assert "off" not in proj()
    # 文件不可读 → fallback（不得抛异常阻断输入）
    with mock.patch.object(repl, "config_write_target",
                           return_value=str(work / "missing.toml")):
        assert proj() == ["fallback"]
    print("✅ 飞书 target 补全投影（同源 TOML / stamp 缓存 / disabled 排除 / 回退）")


def test_feishu_projection_parse_failure_falls_back_and_recovers():
    """非法 TOML 回退旧快照；合法空配置返回 []；修复后可重新读取。"""
    from deeparche.product.cli.repl import feishu_target_name_projection

    work = Path(tempfile.mkdtemp(prefix="fs_cmpl_bad_"))
    cfg_dir = work / ".deeparche"
    cfg_dir.mkdir()
    toml = cfg_dir / "deeparche.toml"
    fallback_calls: list[int] = []

    def fallback() -> list[str]:
        fallback_calls.append(1)
        return ["fallback"]

    proj = feishu_target_name_projection(work, fallback)
    toml.write_text(
        "[tools.feishu_notify.targets.team]\n"
        "kind = \"chat\"\nid = \"${FEISHU_TEAM_CHAT_ID}\"\nlabel = \"团队\"\n",
        encoding="utf-8")
    assert proj() == ["team"]

    toml.write_text("[tools.feishu_notify\nbroken", encoding="utf-8")
    assert proj() == ["fallback"], "非法 TOML 应回退旧快照"
    assert fallback_calls == [1]

    # 解析失败不得缓存成空列表；修复后下一次应重读
    toml.write_text("[tools.feishu_notify]\n", encoding="utf-8")
    assert proj() == [], "合法空配置应返回 []，不是 fallback"
    assert fallback_calls == [1]

    toml.write_text(
        "[tools.feishu_notify.targets.recovered]\n"
        "kind = \"user\"\nid = \"${FEISHU_RECOVERED_USER_ID}\"\nlabel = \"恢复\"\n",
        encoding="utf-8")
    assert proj() == ["recovered"], "修复后应重新读取"
    print("✅ 投影非法 TOML 回退 / 空配置 [] / 修复重读")


def test_help_covers_all_commands():
    """P2（R4 2026-09-25）：/help **入注册表**——三端同源 + 补全清单一致。

    此前 /help 是 CLI 展示本地命令（print_help）——WebUI/`--exec` 未知命令。
    现由 `actions.base.cmd_help` 单源渲染（注册表 + CLI 本地段），本测试锁定：
    /help 在注册表内、输出覆盖注册表全部命令与 CLI 本地命令、补全清单同源。
    """
    from types import SimpleNamespace

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.commands import LOCAL_COMMANDS
    from deeparche.product.orch.actions.base import cmd_help

    reg = ToolRegistry()
    register_commands(reg)
    assert "/help" in reg.command_names(), "/help 应入命令注册表（三端同源）"
    out_lines: list[str] = []
    ctx = SimpleNamespace(master_tools=reg, local_commands=dict(LOCAL_COMMANDS),
                          emit=lambda text, level="info": out_lines.append(text))
    cmd_help(ctx, "")                      # CLI 形态（含本地段）
    out = "\n".join(out_lines)
    for name in list(reg.command_names()):
        assert name in out, f"帮助缺注册表命令: {name}"
    for name in list(LOCAL_COMMANDS):
        assert name in out, f"帮助缺本地命令: {name}"
    import deeparche.product.cli.main as cli_main
    for name in cli_main._all_command_names(reg):
        assert name in out, f"补全清单命令未在帮助中: {name}"
    # WebUI/--exec 形态（无本地段）——注册表命令仍在
    out2: list[str] = []
    ctx2 = SimpleNamespace(master_tools=reg, local_commands={},
                           emit=lambda text, level="info": out2.append(text))
    cmd_help(ctx2, "")
    out2_text = "\n".join(out2)
    assert "/help" in out2_text and "/cost" in out2_text, out2_text
    assert "本地命令" not in out2_text, "无本地表时不应出现本地段"
    print("✅ /help 三端同源（注册表 + CLI 本地段 + 补全清单一致）")


def test_help_single_command_detail_and_unknown():
    """`/help <命令>` 单命令详情 + 未知命令可见提示（子菜单补齐 2026-10-17）。

    判据（每条都是"用户会踩"的路）：
    - `/help /max-turns` ⇒ **只**该命令的 help 行 + 参数候选清单（固定词表源列出
      其候选——用户不必先记住 `0/10/20/50/100` 再敲）；
    - 命令名**不带 `/` 也接受**（手打习惯；Tab 补全才带 `/`）；
    - 未知命令 ⇒ **可见提示**（不静默，且指向 `/help`）；
    - 详情模式**不**顺带打全量清单（否则与无参路径无法区分）。
    """
    from types import SimpleNamespace

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.orch.actions.base import cmd_help
    # 候选域模块装载（`/help` 用 `sys.modules` 取固定词表——本模块不 import 它，
    # 避免环；真实 CLI 补全器早已装载 ⇒ 本行只是把该前提钉在测试里）
    from deeparche.product.orch.command_args import STATIC_ARGS

    reg = ToolRegistry()
    register_commands(reg)
    out: list[str] = []
    ctx = SimpleNamespace(master_tools=reg, local_commands={},
                          emit=lambda text, level="info": out.append(text))

    cmd_help(ctx, "/max-turns")
    text = "\n".join(out)
    assert "/max-turns" in text, text
    for value, label, _footer in STATIC_ARGS["max_turns_args"]:
        assert value in text, f"详情应列出候选值 {value!r}：{text}"
        assert label in text, f"详情应列出候选 label {label!r}：{text}"
    assert "/cost" not in text, f"详情模式不应带全量清单：{text}"

    out.clear()
    cmd_help(ctx, "max-turns")                   # 不带 / 前缀同样接受
    assert "/max-turns" in "\n".join(out), out

    out.clear()
    cmd_help(ctx, "/nope")
    text = "\n".join(out)
    assert "未知命令: /nope" in text and "/help 查看全部" in text, text
    print("✅ /help <命令>（单命令详情 + 候选清单 + 无 / 前缀 + 未知命令可见）")


def test_command_directory_runtime_single_source():
    """R3（2026-12-08）：启动台/补全命令集合 = 运行时 scoped registry 投影。

    旧实现有**第二份** display registry（`_build_display_registry` 自建
    `ToolRegistry` + `register_commands`）⇒ 启动台标语/补全清单**看不到**
    随工具族注册的命令（`/tools` `/skills` `/persistent` `/subagent`
    `/goal` `/todo` `/notices` `/mcp` `/code_index` `/feishu`）。

    现单源：`CommandDirectory.from_capabilities(control.capabilities())`，
    即 `ProductRuntime.tools`（scoped registry，与命令分发同一对象）的
    只读投影 + `cli/commands.LOCAL_COMMANDS`。本测试锁死三点：
    1. 目录与真实会话能力投影一致（不是自建表）；
    2. 10 条工具自带命令全部可见；
    3. 目录是只读的（没有 add/unregister/execute 入口）。
    """
    import tempfile

    from deeparche.product.harness import HarnessService
    from deeparche.product.cli.commands import LOCAL_COMMANDS
    from deeparche.product.cli.input_stack import CommandDirectory
    from deeparche.tests._config_fixture import write_config

    tool_owned = ("/tools", "/skills", "/persistent", "/subagent",
                  "/goal", "/todo", "/notices", "/mcp", "/code_index",
                  "/feishu")
    work = tempfile.mkdtemp(prefix="cmd_dir_")
    write_config(
        work, "deeparche.toml",
        '[agent]\nprovider = "b"\n'
        '[providers.b]\nbase_url = "https://b.example.com"\n'
        'api_key = "kb"\nmodels = ["mb"]\ndefault_model = "mb"\n',
        encoding="utf-8")
    service = HarnessService(work)
    handle = service.session.create(work)
    try:
        caps = service.capabilities(handle)
        expected = {str(getattr(row, "name", ""))
                    for row in (caps.commands or ())}
        directory = CommandDirectory.from_capabilities(caps)
    finally:
        service.session.close(handle)

    names = set(directory.command_names())
    assert names == expected, (
        f"目录必须等于运行时能力投影（缺 {sorted(expected - names)} / "
        f"多 {sorted(names - expected)}）")
    for name in tool_owned:
        assert name in names, f"工具自带命令未进入目录: {name}"
    for name in LOCAL_COMMANDS:
        assert name in set(LOCAL_COMMANDS), name
    # 只读：无注册/执行面（执行只走 Harness CommandService）
    for forbidden in ("add_command", "unregister_command", "execute",
                      "dispatch"):
        assert not hasattr(directory, forbidden), (
            f"命令目录不得暴露 {forbidden}（第二执行/注册面）")
    assert directory.find_command("/tools") is not None
    assert directory.find_command("/nope") is None
    print(f"✅ 命令目录单源（运行时投影 {len(names)} 条 + LOCAL "
          f"{len(LOCAL_COMMANDS)} 条；10 条工具命令全在；目录只读）")


def test_harness_candidates_used_for_business_args():
    """方案 B：业务命令参数/子命令消费 Harness 最终候选（不再二次引号）。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    calls: list[tuple[str, int]] = []
    payload = {
        "mode": "args", "command": "/workspace", "position": 0,
        "prefix": "C:", "unknown_command": False,
        "token_start": len("/workspace use "),
        "token_end": len("/workspace use C:"),
        "raw_prefix": "C:",
        "candidates": [
            {"value": r'"C:\A B"', "label": r"C:\A B", "detail": "目录"},
        ],
    }

    def _getter(text, cursor):
        calls.append((text, cursor))
        return payload

    c = DeepArcheCompleter(
        None, {}, lambda: "", candidates_getter=_getter,
        workspaces_getter=lambda: ["LOCAL-ONLY"])
    text = "/workspace use C:"
    items = list(c.get_completions(Document(text), None))
    assert calls == [(text, len(text))], calls
    assert [(it.text, it.start_position) for it in items] == [
        (r'"C:\A B"', -2)], [(it.text, it.start_position) for it in items]
    # API 已应用 quote_token：不得二次加引号。
    assert items[0].text == r'"C:\A B"'
    assert items[0].display_text == r"C:\A B"
    assert items[0].display_meta_text == "目录"
    # 空 token：回退 raw_prefix 长度（此处 0）。
    payload.update(token_start=len("/workspace use "),
                   token_end=len("/workspace use "), raw_prefix="",
                   candidates=[{"value": "demo", "label": "demo",
                                "detail": ""}])
    items2 = list(c.get_completions(
        Document("/workspace use "), None))
    assert [(it.text, it.start_position) for it in items2] == [
        ("demo", 0)], [(it.text, it.start_position) for it in items2]
    # 空 dict 是**有效结果**：使用空候选，不静默回退第二数据源。
    from deeparche.product.orch.workspaces import WorkspaceEntry
    c_empty = DeepArcheCompleter(
        None, {}, lambda: "",
        candidates_getter=lambda text, cursor: {},
        workspaces_getter=lambda: [
            WorkspaceEntry(path=r"C:\local-only", alias="local")])
    assert list(c_empty.get_completions(
        Document("/workspace use "), None)) == []
    print("✅ 业务命令参数补全 = Harness 最终候选（不二次引号；token span 正确）")


def test_harness_candidates_middle_cursor_replaces_full_token():
    """方案 B：API 返回完整 token_end，CLI 直接消费 span（不再自算 tokenizer）。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.main import DeepArcheCompleter

    value = r'"C:\A B"'
    text = '/workspace use "C:\\A B"'
    cursor = len('/workspace use "C:\\A')
    payload = {
        "mode": "args", "command": "/workspace", "position": 0,
        "prefix": r'C:\A', "token_start": len("/workspace use "),
        "token_end": len(text), "raw_prefix": r'"C:\A',
        "candidates": [{"value": value, "label": r"C:\A B",
                        "detail": "目录"}],
    }
    c = DeepArcheCompleter(
        None, {}, lambda: "",
        candidates_getter=lambda text, cursor: payload)
    items = list(c.get_completions(
        Document(text, cursor_position=cursor), None))
    assert [it.text for it in items] == [value]
    assert items[0].start_position == -len(value), (
        items[0].start_position, "中间光标必须按完整 raw token span 替换")
    print("✅ Harness 候选中间光标替换完整 raw token（直接消费 API span）")


def test_local_command_completion_skips_harness_candidates():
    """CLI 本地命令仍走 LOCAL_SPECS/resolver（不触达 Harness 候选）。"""
    from prompt_toolkit.document import Document
    from deeparche.product.cli.display_state import DISPLAY_MODES
    from deeparche.product.cli.main import DeepArcheCompleter

    calls: list[tuple[str, int]] = []

    def _getter(text, cursor):
        calls.append((text, cursor))
        return {"mode": "args", "prefix": "",
                "candidates": [{"value": "HARNESS", "label": "HARNESS",
                                "detail": ""}]}

    c = DeepArcheCompleter(None, {}, lambda: "", candidates_getter=_getter)
    items = list(c.get_completions(Document("/display "), None))
    assert [it.text for it in items] == list(DISPLAY_MODES), items
    assert calls == [], calls
    # 命令名补全（单 token）同样不触达 Harness。
    names = list(c.get_completions(Document("/cle"), None))
    assert "/clear" in [it.text for it in names], names
    assert calls == [], calls
    print("✅ 本地命令/命令名补全不走 Harness 候选")


def test_no_candidates_getter_falls_back_to_local_resolver():
    """candidates_getter=None：保持既有 grammar resolver 行为。"""
    from prompt_toolkit.document import Document
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.main import DeepArcheCompleter
    from deeparche.product.orch.workspaces import WorkspaceEntry

    reg = ToolRegistry()
    register_commands(reg)
    c = DeepArcheCompleter(
        None, {}, lambda: "", registry_getter=lambda: reg,
        workspaces_getter=lambda: [
            WorkspaceEntry(path=r"C:\ws-demo", alias="demo")])
    values = [it.text for it in c.get_completions(
        Document("/workspace use "), None)]
    assert values == [r"C:\ws-demo"], values
    print("✅ candidates_getter=None → 本地 resolver 回退（既有行为）")


def test_path_completion_stays_local_with_harness_candidates():
    """路径补全（/cd、/workspace add）不交 Harness（无目录扫描数据）。"""
    from prompt_toolkit.document import Document
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.main import DeepArcheCompleter

    calls: list[str] = []

    def _getter(text, cursor):
        calls.append(text)
        return {"mode": "args", "prefix": "", "raw_prefix": "",
                "token_start": 0, "token_end": 0, "candidates": []}

    reg = ToolRegistry()
    register_commands(reg)
    tmp = Path(tempfile.mkdtemp(prefix="cmpl_path_route_"))
    (tmp / "alpha").mkdir()
    c = DeepArcheCompleter(
        None, {}, lambda: "", work_dir=str(tmp),
        registry_getter=lambda: reg, candidates_getter=_getter)
    cd_items = [it.text for it in c.get_completions(
        Document(f"/cd {tmp}{os.sep}"), None)]
    assert any("alpha" in value for value in cd_items), cd_items
    add_items = [it.text for it in c.get_completions(
        Document(f"/workspace add {tmp}{os.sep}"), None)]
    assert any("alpha" in value for value in add_items), add_items
    assert calls == [], calls
    print("✅ 路径补全保持 CLI 本地扫描（不触达 Harness）")


def test_help_command_names_stay_local_with_harness_candidates():
    """`/help <命令>` 候选含 CLI 本地命令（本地 resolver 超集，不交 Harness）。"""
    from prompt_toolkit.document import Document
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli.main import DeepArcheCompleter

    calls: list[str] = []

    def _getter(text, cursor):
        calls.append(text)
        return {"mode": "args", "prefix": "/", "raw_prefix": "/",
                "token_start": 0, "token_end": 1,
                "candidates": [{"value": "/HARNESS", "label": "/HARNESS",
                                "detail": ""}]}

    reg = ToolRegistry()
    register_commands(reg)
    c = DeepArcheCompleter(
        None, {}, lambda: "", registry_getter=lambda: reg,
        candidates_getter=_getter)
    values = [it.text for it in c.get_completions(
        Document("/help /"), None)]
    assert "/clear" in values, values
    assert "/workspace" in values, values
    assert "/HARNESS" not in values, values
    assert calls == [], calls
    print("✅ /help 命令名候选保持本地（含 CLI 本地命令；不触达 Harness）")


def test_path_completion_60_dirs_and_500_limit():
    """路径补全：60 个目录全部出现；上限 500（只列目录）。"""
    from prompt_toolkit.document import Document

    from deeparche.product.cli.main import DeepArcheCompleter

    tmp = tempfile.mkdtemp(prefix="cmpl_path_many_")
    try:
        for i in range(60):
            Path(tmp, f"dir{i:02d}").mkdir()
        c = DeepArcheCompleter(None, {}, lambda: "", work_dir=tmp)
        base = Path(tmp).as_posix() + "/"
        first = [it.text for it in c.get_completions(
            Document(f"/cd {base}"), None)]
        assert len(first) == 60, (len(first), first[:5])
        expected_first = {f"{base}dir{i:02d}/" for i in range(60)}
        assert set(first) == expected_first, first[:5]

        # 超过上限：只保留前 500 个目录（排序稳定），不截断到旧的 50。
        for i in range(60, 520):
            Path(tmp, f"dir{i:03d}").mkdir()
        capped = [it.text for it in c.get_completions(
            Document(f"/cd {base}"), None)]
        assert len(capped) == DeepArcheCompleter._PATH_ROW_LIMIT == 500, \
            len(capped)
        expected_all = ({f"{base}dir{i:02d}/" for i in range(60)}
                        | {f"{base}dir{i:03d}/" for i in range(60, 520)})
        assert len(set(capped)) == 500, len(set(capped))
        assert all(text in expected_all for text in capped), capped[:5]
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    print("✅ 路径补全 60 目录完整 + 500 上限（只列目录）")


def test_real_cli_assembly_candidates_complete_and_cached():
    """真实 CLI 装配：`_setup_prompt_stack` + `CliControl` 业务候选。

    覆盖：event 候选完整（160）、`/t` 25+、`/sessions` 候选 TTL 命中、
    event 候选完整 rows 缓存命中（屏蔽完整事件源仍可补全）。
    """
    import types
    from types import SimpleNamespace

    from prompt_toolkit.document import Document

    import deeparche.product.api.runtime as runtime_mod
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.cli import repl as repl_mod
    from deeparche.product.cli.control import CliControl
    from deeparche.product.cli.history import OutputHistory
    from deeparche.tests._config_fixture import write_config
    from deeparche.tests._test_bootstrap import scoped_user_config, scratch_path

    work = scratch_path("cmpl_real_cli_")
    write_config(work, "deeparche.toml",
                 '[providers.p]\nname = "p"\n'
                 'base_url = "https://example.invalid/v1"\n'
                 'api_key = "k"\ndefault_model = "m"\n',
                 encoding="utf-8")

    class _FakeSession:
        def __init__(self, **kwargs):
            self.history = kwargs.get("history")
            self.default_buffer = None

    old_session = repl_mod.PromptSession
    repl_mod.PromptSession = _FakeSession
    try:
        with scoped_user_config(prefix="cmpl_real_home_"):
            ctl = CliControl(work)
            ctl.start()
            try:
                runtime = ctl.service._runtime(ctl.handle)
                ctx = runtime.components.context
                seeded = [ctx.add_user(f"u{i:03d}").event_id
                          for i in range(160)]
                hist = OutputHistory()
                for i in range(25):
                    hist.add("tool_result", f"row {i}")
                reg = ToolRegistry()
                register_commands(reg)
                env = SimpleNamespace(
                    control=ctl, work_dir=work, toml_config={}, history=hist,
                    command_registry=reg, input_history=None,
                    providers_map={}, startup=SimpleNamespace(provider=""))
                repl_mod._setup_prompt_stack(env)
                assert env.completer is not None, "真实装配必须产出补全器"

                def complete(text):
                    return [it.text
                            for it in env.completer.get_completions(
                                Document(text), None)]

                # event 候选走 Harness 完整 rows（不是本地候选面）。
                for text in ("/sessions fork event ",
                             "/sessions revert both event "):
                    values = complete(text)
                    assert values == seeded, (text, len(values))

                # 缓存命中：屏蔽完整事件源后仍返回同一完整候选。
                def _boom():
                    raise RuntimeError("cache miss: full events reloaded")

                runtime._full_events = _boom
                try:
                    assert complete("/sessions fork event ") == seeded
                finally:
                    del runtime._full_events

                # /approval mode：当前生效 mode 经 CLI display_meta 标记 "*"。
                mode_items = list(env.completer.get_completions(
                    Document("/approval mode "), None))
                mode_meta = {
                    item.text: "".join(text for _style, text
                                       in item.display_meta)
                    for item in mode_items}
                assert mode_meta["full"] == (
                    "* 完全权限（不弹审批；显式 deny 仍拒绝）"), mode_meta
                for value, meta in mode_meta.items():
                    assert (meta.startswith("* ")) == (value == "full"), (
                        value, meta)
                for item in mode_items:
                    assert "*" not in item.text
                    assert "*" not in "".join(
                        text for _style, text in item.display)

                # /t：OutputHistory 全部条目（25+）均可补全。
                t_values = complete("/t ")
                assert "all" in t_values, t_values
                entry_ids = [str(e.entry_id) for e in hist.get_all()]
                assert len(entry_ids) == 25
                assert set(entry_ids).issubset(set(t_values)), t_values

                # /sessions 候选 TTL：真实装配下两次补全只扫描一次。
                mgr = runtime.session_mgr
                real_list = mgr.list_sessions
                calls = {"n": 0}

                def _counted():
                    calls["n"] += 1
                    return real_list()

                mgr.list_sessions = _counted
                clock = {"t": 1000.0}
                orig_time = runtime_mod.time
                runtime_mod.time = types.SimpleNamespace(
                    monotonic=lambda: clock["t"])
                try:
                    complete("/sessions show ")
                    complete("/sessions show ")
                    assert calls["n"] == 1, calls
                    clock["t"] += 1.1      # 越过 1.0s TTL
                    complete("/sessions show ")
                    assert calls["n"] == 2, calls
                finally:
                    runtime_mod.time = orig_time
                    mgr.list_sessions = real_list
            finally:
                ctl.close()
    finally:
        repl_mod.PromptSession = old_session
    print("✅ 真实 CLI 装配：160 event 候选 + /t 25 + sessions TTL + 缓存命中")


if __name__ == "__main__":
    setup_stdout()
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"补全测试: {len(fns) - failed}/{len(fns)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"补全测试全部通过 ✅（{len(fns)} 项）")


