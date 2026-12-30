#!/usr/bin/env python3
"""配置来源统一测试（2026-10-03 —— Spec `config-authority` §S2 的验收判据）。

复现**用户实测的缺陷场景**并断言根治效果（修复前：全局配置完好，却在项目目录
误报"未配置任何供应商"，且 `/approval` 等命令向项目 `.deeparche/` 新建
permissions.toml）：

1. 来源解析：项目目录干净 + 用户级有配置 ⇒ 来源 = 用户级；
2. 读取：用户级 providers 被读到（修复前此处误判"未配置供应商"）；
3. 写目标与读**同址**（deeparche.toml / permissions.toml 都指用户级）；
4. `/approval mode manual` 落盘：**项目目录零新建文件**（缺陷 2 的判据）+ 写后读回一致；
5. 重启后仍生效（配置推导 = 落盘值）；
6. 展示：来源行可见（fail-visible）；
7. 项目本地级出现配置 ⇒ 来源**切换**到本地级、低层被提示"未生效"、低层键不渗入。

隔离：本文件自行把 HOME/USERPROFILE/APPDATA 指向临时目录（**不碰开发机真实
用户配置**），且在 import 产品模块**之前**设置。
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

# ── 隔离必须在 import 产品模块之前（用户级目录解析读 HOME/USERPROFILE）──
_FAKE_HOME = tempfile.mkdtemp(prefix="cfg_auth_home_")
os.environ["HOME"] = _FAKE_HOME
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["APPDATA"] = _FAKE_HOME

from deeparche.product.orch import approval_modes as modes  # noqa: E402
from deeparche.product.orch.config import (  # noqa: E402
    config_write_target,
    describe_config_sources,
    load_config,
    permission_write_target,
    resolve_config_source,
)

_USER_DIR = Path(_FAKE_HOME) / ".deeparche"
_PROVIDER_TOML = """\
[agent]
provider = "fake"

[providers.fake]
base_url = "https://fake.invalid/v1"
api_key = "${PROBE_KEY}"
default_model = "fake-model"
"""


def _clean_project() -> Path:
    """干净项目目录（**无任何配置文件**——用户实测的现场）。"""
    return Path(tempfile.mkdtemp(prefix="cfg_auth_proj_"))


def _seed_user_level() -> None:
    """用户级：完整配置 + 权限 + 凭证（三层同址——制造"来源=用户级"现场）。"""
    _USER_DIR.mkdir(parents=True, exist_ok=True)
    (_USER_DIR / "deeparche.toml").write_text(_PROVIDER_TOML, encoding="utf-8")
    (_USER_DIR / "permissions.toml").write_text(
        "[approval]\ntool_confirmation = false\n", encoding="utf-8")
    (_USER_DIR / ".env").write_text("PROBE_KEY=sk-probe\n", encoding="utf-8")


def _snapshot(root: Path) -> set:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def test_source_read_write_same_workspace():
    """缺陷场景：来源=用户级 ⇒ 读得到 providers + 写也只落用户级（项目零新建）。"""
    _seed_user_level()
    proj = _clean_project()
    before = _snapshot(proj)

    src = resolve_config_source(str(proj))
    assert src.layer == "user" and src.dir == _USER_DIR, src

    cfg = load_config(str(proj))
    assert "fake" in (cfg.get("providers") or {}), \
        "用户级 providers 应被读到（修复前此处误判'未配置任何供应商'）"

    assert Path(config_write_target(str(proj))) == _USER_DIR / "deeparche.toml"
    assert Path(permission_write_target(str(proj))) == _USER_DIR / "permissions.toml"

    modes._reset_for_tests()
    try:
        res = modes.persist_mode(str(proj), "manual")
        assert res["verified"], res
    finally:
        modes._reset_for_tests()
    after = _snapshot(proj)
    assert after == before, f"项目目录不得被新建文件：{sorted(after - before)}"
    assert not (proj / ".deeparche").exists(), "不得在项目里建出 .deeparche/"
    print("✅ 读写同址（来源=用户级：providers 可见 · 落盘也只在用户级 · 项目零新建）")


def test_persisted_mode_survives_and_displays():
    """落盘后配置推导一致 + 来源行可见（fail-visible）。"""
    _seed_user_level()
    proj = _clean_project()
    modes._reset_for_tests()
    try:
        modes.persist_mode(str(proj), "manual")
        modes._reset_for_tests()
        assert modes.config_mode(str(proj)) == "manual", modes.config_mode(str(proj))
        lines = " ".join(describe_config_sources(str(proj)))
        assert "配置来源" in lines and "用户级" in lines, lines
    finally:
        modes._reset_for_tests()
    print("✅ 落盘生效 + 来源可见（重启后仍为 manual · 展示含来源层）")


def test_source_switches_and_low_layer_not_effective():
    """项目本地级出现配置 ⇒ 来源切换、低层键不渗入、低层被提示"未生效"。"""
    _seed_user_level()
    proj = _clean_project()
    (proj / ".deeparche").mkdir()
    (proj / ".deeparche" / "deeparche.toml").write_text(
        '[model]\nmodel = "local-model"\n', encoding="utf-8")

    src = resolve_config_source(str(proj))
    assert src.layer == "local", src
    assert (load_config(str(proj)).get("providers") or {}) == {}, \
        "来源唯一——用户级 providers 不得渗入"
    lines = " ".join(describe_config_sources(str(proj)))
    assert "未生效" in lines and "用户级" in lines, lines
    print("✅ 来源切换 + 低层不渗入 + 未生效层可见")


def test_source_lines_are_statements_with_precedence():
    """来源行**陈述化**（2026-10-11 用户反馈）。

    要的三件事：① 显式列出**已生效**的那一层；② 给出**加载优先级**（为什么是它）；
    ③ 另一层没生效只说状态。**不要**旧措辞——「该层不在工作区」把"来源层"与
    "被信任的工作区"混为一谈、「请把配置移到工作区／清空该层」把合法状态说成错。
    """
    _seed_user_level()
    proj = _clean_project()
    (proj / ".deeparche").mkdir()
    (proj / ".deeparche" / "deeparche.toml").write_text(
        '[model]\nmodel = "local-model"\n', encoding="utf-8")

    lines = describe_config_sources(str(proj))
    joined = " ".join(lines)
    assert "已生效" in joined, lines                     # ① 显式生效层
    assert "本地级 > 用户级" in joined, lines             # ② 为什么是它
    assert "配置文件" in joined, lines                    # 规则判据可读
    assert "未生效" in joined and "用户级" in joined, lines  # ③ 另一层状态
    # 旧措辞不得回归（歧义源）
    assert "不在工作区" not in joined, lines
    assert "请把配置移到" not in joined and "清空该层" not in joined, lines
    # 首行 = 结论（展示层据索引分级着色）
    assert lines[0].lstrip().startswith("配置来源"), lines

    # 无来源分支（两级都没有配置文件）——同样是陈述：来源 + 落点，无祈使
    import shutil
    shutil.rmtree(_USER_DIR, ignore_errors=True)
    d_lines = describe_config_sources(str(_clean_project()))
    d_joined = " ".join(d_lines)
    assert "内置默认" in d_joined and "落点" in d_joined, d_lines
    assert "不在工作区" not in d_joined and "请把配置" not in d_joined, d_lines
    _seed_user_level()                    # 复原现场（后续用例依赖用户级配置）
    print("✅ 来源行陈述化（生效层 + 优先级规则 + 未生效层；无歧义祈使句）")


def _run_config(ctx_dir: Path, arg: str):
    """跑 `/config <arg>`（返回 [(level, text), …]）。"""
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.actions.config import run_config
    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=str(ctx_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    run_config(ctx, arg)
    return out


def _init_config(work_dir: Path, target: str = "local", *,
                 examples: tuple[str, ...] = ()):
    """直接调用 bootstrap 初始化（`/config init` 已删除）。"""
    from deeparche.product.orch.actions.config import init_config
    from deeparche.product.orch.config import resolve_bootstrap_target
    out: list[tuple[str, str]] = []
    resolved = resolve_bootstrap_target(str(work_dir), target, interactive=False)
    init_config(resolved, emit=lambda text, level="info": out.append((level, text)),
                examples=examples)
    return out


def test_config_init_from_package_template():
    """`--init`：从**包内示例模板**生成缺失配置 + **已存在不覆盖**。"""
    import shutil
    import tomllib
    # 本用例必须从"无配置"出发；全局用户级配置仅供后续来源用例。
    shutil.rmtree(_USER_DIR, ignore_errors=True)
    proj = _clean_project()
    try:
        out = _init_config(proj, "local")
        local_dir = proj / ".deeparche"
        assert (local_dir / "deeparche.toml").is_file(), out
        assert (local_dir / "permissions.toml").is_file(), out
        # 内容确为模板（不靠同一 API 自证——用模板首行标记锚定）
        main_txt = (local_dir / "deeparche.toml").read_text(encoding="utf-8")
        perm_txt = (local_dir / "permissions.toml").read_text(encoding="utf-8")
        pointer = "# 历史/迁移/旧键说明：见同目录 HISTORY.md"
        assert main_txt.splitlines()[0] == pointer, main_txt[:80]
        assert main_txt.splitlines()[1].startswith("# DeepArche 配置文件"), main_txt[:80]
        assert perm_txt.splitlines()[0] == pointer, perm_txt[:80]
        assert perm_txt.splitlines()[1].startswith("# permissions.toml 实例模板"), perm_txt[:80]
        # 可解析（T9 验收）
        assert len(tomllib.loads(main_txt)) > 0 and len(tomllib.loads(perm_txt)) > 0

        # 已存在 ⇒ 不覆盖（字节不变 + 可见"未改动"）
        before = ((local_dir / "deeparche.toml").read_bytes(),
                  (local_dir / "permissions.toml").read_bytes())
        out2 = _init_config(proj, "local")
        assert ((local_dir / "deeparche.toml").read_bytes(),
                (local_dir / "permissions.toml").read_bytes()) == before, "覆盖了"
        assert any("未改动" in t for _l, t in out2), out2
        # 非法目标 ⇒ 拒绝（不静默回退）
        from deeparche.product.orch.config import BootstrapTargetError
        try:
            _init_config(proj, "ghost")
            raise AssertionError("非法目标竟被接受")
        except BootstrapTargetError as exc:
            assert "ghost" in str(exc), exc
        print("✅ --init（包内模板生成 · 已存在不覆盖 · 非法目标拒绝 · 产物可解析）")
    finally:
        _seed_user_level()


def test_config_init_user_target_lands_in_user_layer():
    """`--init --target user` 与来源同层（项目目录零新建）。"""
    _seed_user_level()
    proj = _clean_project()
    # 只留用户级 .env ⇒ 该层仍"有配置"（判据含任一文件），但两个 toml 缺失
    (_USER_DIR / "deeparche.toml").unlink()
    (_USER_DIR / "permissions.toml").unlink()
    before = _snapshot(proj)
    out = _init_config(proj, "user")
    assert (_USER_DIR / "deeparche.toml").is_file(), out
    assert (_USER_DIR / "permissions.toml").is_file(), out
    assert _snapshot(proj) == before, "来源=用户级 ⇒ 项目目录不得新建文件"
    print("✅ --init --target user 落在来源层（读写同址——项目零新建）")


def _fwd(path: Path) -> str:
    return str(path).replace("\\", "/")


def test_workspace_entries_single_source_and_consumers():
    """workspace 信任清单只读当前生效配置真源；local 遮蔽 user 全链路。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.tests._config_fixture import write_config
    from deeparche.product.orch import approval
    from deeparche.product.orch.workspace_service import WorkspaceService
    from deeparche.product.orch.workspaces import (
        add_workspace,
        entries_for,
        is_trusted_workspace,
        match_workspace,
        require_trusted,
        resolve_workspace_ref,
        set_alias,
    )

    with scoped_user_config(prefix="cfg_auth_ws_home_") as home:
        user_toml = Path(home) / ".deeparche" / "deeparche.toml"
        user_toml.parent.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="cfg_auth_ws_root_"))
        a, b, c, d = (root / name for name in ("A", "B", "C", "D"))
        for p in (a, b, c, d):
            p.mkdir()
        user_toml.write_text(
            f'[workspace."{_fwd(a)}"]\nname = "user-A"\n'
            f'[workspace."{_fwd(b)}"]\nname = "user-B"\n'
            f'[workspace."{_fwd(c)}"]\nname = "user-C"\n'
            f'[workspace."{_fwd(d)}"]\nname = "user-D"\n',
            encoding="utf-8")

        # 无 local 配置 ⇒ 读 user 真源（全部旧条目可见，source=user）
        entries_b = entries_for(str(b))
        assert {e.path for e in entries_b} == {
            os.path.realpath(p) for p in (a, b, c, d)}, entries_b
        assert {e.source for e in entries_b} == {"user"}, entries_b
        assert is_trusted_workspace(b)

        # A 本地配置存在 ⇒ local 遮蔽 user；user 的 A/B/C/D 条目全部不可见
        local_toml = Path(write_config(
            a, "deeparche.toml",
            f'[workspace."{_fwd(a)}"]\nname = "local-A"\n',
            encoding="utf-8"))
        local_entries = entries_for(str(a))
        assert [e.path for e in local_entries] == [os.path.realpath(str(a))]
        assert local_entries[0].name == "local-A"
        assert local_entries[0].source == "local"
        assert not any(e.path in {
            os.path.realpath(str(p)) for p in (b, c, d)}
            for e in local_entries), "local 下不得读/合并 user 条目"

        # B 仅本地 permissions.toml ⇒ 仍属 local source（遮蔽 user），无条目
        write_config(b, "permissions.toml", "[permissions]\n")
        assert resolve_config_source(str(b)).layer == "local"
        assert entries_for(str(b)) == []
        assert not is_trusted_workspace(b)
        assert match_workspace(b) == (None, False)

        # B 仅本地 .env ⇒ 同样 local source；来源层 .env 仍做字段解析
        (b / ".deeparche" / "permissions.toml").unlink()
        write_config(b, ".env", "WS_NAME=LocalName\nWS_ALIAS=local-alias\n")
        (b / ".deeparche" / "deeparche.toml").write_text(
            f'[workspace."{_fwd(b)}"]\nname = "${{WS_NAME}}"\n'
            'alias = "${WS_ALIAS}"\n', encoding="utf-8")
        os.environ["WS_NAME"] = "OsName"
        try:
            b_entries = entries_for(str(b))
        finally:
            os.environ.pop("WS_NAME", None)
        assert len(b_entries) == 1 and b_entries[0].name == "LocalName", b_entries
        assert b_entries[0].alias == "local-alias", b_entries
        assert b_entries[0].source == "local"
        # 去掉 B 的本地 toml 条目：B 只剩本地 .env ⇒ local 遮蔽 user 仍生效
        (b / ".deeparche" / "deeparche.toml").unlink()
        assert resolve_config_source(str(b)).layer == "local"
        assert entries_for(str(b)) == [] and not is_trusted_workspace(b)

        # A 本地 add B：只写 A 真源；A 上下文可见 B，但不改 B 信任/用户级
        user_before = user_toml.read_bytes()
        entry_b = add_workspace(str(b), name="A-trust-B", work_dir=str(a))
        assert entry_b.source == "local"
        assert user_toml.read_bytes() == user_before, "不得写 user 级配置"
        assert {e.path for e in entries_for(str(a))} == {
            os.path.realpath(str(a)), os.path.realpath(str(b))}
        assert entries_for(str(b)) == []
        assert not is_trusted_workspace(b), "A local 信任 B 不使 B 可打开"
        refused = require_trusted(str(b), interactive=False)
        assert not refused.allowed and refused.mode == "refused", refused

        # 消费者随单源：WorkspaceService list/resolve、resolve_workspace_ref、
        # approval fs:** roots = work_dir ∪ 当前真源条目（不含被遮蔽 user C）
        svc_a = WorkspaceService(str(a))
        assert {e.path for e in svc_a.list().entries} == {
            os.path.realpath(str(a)), os.path.realpath(str(b))}
        assert svc_a.resolve("A-trust-B").path == os.path.realpath(str(b))
        assert resolve_workspace_ref(
            "A-trust-B", work_dir=str(a)).path == os.path.realpath(str(b))
        from deeparche.core.permission import Resource
        write_config(
            a, "permissions.toml",
            '[permissions]\nrules = [{ action = "read", resource = "fs:**", '
            'effect = "allow" }]\n')
        checker = approval.make_checker(str(a), require_approval=True)
        inside_b = checker("read", [Resource("fs", str(b / "f.txt"))])
        inside_c = checker("read", [Resource("fs", str(c / "f.txt"))])
        assert inside_b[0] == "allow", inside_b
        assert inside_c[0] == "ask" and "工作区外" in inside_c[1], inside_c

        # WorkspaceService 写操作同址：alias/remove 写 A local，不碰 B/user
        updated = svc_a.update(str(b), "B-alias")
        assert updated is not None and updated.alias == "B-alias"
        assert updated.source == "local"
        assert user_toml.read_bytes() == user_before
        svc_a.delete(str(b))
        assert {e.path for e in svc_a.list().entries} == {
            os.path.realpath(str(a))}
        assert local_toml.is_file()
        assert f'"{(str(b).replace(chr(92), "/"))}"' not in \
            local_toml.read_text(encoding="utf-8")

        # B 自身交互确认加入：写 B local（local 存在）；user 级不变
        joined = require_trusted(
            str(b), interactive=True, confirm=lambda _prompt: True)
        assert joined.allowed and joined.mode == "joined", joined
        assert joined.entry is not None and joined.entry.source == "local"
        assert (b / ".deeparche" / "deeparche.toml").is_file()
        assert user_toml.read_bytes() == user_before, "join 不得写 user"
        assert is_trusted_workspace(b)
        assert entries_for(str(b))[0].path == os.path.realpath(str(b))

        # 仅 local permissions.toml 的 D 也按同一规则 join 到 D local
        write_config(d, "permissions.toml", "[permissions]\n")
        assert entries_for(str(d)) == [] and not is_trusted_workspace(d)
        joined_d = require_trusted(
            str(d), interactive=True, confirm=lambda _prompt: True)
        assert joined_d.mode == "joined" and joined_d.entry.source == "local"
        assert (d / ".deeparche" / "deeparche.toml").is_file()
        assert user_toml.read_bytes() == user_before
        assert is_trusted_workspace(d)
    print("✅ workspace entries 单源：local 遮蔽 user / 无 local 读 user / "
          "消费者全链路 / local .env/permissions 判据 / A 信任不使 B 可开")


def test_workspace_writes_same_source_and_creation_point():
    """workspace add/alias/remove 写当前 work_dir 的 config_write_target。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.tests._config_fixture import write_config
    from deeparche.product.orch.workspaces import (
        add_workspace,
        entries_for,
        remove_workspace,
        set_alias,
    )

    with scoped_user_config(prefix="cfg_auth_write_home_") as home:
        user_toml = Path(home) / ".deeparche" / "deeparche.toml"
        root = Path(tempfile.mkdtemp(prefix="cfg_auth_write_root_"))
        a, b, u = (root / name for name in ("A", "B", "U"))
        for p in (a, b, u):
            p.mkdir()
        # local source via .env only ⇒ 写操作落 local deeparche.toml
        write_config(a, ".env", "PROBE=1\n")
        e = add_workspace(str(b), work_dir=str(a))
        assert e.source == "local"
        local_toml = a / ".deeparche" / "deeparche.toml"
        assert local_toml.is_file() and not user_toml.exists()
        assert [x.path for x in entries_for(str(a))] == [os.path.realpath(str(b))]
        upd = set_alias(str(b), "B-alias", work_dir=str(a))
        assert upd.alias == "B-alias" and upd.source == "local"
        assert not user_toml.exists()
        res = remove_workspace(str(b), work_dir=str(a))
        assert res == {"path": os.path.realpath(str(b)), "removed": True}, res
        assert entries_for(str(a)) == [] and not user_toml.exists()

        # user source（无 local）⇒ add/alias/remove 全写 user；项目零新建
        e_u = add_workspace(str(u), work_dir=str(u))
        assert e_u.source == "user"
        assert user_toml.is_file() and not (u / ".deeparche").exists()
        assert entries_for(str(u))[0].path == os.path.realpath(str(u))
        set_alias(str(u), "U-alias", work_dir=str(u))
        assert entries_for(str(u))[0].alias == "U-alias"
        assert not (u / ".deeparche").exists()
        remove_workspace(str(u), work_dir=str(u))
        assert entries_for(str(u)) == []
        assert not (u / ".deeparche").exists()

        # 无来源 ⇒ 写 user 创建点（~/.deeparche/deeparche.toml）
        with scoped_user_config(prefix="cfg_auth_none_home_") as home2:
            user2 = Path(home2) / ".deeparche" / "deeparche.toml"
            w = root / "NoSource"
            w.mkdir()
            assert resolve_config_source(str(w)).layer == "none"
            e_none = add_workspace(str(w), work_dir=str(w))
            assert e_none.source == "user", e_none
            assert user2.is_file(), "无来源应写 user 创建点"
            assert not (w / ".deeparche").exists()
            assert entries_for(str(w))[0].path == os.path.realpath(str(w))

        # 错误可见：未声明条目 alias/remove；local 遮蔽下的 user 条目不可删
        try:
            set_alias(str(root / "ghost"), "x", work_dir=str(a))
            raise AssertionError("未声明 set_alias 必须可见失败")
        except ValueError as exc:
            assert "未在当前生效配置真源中声明" in str(exc), exc
        try:
            remove_workspace(str(root / "ghost"), work_dir=str(a))
            raise AssertionError("未声明 remove 必须可见失败")
        except ValueError as exc:
            assert "未在当前生效配置真源中声明" in str(exc), exc
    print("✅ workspace 写同源：local/user/无来源创建点 + 回读一致 + 错误可见")


def test_workspace_display_effective_vs_inactive_and_startup():
    """展示最小一致：生效配置真源 vs 未生效层（被 local 遮蔽，不加载）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    from deeparche.tests._config_fixture import write_config
    from deeparche.product.orch.workspaces import (
        TrustDecision,
        config_paths,
        render_trust_display,
    )

    with scoped_user_config(prefix="cfg_auth_disp_home_") as home:
        user_toml = Path(home) / ".deeparche" / "deeparche.toml"
        user_toml.parent.mkdir(parents=True, exist_ok=True)
        user_toml.write_text("[model]\nmodel = \"m\"\n", encoding="utf-8")
        root = Path(tempfile.mkdtemp(prefix="cfg_auth_disp_root_"))
        both = root / "both"
        both.mkdir()
        write_config(both, "deeparche.toml", "[model]\nmodel = \"l\"\n")
        paths = tuple(config_paths(str(both)))
        assert len(paths) == 6
        assert [p.tier for p in paths[:3]] == ["本地级"] * 3
        assert [p.tier for p in paths[3:]] == ["用户级"] * 3
        assert [p.label for p in paths[:3]] == ["配置", "权限", ".env"]
        assert [p.name for p in paths[:3]] == [
            "deeparche.toml", "permissions.toml", ".env"]
        disp = "\n".join(render_trust_display(
            TrustDecision(False, "refused", None, paths=paths), detail=False))
        assert "信任与授权将考虑的位置" in disp
        assert "仅生效配置真源被加载；未生效层不加载" in disp
        local_line = next(ln for ln in disp.splitlines()
                          if ln.strip().startswith("本地级"))
        user_line = next(ln for ln in disp.splitlines()
                         if ln.strip().startswith("用户级"))
        assert "生效配置真源" in local_line, local_line
        assert "未生效（被本地级遮蔽，不加载）" in user_line, user_line
        assert "两级" not in disp and "最高" not in disp, disp

        # 只有 user 配置 ⇒ user 生效；local 未生效（无配置，不加载）
        only_user = root / "only_user"
        only_user.mkdir()
        paths_u = tuple(config_paths(str(only_user)))
        disp_u = "\n".join(render_trust_display(
            TrustDecision(False, "refused", None, paths=paths_u), detail=False))
        local_u = next(ln for ln in disp_u.splitlines()
                       if ln.strip().startswith("本地级"))
        user_u = next(ln for ln in disp_u.splitlines()
                      if ln.strip().startswith("用户级"))
        assert "未生效（无配置，不加载）" in local_u, local_u
        assert "生效配置真源" in user_u, user_u

        # 只有 local permissions.toml（local source 无 toml）⇒ local 生效；
        # user 被 local 遮蔽（有文件却未生效）
        only_local = root / "only_local"
        only_local.mkdir()
        write_config(only_local, "permissions.toml", "[permissions]\n")
        paths_l = tuple(config_paths(str(only_local)))
        disp_l = "\n".join(render_trust_display(
            TrustDecision(False, "refused", None, paths=paths_l), detail=False))
        local_l = next(ln for ln in disp_l.splitlines()
                       if ln.strip().startswith("本地级"))
        user_l = next(ln for ln in disp_l.splitlines()
                      if ln.strip().startswith("用户级"))
        assert "生效配置真源" in local_l, local_l
        assert "未生效（被本地级遮蔽，不加载）" in user_l, user_l
    print("✅ 展示最小一致：生效真源 vs 未生效层（被 local 遮蔽，不加载）"
          "；config_paths 6 行字段兼容")


def test_workspace_single_source_guard():
    """守卫：禁止生产代码再次读取两份 TOML 合并 workspace 声明。"""
    import ast
    import deeparche.product.orch.workspaces as ws_mod

    src_path = Path(ws_mod.__file__)
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for retired in ("_layer_tomls", "_layer_entries",
                    "user_toml_path", "_user_toml_write_target"):
        assert retired not in funcs, f"双层/旧写 helper 回流：{retired}"
    for forbidden_text in ("_layer_tomls", "_layer_entries",
                           "_user_toml_write_target", "still_declared",
                           "非用户级"):
        assert forbidden_text not in src, f"workspaces.py 仍含旧语义：{forbidden_text}"

    def _call_names(fn: ast.AST) -> list[str]:
        names: list[str] = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if isinstance(f, ast.Name):
                names.append(f.id)
            elif isinstance(f, ast.Attribute):
                names.append(f.attr)
        return names

    # 模块内只有一处 load_toml 调用，且仅位于 _entries_from_toml
    load_calls = [n for n in ast.walk(tree)
                  if isinstance(n, ast.Call)
                  and isinstance(n.func, ast.Name)
                  and n.func.id == "load_toml"]
    assert len(load_calls) == 1, "workspaces.py 不得多处读 TOML"
    assert "load_toml" in _call_names(funcs["_entries_from_toml"])
    entries_calls = _call_names(funcs["entries_for"])
    assert entries_calls.count("resolve_config_source") == 1, entries_calls
    assert entries_calls.count("_entries_from_toml") == 1, entries_calls
    for forbidden in ("_layer_tomls", "_layer_entries", "local_config_path",
                      "find_user_config", "user_config_dir",
                      "layer_candidates"):
        assert forbidden not in entries_calls, (forbidden, entries_calls)
    for name in ("add_workspace", "set_alias", "remove_workspace"):
        calls = _call_names(funcs[name])
        assert "config_write_target" in calls, (name, calls)
        for forbidden in ("local_config_path", "find_user_config",
                          "user_config_dir", "config_filename",
                          "layer_candidates", "_layer_tomls",
                          "_layer_entries", "still_declared"):
            assert forbidden not in calls, (name, forbidden, calls)

    # 整个产品生产代码不得再出现双层 workspace 合并 helper
    product_dir = src_path.parents[1]
    for path in product_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "_layer_tomls" not in text and "_layer_entries" not in text, path
    print("✅ 守卫：workspace 声明单源读取（唯一 load_toml + resolve_config_source；"
          "读写同址；无双层合并回流）")


if __name__ == "__main__":
    tests = [
        test_source_read_write_same_workspace,
        test_persisted_mode_survives_and_displays,
        test_source_switches_and_low_layer_not_effective,
        test_source_lines_are_statements_with_precedence,
        test_config_init_from_package_template,
        test_config_init_user_target_lands_in_user_layer,
        test_workspace_entries_single_source_and_consumers,
        test_workspace_writes_same_source_and_creation_point,
        test_workspace_display_effective_vs_inactive_and_startup,
        test_workspace_single_source_guard,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:      # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n配置来源测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n配置来源测试全部通过 ✅（{len(tests)} 项）")
