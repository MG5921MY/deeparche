"""命令参数候选源 —— 契约不变式（P1-1，2026-10-12）。

为什么需要：候选源是"命令 → 候选"链路的**唯一词表**（`product/orch/command_args.py`）；
它的值域（`SOURCES`）与实现（`STATIC_ARGS` + 动态分支）一旦脱钩，就会**静默失效**
（源名拼错 ⇒ `resolve_args` 走兜底返回空 ⇒ 补全无声消失）。本测试把不变式钉住：

1. **`STATIC_ARGS` 的键 ⊆ `SOURCES`**——加了词表忘加值域 ⇒ 红；
2. `SOURCES` 无重复、无空串、含 `"none"`（"该位无候选"的合法值）；
3. `resolve_args` 对未知源/`none`/缺数据 ⇒ **空列表**（既有静默降级语义锁定，
   防将来有人改成抛异常 ⇒ 补全链路崩）；
4. `STATIC_ARGS` 的结构健全（value/label/footer 三件套非空、同源内 value 不重复）。

运行：`python tests/test_command_args.py`
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.product.orch.command_args import (  # noqa: E402
    SOURCES,
    STATIC_ARGS,
    resolve_args,
)


def test_static_args_within_sources():
    """**值域完备（核心不变式）**：固定词表源的键必须在 `SOURCES` 值域内。"""
    keys = set(STATIC_ARGS)
    outside = sorted(keys - set(SOURCES))
    assert not outside, f"固定词表源不在 SOURCES 值域内（会静默无候选）：{outside}"
    print(f"✅ STATIC_ARGS ⊆ SOURCES（{len(keys)} 个固定词表源）")


def test_sources_shape():
    """`SOURCES` 自身健全：无重复、无空串、含 `none`。"""
    assert len(SOURCES) == len(set(SOURCES)), \
        f"SOURCES 有重复项：{[s for s in SOURCES if SOURCES.count(s) > 1]}"
    assert "" not in SOURCES, "SOURCES 不应含空串（空串只在声明侧表示'该位无候选'）"
    assert "none" in SOURCES, "SOURCES 必须含 `none`（无候选的合法值）"
    print(f"✅ SOURCES 形状（{len(SOURCES)} 项，无重复/无空串/含 none）")


def test_resolve_args_silent_degrade():
    """未知源 / `none` / 缺数据 ⇒ **空列表**（静默降级语义——不得抛异常）。"""
    assert resolve_args("不存在的源") == []
    assert resolve_args("none") == []
    assert resolve_args("") == []
    # 动态源缺数据 ⇒ 空（不得抛——补全链路不能因缺数据崩）
    # 注：`checkpoints` / `thinking_args` 是"动态 + 字面量兜底"源（缺数据时仍给
    # 常用轮数 / 全局档位）⇒ 不在此列，见 `test_static_args_shape` 之外的行为约定。
    for src in ("agents", "subagent_roster", "display_modes", "sessions"):
        assert resolve_args(src) == [], f"{src} 缺数据应给空列表"
    # 兜底型动态源：缺数据仍给字面量（设计如此——不是静默失效）
    # `checkpoints` = 1-5 轮兜底（检查点 labels 由数据注入；2026-12-01 层级命令
    # 后不再混入任何 flag 候选）
    assert len(resolve_args("checkpoints")) == 5, \
        "checkpoints 缺数据应给 1-5 轮兜底（不含旧 flag）"
    assert resolve_args("thinking_args"), "thinking_args 缺数据应给全局档位兜底"
    print("✅ resolve_args 静默降级（未知源/none/缺数据 ⇒ 空列表，不抛）")


def test_static_args_shape():
    """`STATIC_ARGS` 结构健全：三件套非空 + 同源内 value 不重复。"""
    for src, items in STATIC_ARGS.items():
        assert items, f"{src} 是空词表（声明了却没有候选）"
        values = [v for v, _label, _footer in items]
        assert all(str(v).strip() for v in values), f"{src} 有空 value"
        assert len(values) == len(set(values)), \
            f"{src} 有重复 value：{[v for v in values if values.count(v) > 1]}"
        for value, label, footer in items:
            assert str(label).strip(), f"{src}:{value} 缺 label（展示层要显示它）"
            assert str(footer).strip(), f"{src}:{value} 缺 footer（用法说明）"
    total = sum(len(v) for v in STATIC_ARGS.values())
    print(f"✅ STATIC_ARGS 结构健全（{len(STATIC_ARGS)} 源 / {total} 个候选，三件套齐）")


def test_sandbox_mode_descriptions():
    """OUT-000307：`/sandbox mode` 5 个 footer 非空、互不相同（说明单源）。"""
    from deeparche.core.sandbox import (
        SANDBOX_MODE_DESCRIPTIONS,
        SANDBOX_MODES,
    )
    assert tuple(SANDBOX_MODE_DESCRIPTIONS) == SANDBOX_MODES, \
        "说明映射键必须与 SANDBOX_MODES 一一对应（同序）"
    items = resolve_args("sandbox_modes")
    assert [v for v, _label, _footer in items] == list(SANDBOX_MODES)
    footers = [footer for _value, _label, footer in items]
    assert all(str(f).strip() for f in footers), f"footer 不得为空: {footers}"
    assert len(set(footers)) == len(footers), \
        f"每个模式的 footer 必须互不相同: {footers}"
    assert "沙箱模式" not in [f.strip() for f in footers], \
        f"不得再使用无信息量的统一 footer: {footers}"
    for mode, footer in zip(SANDBOX_MODES, footers):
        assert footer == SANDBOX_MODE_DESCRIPTIONS[mode], (mode, footer)
    print("✅ sandbox 模式 footer（5 项非空互异——说明单源）")


def test_revert_completion_sources():
    """`/sessions revert` 候选：子命令顺序；scope/轮数/标签；旧 /revert 源消失。"""
    modes = [v for v, _l, _f in resolve_args("revert_args")]
    assert modes == ["status", "event", "turn", "checkpoint", "undo"], modes
    assert [v for v, _l, _f in resolve_args("revert_scopes")] == [
        "context", "both", "files"]
    assert [v for v, _l, _f in resolve_args("revert_turn_counts")] == [
        "1", "2", "3", "4", "5"]
    assert "revert_modes" not in SOURCES, "旧 /revert 模式源必须删除"
    assert "revert_flags" not in SOURCES, "旧 /revert flag 源必须删除"
    assert resolve_args("revert_modes") == [], "旧 /revert 模式不得再给候选"
    checkpoint = {"points": [{"label": "v1"}, {"label": "v2"}],
                  "revert_stack": [{}, {}]}
    labels = resolve_args("checkpoint_labels", checkpoint=checkpoint)
    assert [v for v, _l, _f in labels] == ["v1", "v2"]
    assert all("检查点" in footer for _v, _l, footer in labels)
    undos = resolve_args("revert_undo", checkpoint=checkpoint)
    assert [v for v, _l, _f in undos] == ["1", "2", "all"]
    assert all("撤销" in footer for _v, _l, footer in undos)
    events = resolve_args("event_ids", event_ids=[
        ("evt-1", "evt-1 user hi", "seq 1 · user")])
    assert [v for v, _l, _f in events] == ["evt-1"]
    sessions = [v for v, _l, _f in resolve_args("sessions_args")]
    assert "fork" in sessions and "revert" in sessions, sessions
    print("✅ /sessions revert 候选源（子命令顺序 / scope / 轮数 / 标签 / "
          "undo 栈深+all / event_ids / 旧源消失）")


def test_sessions_revert_grammar_scope_first():
    """PLAN-000402：revert 语法 scope-first；旧顺序/缺 scope fail-visible。"""
    from deeparche.core.command_grammar import parse
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands

    reg = ToolRegistry()
    register_commands(reg)
    grammar = reg.find_command("/sessions").grammar
    for text in (
            "/sessions revert status",
            "/sessions revert undo",
            "/sessions revert undo all",
            "/sessions revert context event evt-1",
            "/sessions revert both event evt-1",
            "/sessions revert files event evt-1",
            "/sessions revert context turn 3",
            "/sessions revert both turn 3",
            "/sessions revert files turn 3",
            "/sessions revert context checkpoint checkpoint-1",
            "/sessions revert both checkpoint checkpoint-1",
            "/sessions revert files checkpoint checkpoint-1",
    ):
        parsed = parse(grammar, text)
        assert not parsed.errors, (text, parsed.errors)
    for text in (
            "/sessions revert event evt-1 context",      # 旧顺序
            "/sessions revert turn 3 both",              # 旧顺序
            "/sessions revert checkpoint checkpoint-1",  # 缺 scope
            "/sessions revert context event",            # 缺 target
    ):
        parsed = parse(grammar, text)
        assert parsed.errors, f"旧顺序/缺参必须拒绝: {text}"
    print("✅ /sessions revert grammar scope-first（正例 + 旧顺序拒绝）")


def test_todo_ids_and_statuses():
    """F2/AUD-07：todo 只保留当前 grammar 源（id/status），旧 arg1/2 已删。"""
    items = [
        {"id": "todo-1", "status": "in_progress", "description": "修改登录接口"},
        {"id": "todo-2", "status": "pending", "description": "补测试"},
    ]
    statuses = [v for v, _l, _f in STATIC_ARGS["todo_statuses"]]
    assert statuses == ["pending", "in_progress", "completed", "cancelled"]
    ids = resolve_args("todo_ids", todo_items=items)
    assert ids[0][0] == "todo-1" and "in_progress" in ids[0][1]
    assert "修改登录接口" in ids[0][2]
    assert [v for v, _l, _f in resolve_args(
        "todo_statuses")] == statuses
    assert resolve_args("todo_arg1", todo_items=items) == []
    assert resolve_args("todo_arg2", todo_items=items) == []
    print("✅ todo：当前 id/status 源；旧 arg1/2 无候选")


def test_command_grammar_windows_quoting():
    """OUT-424：反斜杠字面、引号去壳、未闭合可见、quote/path_rest 单源。"""
    from deeparche.core.command_grammar import (
        A, F, G, has_unclosed_quote, parse, path_rest, quote_token, tokenize,
    )

    toks = tokenize(r"C:\Work\foo bar")
    assert [t.value for t in toks] == [r"C:\Work\foo", "bar"], toks
    quoted = tokenize(r'"C:\Work\foo bar"')
    assert len(quoted) == 1 and quoted[0].value == r"C:\Work\foo bar"
    assert quoted[0].quoted and not has_unclosed_quote(quoted)
    bad = tokenize('"C:\\open')
    assert bad[0].value == "C:\\open" and not bad[0].closed
    assert has_unclosed_quote(bad)
    assert path_rest(r"C:\Work\foo bar") == r"C:\Work\foo bar"
    assert path_rest(r'"C:\Work\foo bar"') == r"C:\Work\foo bar"
    assert path_rest('"C:\\open') is None
    assert quote_token(r"C:\Work\foo bar") == \
        r'"C:\Work\foo bar"'
    assert quote_token("no-space") == "no-space"
    parsed = parse(
        G(subs={"copy": G(positionals=(A("none"),),
                          flags=(F("--to", takes_value=True),))}),
        r'/sessions copy "C:\Work\foo bar" --to "C:\A B"')
    assert parsed.positionals == (r"C:\Work\foo bar",), parsed
    assert parsed.flags["--to"] == r"C:\A B", parsed
    print("✅ Windows 路径词法（反斜杠字面/引号去壳/未闭合可见）")


def test_cleanup_args_fixed_positions():
    """PLAN-000073 / PLAN-000429：`/cleanup` 固定位置词表。

    类别候选 = 能力全集（core CATEGORIES 单源）+ all；手动执行是否允许
    仍由 [context.cleanup].manual_categories 白名单拒绝（补全层只提示能力）。
    """
    for source, expected in (
            ("cleanup_args", ["status", "preview", "apply", "restore"]),
            ("cleanup_categories",
             ["media", "tool_results", "reasoning", "all"]),
            ("cleanup_scopes", ["before_current", "older_than:12"])):
        values = [v for v, _label, _footer in resolve_args(source)]
        assert values == expected, (source, values)
        assert source in SOURCES
    print("✅ /cleanup 固定位置候选（子命令/类别/范围）")


def test_feishu_args_subcommand_aware():
    """PLAN-000084 Task 3：/feishu 子命令 + 已有 target 名称候选。"""
    assert [v for v, _l, _f in resolve_args("feishu_args")] == [
        "help", "targets", "pair"]
    names = ["team", "me"]
    assert [v for v, _l, _f in resolve_args(
        "feishu_arg1", feishu_subcommand="targets")] == [
        "list", "discover", "test"]
    assert [v for v, _l, _f in resolve_args(
        "feishu_arg1", feishu_subcommand="pair",
        feishu_target_names=names)] == ["status", "cancel", "team", "me"]
    assert [v for v, _l, _f in resolve_args(
        "feishu_arg2", feishu_subcommand="pair",
        feishu_target_names=names)] == ["chat", "user"]
    assert [v for v, _l, _f in resolve_args(
        "feishu_arg2", feishu_subcommand="targets",
        feishu_target_names=names)] == ["team", "me"]
    assert [v for v, _l, _f in resolve_args(
        "feishu_arg1", feishu_subcommand="bogus")] == [
        "list", "discover", "test", "status", "cancel"]
    assert [v for v, _l, _f in resolve_args(
        "feishu_arg2", feishu_subcommand="bogus")] == ["chat", "user"]
    print("✅ /feishu 子命令感知补全（targets/pair + 动态 target 名称）")


def test_f2_parser_free_text_repeatable_inherited_flags():
    """F2/AUD-10：free_text、repeatable、子命令后父 flag、未知子命令。"""
    from deeparche.core.command_grammar import A, F, G, parse

    goal = G(subs={"set": G(
        positionals=(A("none", name="text", free_text=True),),
        flags=(F("--rounds", takes_value=True),))})
    parsed = parse(goal, "/goal set 多 词 正文 --rounds 2")
    assert parsed.subcommands == ("set",), parsed
    assert parsed.positionals == ("多 词 正文",), parsed
    assert parsed.flags["--rounds"] == "2", parsed

    cfg = G(subs={"show": G(positionals=(A("none"),))},
            flags=(F("--file", takes_value=True),))
    parsed2 = parse(cfg, "/config show key --file permissions")
    assert parsed2.flags.get("--file") == "permissions", parsed2
    assert parsed2.positionals == ("key",), parsed2

    multi = G(positionals=(A("items", repeatable=True),))
    parsed3 = parse(multi, "/x a b c")
    assert parsed3.positionals == ("a", "b", "c"), parsed3

    parsed4 = parse(goal, "/goal ghost x")
    assert parsed4.invalid is True, parsed4

    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    reg = ToolRegistry()
    register_commands(reg)
    assert parse(reg.find_command("/cd").grammar,
                 "/cd 写作 助手").positionals == ("写作 助手",)
    assert parse(reg.find_command("/checkpoint").grammar,
                 "/checkpoint 发布前 快照").positionals == ("发布前 快照",)
    assert parse(reg.find_command("/decide").grammar,
                 "/decide r1 allow --as agent-x").flags["--as"] == "agent-x"
    print("✅ F2 parser：free_text/repeatable/父 flag 后置/未知子命令/discovery")


def test_required_free_text_grammar():
    """F2：必填自由文本位由 grammar 声明（无参不进 handler）。"""
    from types import SimpleNamespace

    from deeparche.core.command_grammar import parse
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.orch.actions.base import cmd_help
    from deeparche.product.orch.command_audit import run_command

    reg = ToolRegistry()
    register_commands(reg)
    spec = reg.find_command("/cd")
    assert spec.grammar.positionals[0].required is True, \
        "path 必须由 grammar 声明 required=True"

    missing = parse(spec.grammar, "/cd")
    assert missing.invalid and missing.errors[0].code == "missing_value", missing
    ok = parse(spec.grammar, "/cd 写作 助手")
    assert not ok.invalid and ok.positionals == ("写作 助手",), ok

    emitted: list[str] = []

    class _Ctx:
        tools = reg
        master_tools = reg
        local_commands: dict = {}
        context = SimpleNamespace(append_control=lambda *a, **k: None)

        @staticmethod
        def emit(text, level="info"):
            emitted.append(str(text))

    ctx = _Ctx()
    result = run_command(ctx, spec, "")
    assert (result.status, result.code) == ("user_error", "missing_value"), \
        result
    assert any("缺少参数" in t for t in emitted), emitted

    help_out: list[str] = []
    cmd_help(SimpleNamespace(master_tools=reg, local_commands={},
                             emit=lambda text, level="info":
                             help_out.append(text)), "/cd")
    help_text = "\n".join(help_out)
    assert "<path>" in help_text, help_text
    print("✅ F2：/cd 无参 grammar missing_value；/help 显示 <path>")


if __name__ == "__main__":
    setup_stdout()
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"命令参数契约测试: {len(fns) - failed}/{len(fns)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"命令参数契约测试全部通过 ✅（{len(fns)} 项）")
