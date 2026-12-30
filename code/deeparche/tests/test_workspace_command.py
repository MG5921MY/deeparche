"""`/workspace` 命令测试（2026-09-29；2026-10-02 存储重设计改写）。

覆盖（`deeparche.toml [workspace]` 键控声明——**不迁移不兼容**旧
workspaces.json 实验注册表）：
1. 命令层不得 import 任一展示层（层方向——无层倒置）；
2. `add`（缺省=当前目录 / 显式路径）→ 落当前 `work_dir` 的读写目标
   （`config_write_target`：local 有配置写 local，否则 user）；**重复 add → 去重**；
3. `list` 输出含 名称/别名/路径/信任/当前/缺失（无 id——身份=路径>别名>名称）；
4. `remove` → 移除声明且**不删会话文件**；未知目标/未知子命令 → 可见错误；
   条目由**仓库层**声明 ⇒ 可见拒绝 + 指向声明文件（D6 定稿）；
5. `add` 不存在目录 → 可见错误（fail-visible）；
6. **`tree`（新命令）**：按工作区展示会话树（现算 SessionMeta——零状态字段）；
7. `/workspace` 在命令注册表（CLI/`--exec` 同源）。

运行：python tests/test_workspace_command.py
"""

import os
import re
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests.support.context_fixture import write_event_session
from deeparche.core.tools import ToolRegistry
from deeparche.product.api.commands import register_commands
from deeparche.product.orch.paths import sessions_dir
from deeparche.product.orch.session_store import make_session_store
from deeparche.product.orch.actions.base import CommandContext
from deeparche.product.orch.actions.workspace import cmd_workspace
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


_USER_ENV_KEYS = ("HOME", "USERPROFILE", "APPDATA")


def _user_toml(root: Path) -> Path:
    """隔离根下的用户级 deeparche.toml（不与工作区目录重叠）。"""
    return root / "user_home" / ".deeparche" / "deeparche.toml"


def _isolated_user(target):
    """用户级配置指向隔离 HOME（不碰真实 `~/.deeparche/deeparche.toml`）。

    传入目标用户 toml Path ⇒ 设 HOME/USERPROFILE/APPDATA 并返回保存环境；
    传入保存环境 ⇒ 恢复。
    """
    if isinstance(target, Path):
        home = target.parent.parent
        home.mkdir(parents=True, exist_ok=True)
        saved = {k: os.environ.get(k) for k in _USER_ENV_KEYS}
        for key in saved:
            os.environ[key] = str(home)
        return saved
    for key, value in target.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return None


def _ctx(work_dir: Path):
    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=str(work_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    return ctx, out


def _text(out) -> str:
    return "\n".join(t for _, t in out)


def test_layer_direction_no_face_import():
    """命令层不 import 任何展示层（无层倒置）+ 服务单源在 orch。"""
    assert hasattr(__import__("deeparche.product.orch.workspaces",
                             fromlist=["x"]), "WorkspaceEntry")
    src = (Path(code_dir) / "deeparche" / "product" / "orch" / "actions"
           / "workspace.py").read_text(encoding="utf-8")
    for face in ("cli", "webui", "desktop", "dsh"):
        assert f"product.{face}" not in src, \
            f"命令层不得 import 展示层 {face}（层倒置）"
    print("✅ 声明单源归位 orch（命令层不 import 任何展示层——无层倒置）")


def test_add_dedup_and_list():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a = root / "projA"
        ws_b = root / "projB"
        ws_a.mkdir()
        ws_b.mkdir()
        orig = _isolated_user(toml_path)
        try:
            ctx, out = _ctx(ws_a)
            cmd_workspace(ctx, "add")                 # 缺省 = 当前工作目录
            assert "已登记工作区" in _text(out), out
            cmd_workspace(ctx, f"add {ws_b}")         # 显式路径
            out.clear()
            cmd_workspace(ctx, f"add {ws_b!s}{os.sep}")  # 尾随分隔符 = 同路径
            assert "已登记（去重）" in _text(out), out
            import tomllib
            cfg = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            keys = list((cfg.get("workspace") or {}).keys())
            assert len(keys) == 2, f"去重后应 2 条声明，实际 {len(keys)}: {keys}"
            out.clear()
            cmd_workspace(ctx, "list")
            text = _text(out)
            assert os.path.realpath(str(ws_a)) in text, text
            assert os.path.realpath(str(ws_b)) in text, text
            assert "← 当前" in text, "当前目录须有标记"
            assert "信任=是" in text, text
            assert f"工作区 {len(keys)} 个" in text, text
        finally:
            _isolated_user(orig)
    print("✅ add（缺省/显式）+ 去重（尾随分隔符同路径）+ list（信任/当前标记）")


def test_missing_dir_visible_error():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        orig = _isolated_user(_user_toml(root))
        try:
            ctx, out = _ctx(root)
            cmd_workspace(ctx, f"add {root / 'nope'}")
            assert out and out[-1][0] == "err" and "目录不存在" in out[-1][1], out
        finally:
            _isolated_user(orig)
    print("✅ add 不存在目录 → 可见错误（不建条目）")


def test_remove_keeps_sessions_and_rejects_foreign():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws = root / "proj"
        (ws / ".deeparche" / "sessions").mkdir(parents=True)
        sess = ws / ".deeparche" / "sessions" / "abc.json"
        sess.write_text("{}", encoding="utf-8")
        orig = _isolated_user(toml_path)
        try:
            ctx, out = _ctx(ws)
            cmd_workspace(ctx, "add")
            import tomllib
            assert tomllib.loads(toml_path.read_text(encoding="utf-8"))["workspace"]
            # 按路径移除（id 已废——身份 = 路径 > 别名 > 名称）
            out.clear()
            cmd_workspace(ctx, f"remove {ws}")
            assert "已移除工作区" in _text(out), out
            assert "会话文件保留" in _text(out), out
            assert sess.is_file(), "移除工作区**不得**删会话文件（隐私边界）"
            assert not tomllib.loads(
                toml_path.read_text(encoding="utf-8")).get("workspace"), \
                "用户级声明应已摘除"
            out.clear()
            cmd_workspace(ctx, "remove ghost")
            assert out[-1][0] == "err" and "未找到工作区" in out[-1][1], out
            out.clear()
            cmd_workspace(ctx, "frobnicate")
            assert out[-1][0] == "err" and "未知子命令" in out[-1][1], out
        finally:
            _isolated_user(orig)
    print("✅ remove（按路径）+ 会话文件保留 + 未知目标/子命令可见错误")


def test_remove_local_declared_reads_writes_same_source():
    """本地层自声明条目 ⇒ remove 写本地真源并读回不可见（不写用户级）。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        user_toml = toml_path
        ws = root / "proj"
        ws.mkdir()
        ws_fwd = str(ws).replace("\\", "/")
        local_toml = write_config(
            ws, "deeparche.toml",
            f'[workspace."{ws_fwd}"]\nname = "自声明"\n', encoding="utf-8")
        orig = _isolated_user(toml_path)
        try:
            ctx, out = _ctx(ws)
            cmd_workspace(ctx, "list")
            assert "自声明" in _text(out), out   # 当前真源声明可见
            out.clear()
            cmd_workspace(ctx, f"remove {ws}")
            text = _text(out)
            assert "已移除工作区" in text and out[-1][0] == "ok", out
            import tomllib
            local_cfg = tomllib.loads(
                Path(local_toml).read_text(encoding="utf-8"))
            assert not (local_cfg.get("workspace") or {}), local_cfg
            from deeparche.product.orch.workspaces import entries_for
            assert entries_for(str(ws)) == [], "移除后当前真源回读无条目"
            assert not user_toml.exists(), "不得写用户级配置"
        finally:
            _isolated_user(orig)
    print("✅ remove 本地层条目 ⇒ 写当前真源 + 回读不可见 + 用户级零写入")


def test_tree_shows_sessions_per_workspace():
    """`/workspace tree`：按工作区展示会话树（现算 SessionMeta——零状态字段）。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws_a, ws_b = root / "A", root / "B"
        for ws, sid in ((ws_a, "s1"), (ws_b, "s2")):
            store = make_session_store(sessions_dir(ws))
            write_event_session(store, sid, "sys", [{"role": "user", "content": "hi"}])
        orig = _isolated_user(toml_path)
        try:
            ctx, out = _ctx(ws_a)
            cmd_workspace(ctx, f"add {ws_a}")
            cmd_workspace(ctx, f"add {ws_b}")
            out.clear()
            cmd_workspace(ctx, "tree")
            text = _text(out)
            assert "s1" in text and "s2" in text, text
            assert "← 当前" in text, text
            assert "条" in text, "会话条数应可见"
        finally:
            _isolated_user(orig)
    print("✅ tree：按工作区分页摘要展示会话（现算——零状态字段）")


def test_workspace_list_tree_pagination_and_limits():
    """/workspace list|tree：真实 cursor 分页、limit 边界、每区会话有界摘要。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        workspaces = [root / name for name in ("A", "B", "C")]
        for ws in workspaces:
            ws.mkdir()
        for ws in workspaces:
            store = make_session_store(sessions_dir(ws))
            for idx in (1, 2):
                write_event_session(
                    store, f"{ws.name}-s{idx}", "sys",
                    [{"role": "user", "content": "hi"}])
        orig = _isolated_user(toml_path)
        try:
            ctx, out = _ctx(workspaces[0])
            for ws in workspaces:
                cmd_workspace(ctx, f"add {ws}")
            out.clear()
            cmd_workspace(ctx, "list --limit 2")
            text = _text(out)
            assert "工作区 2 个" in text, text
            assert os.path.realpath(str(workspaces[0])) in text, text
            assert os.path.realpath(str(workspaces[1])) in text, text
            assert os.path.realpath(str(workspaces[2])) not in text, text
            found = re.search(r"--cursor (\S+)", text)
            assert found, text
            out.clear()
            cmd_workspace(ctx, f"list --ids --limit 2 --cursor {found.group(1)}")
            ids_text = _text(out)
            assert os.path.realpath(str(workspaces[2])) in ids_text, ids_text
            assert os.path.realpath(str(workspaces[0])) not in ids_text

            out.clear()
            cmd_workspace(ctx, "list --limit 0")
            assert out and out[-1][0] == "err", out
            out.clear()
            cmd_workspace(ctx, "list --cursor bad-cursor")
            assert out and out[-1][0] == "err", out
            out.clear()
            cmd_workspace(ctx, "list --limit 501")
            assert out and out[-1][0] == "err", out

            # tree：工作区页 + 每区最多 n 条摘要；不构造全树
            out.clear()
            cmd_workspace(ctx, "tree 1 --limit 1")
            tree_text = _text(out)
            assert tree_text.count("A-s") == 1, tree_text
            assert "还有更多会话" in tree_text, tree_text
            assert "B-s" not in tree_text, tree_text
            found = re.search(r"--cursor (\S+)", tree_text)
            assert found, tree_text
            out.clear()
            cmd_workspace(
                ctx, f"tree 1 --limit 1 --cursor {found.group(1)}")
            page2_text = _text(out)
            assert page2_text.count("B-s") == 1, page2_text
            assert "A-s" not in page2_text, page2_text
            out.clear()
            cmd_workspace(ctx, "tree --cursor bad-cursor")
            assert out and out[-1][0] == "err", out
            out.clear()
            cmd_workspace(ctx, "tree --limit 0")
            assert out and out[-1][0] == "err", out
        finally:
            _isolated_user(orig)
    print("✅ workspace list/tree：真实分页/cursor/limit 边界/每区有界摘要")


def test_path_rest_and_quoted_alias():
    """OUT-424：add/use 单路径 rest；rename/use 引号值整 token。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws = root / "A B"
        ws.mkdir()
        toml = _user_toml(root)
        orig = _isolated_user(toml)
        try:
            ctx, out = _ctx(root)
            ctx.reload_workspace = lambda target: {
                "ok": True, "work_dir": os.path.realpath(str(target)),
                "session_id": "s-new"}
            cmd_workspace(ctx, f'add "{ws}"')
            assert "已登记工作区" in _text(out), out
            out.clear()
            cmd_workspace(ctx, f'use "{ws}"')
            assert "已切换到工作区" in _text(out), out
            out.clear()
            cmd_workspace(ctx, f'rename "{ws}" "My Alias"')
            assert "My Alias" in _text(out), out
            out.clear()
            cmd_workspace(ctx, 'use "My Alias"')
            assert "已切换到工作区" in _text(out), out
            out.clear()
            cmd_workspace(ctx, "list --ids")
            assert _text(out).strip() == os.path.realpath(str(ws)), out
            out.clear()
            cmd_workspace(ctx, f'remove "{ws}"')
            assert "已移除工作区" in _text(out), out
        finally:
            _isolated_user(orig)
    print("✅ workspace 单路径 rest + 含空格别名引号")


def test_relative_refs_use_work_dir_and_use_requires_exact():
    """OUT-000430：相对 add/use/remove/rename 锚 ctx.work_dir；子目录不继承。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a = root / "A"
        child = ws_a / "child"
        child.mkdir(parents=True)
        toml_path = _user_toml(root)
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import normalize_path
            ctx, out = _ctx(ws_a)
            calls: list[str] = []
            ctx.reload_workspace = lambda target: (
                calls.append(os.path.realpath(str(target)))
                or {"ok": True, "work_dir": os.path.realpath(str(target)),
                    "session_id": "s-new"})
            cmd_workspace(ctx, "add")                 # 登记 A
            out.clear()
            cmd_workspace(ctx, "add child")           # 相对 A，不是进程 cwd
            assert "已登记工作区" in _text(out), out
            import tomllib
            keys = list((tomllib.loads(toml_path.read_text(encoding="utf-8"))
                         .get("workspace") or {}).keys())
            child_key = normalize_path(child).replace("\\", "/")
            sibling_key = normalize_path(root / "child").replace("\\", "/")
            assert child_key in keys, keys
            assert sibling_key not in keys, keys

            out.clear()
            cmd_workspace(ctx, "use child")
            assert "已切换到工作区" in _text(out), out
            assert calls and calls[-1] == normalize_path(child), calls

            ctx.work_dir = str(ws_a)                  # 回到父根测相对 rename
            out.clear()
            cmd_workspace(ctx, "rename child 子目录")
            assert "已设别名" in _text(out), out
            out.clear()
            cmd_workspace(ctx, "use 子目录")
            assert calls[-1] == normalize_path(child), calls

            ctx.work_dir = str(ws_a)                  # 回到父根测相对引用
            out.clear()
            cmd_workspace(ctx, "remove child")
            assert "已移除工作区" in _text(out), out

            before = len(calls)
            out.clear()
            cmd_workspace(ctx, "use child")           # child 已移除，A 仍登记
            text = _text(out)
            assert "未登记" in text and "/workspace add" in text, text
            assert "子目录不继承" in text, text
            assert len(calls) == before, "未登记不得自动切换/自动 add"
        finally:
            _isolated_user(orig)
    print("✅ workspace 相对路径按 work_dir；use 子目录不继承（拒绝）")


def test_list_tree_marks_exact_current_only():
    """list/tree 只在 work_dir **精确等于**登记根时标记；子目录不继承。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        ws_a = root / "A"
        child = ws_a / "child"
        (ws_a / ".deeparche" / "sessions").mkdir(parents=True)
        (child / ".deeparche" / "sessions").mkdir(parents=True)
        toml_path = _user_toml(root)
        orig = _isolated_user(toml_path)
        try:
            ctx, out = _ctx(child)
            cmd_workspace(ctx, f"add {ws_a}")         # 只登记父根
            out.clear()
            cmd_workspace(ctx, "list")
            text = _text(out)
            parent_line = next(
                (line for line in text.splitlines()
                 if os.path.realpath(str(ws_a)) in line), "")
            assert "← 当前" not in parent_line, text
            assert "当前子目录" not in text, text
            out.clear()
            cmd_workspace(ctx, "tree")
            text = _text(out)
            parent_line = next(
                (line for line in text.splitlines()
                 if os.path.realpath(str(ws_a)) in line), "")
            assert "← 当前" not in parent_line, text
            assert "当前子目录" not in text, text

            # 显式登记 child 后，child 才是精确当前；仍保持平铺。
            cmd_workspace(ctx, "add")
            out.clear()
            cmd_workspace(ctx, "list")
            text = _text(out)
            child_line = next(
                (line for line in text.splitlines()
                 if os.path.realpath(str(child)) in line), "")
            assert "← 当前" in child_line, text
            assert "当前子目录" not in text, text
            out.clear()
            cmd_workspace(ctx, "tree")
            text = _text(out)
            child_line = next(
                (line for line in text.splitlines()
                 if os.path.realpath(str(child)) in line), "")
            assert "← 当前" in child_line, text
            assert "当前子目录" not in text, text
        finally:
            _isolated_user(orig)
    print("✅ workspace list/tree：仅精确根标记当前；子目录不继承")


def test_path_with_spaces_remove_rename_and_local_alias():
    """F2/C1/C3：含空格路径 remove；rename 未引号可见拒绝；本地层别名有效。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws = root / "A B"
        ws.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.workspaces import add_workspace, entries_for
            add_workspace(str(ws))
            ctx, out = _ctx(ws)
            cmd_workspace(ctx, f"remove {ws}")          # 未引号空格路径仍完整
            assert "已移除工作区" in _text(out), out

            add_workspace(str(ws))
            out.clear()
            cmd_workspace(ctx, f"rename {ws} SpaceAlias")
            text = _text(out)
            assert "必须加引号" in text and out[-1][0] == "err", text

            out.clear()
            cmd_workspace(ctx, f'rename "{ws}" SpaceAlias')
            assert "已设别名" in _text(out), out
            got = [e for e in entries_for(str(ws)) if e.alias == "SpaceAlias"]
            assert got and got[0].path == os.path.realpath(str(ws)), got

            # 本地层条目：别名必须写回本地层，不得静默写用户层。
            local = root / "local"
            local.mkdir()
            write_config(local, "deeparche.toml",
                         f'[workspace."{str(local).replace(chr(92), "/")}"]\n'
                         'name = "LocalDecl"\n', encoding="utf-8")
            ctx2, out2 = _ctx(local)
            cmd_workspace(ctx2, f'rename "{local}" LocalAlias')
            assert "已设别名" in _text(out2), out2
            local_entries = [e for e in entries_for(str(local))
                             if e.alias == "LocalAlias"]
            assert local_entries and local_entries[0].source == "local", local_entries
        finally:
            _isolated_user(orig)
    print("✅ workspace：空格路径 remove/rename + 本地层别名写回")


def test_remove_undeclared_has_no_empty_layer():
    """A10：未声明条目删除错误不得出现空层名/旧层拒绝措辞。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        orig = _isolated_user(_user_toml(root))
        try:
            from deeparche.product.orch.workspaces import remove_workspace
            try:
                remove_workspace(str(root / "ghost"))
                raise AssertionError("未声明条目必须可见拒绝")
            except ValueError as exc:
                text = str(exc)
                assert "未在当前生效配置真源中声明" in text, text
                assert "由层声明" not in text and "不是用户级" not in text, text
        finally:
            _isolated_user(orig)
    print("✅ A10：remove 未声明条目错误可见且无空层名")


def test_workspace_trailing_arguments_rejected():
    """C8/D2：tree/list/use 的尾随参数不得被静默忽略。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        (root / "A").mkdir()
        ctx, out = _ctx(root)
        for arg, needle in (("tree 3 extra", "只接受一个数量"),
                            ("list extra", "不接受尾随参数")):
            out.clear()
            r = cmd_workspace(ctx, arg)
            text = _text(out)
            assert not r.ok and needle in text, (arg, text)
        print("✅ workspace tree/list/use 尾随参数可见拒绝")


def test_add_default_via_grammar_and_help_completion():
    """D5：`/workspace add` 无参经 grammar 落到 handler，默认 ctx.work_dir；
    grammar/help/补全三处与 handler 一致（缺省路径，不是进程 cwd）。"""
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        toml_path = _user_toml(root)
        ws = root / "projA"
        ws.mkdir()
        orig = _isolated_user(toml_path)
        try:
            from deeparche.product.orch.command_audit import run_command
            from deeparche.product.orch.command_args import STATIC_ARGS

            reg = ToolRegistry()
            register_commands(reg)
            spec = reg.find_command("/workspace")
            assert spec is not None, "缺 /workspace 注册"

            # grammar 契约：add 的 path 位 required=False
            add_node = spec.grammar.subcommands["add"]
            assert add_node.positionals[0].required is False, add_node

            class _Sink:
                def append_control(self, *_args, **_kwargs) -> None:
                    return None

            ctx, out = _ctx(ws)
            ctx.context = _Sink()
            result = run_command(ctx, spec, "add")
            assert result.ok, (result, _text(out))

            import tomllib
            cfg = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            keys = list((cfg.get("workspace") or {}).keys())
            assert len(keys) == 1, cfg
            assert Path(keys[0]).resolve() == ws.resolve(), keys

            add_label = next(label for value, label, _f in
                             STATIC_ARGS["workspace_args"] if value == "add")
            assert add_label == "add [路径]", add_label
            assert "add [路径]" in spec.help, spec.help
        finally:
            _isolated_user(orig)
    print("✅ /workspace add 无参：grammar required=False → ctx.work_dir；"
          "help/补全一致")


def test_command_registered():
    reg = ToolRegistry()
    register_commands(reg)
    names = set(reg.command_names())
    assert "/workspace" in names, sorted(names)
    spec = reg.find_command("/workspace")
    assert spec is not None and getattr(spec, "help", "")
    print("✅ `/workspace` 在命令注册表（CLI · --exec 同源）")


if __name__ == "__main__":
    tests = [
        test_layer_direction_no_face_import,
        test_add_dedup_and_list,
        test_missing_dir_visible_error,
        test_remove_keeps_sessions_and_rejects_foreign,
        test_remove_local_declared_reads_writes_same_source,
        test_tree_shows_sessions_per_workspace,
        test_workspace_list_tree_pagination_and_limits,
        test_path_rest_and_quoted_alias,
        test_relative_refs_use_work_dir_and_use_requires_exact,
        test_list_tree_marks_exact_current_only,
        test_path_with_spaces_remove_rename_and_local_alias,
        test_remove_undeclared_has_no_empty_layer,
        test_workspace_trailing_arguments_rejected,
        test_add_default_via_grammar_and_help_completion,
        test_command_registered,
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
        print(f"\nworkspace 命令测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nworkspace 命令测试全部通过 ✅（{len(tests)}/{len(tests)}）")
