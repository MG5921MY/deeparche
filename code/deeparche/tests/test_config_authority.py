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


if __name__ == "__main__":
    tests = [
        test_source_read_write_same_workspace,
        test_persisted_mode_survives_and_displays,
        test_source_switches_and_low_layer_not_effective,
        test_source_lines_are_statements_with_precedence,
        test_config_init_from_package_template,
        test_config_init_user_target_lands_in_user_layer,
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
