#!/usr/bin/env python3
"""
配置来源（两级）测试（2026-08-15 R11-a/b 起；2026-10-03 来源统一后改写）。

覆盖：
- **两级来源唯一**（项目本地级 → 用户全局级；首个"有配置"的层即工作区）
- 无向上扫描（父目录配置被忽略）
- .env 语义（B4/T8 批次改写：来源层 .env 精确 > 模糊）
- auth 写入器幂等（.env 替换/追加；toml 创建/追加/拒绝改写）

运行：python tests/test_config_layers.py
"""

import os
import stat
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import (  # 任务E单源
    scoped_user_config, setup_stdout)

import tempfile
from pathlib import Path

from deeparche.product.orch.config import (
    BootstrapTargetError,
    load_config,
    local_config_path,
    resolve_bootstrap_target,
    resolve_config_source,
    user_config_dir,
)
from deeparche.product.cli.main import load_env


def _patch_user_dir(tmp: Path):
    """将用户级目录重定向到 tmp（v3：Path.home() 读 USERPROFILE/HOME）。"""
    if os.name == "nt":
        os.environ["USERPROFILE"] = str(tmp)
    else:
        os.environ["HOME"] = str(tmp)


def test_two_layer_first_hit_source():
    """**两级来源唯一**（2026-10-03 用户裁决）：首个"有配置"的层即工作区。

    契约（见 docs/private/compose/spec/config-authority.md §S2）：
    - 候选只有两级：项目本地级 → 用户全局级（项目**仓库级**已移除）；
    - 命中即停：**只读该层的 `deeparche.toml`**——低层键**不得渗入**
      （既不是键级合并，也不是过渡期的"按节逐层取"）；
    - "有配置"的判据 = 该层存在**任一**配置文件（toml/permissions/.env）。

    本用例由"三层 + 按节选层"改写（**语义变更**，不是修测试）：核心断言从
    "某个节由哪层提供"变为"**来源唯一、低层不渗入**"。
    """
    tmp = Path(tempfile.mkdtemp(prefix="cfg_layers_"))
    home = tmp / "home"
    # 用户级独立目录：`_patch_user_dir(tmp)` 会让用户级与本地级同路径
    # （tmp/.deeparche），那样"谁生效"无法区分。
    _patch_user_dir(home)
    write_config(home, "deeparche.toml",
                 'max_turns = 20\n[model]\nmodel = "user-model"\n')
    work = tmp / "proj"

    # 无本地级 ⇒ 用户级即来源
    cfg_user = load_config(str(work))
    assert cfg_user.get("model", {}).get("model") == "user-model", \
        cfg_user.get("model")
    assert cfg_user.get("max_turns") == 20, "用户级是来源 ⇒ 其键生效"
    assert resolve_config_source(str(work)).layer == "user"

    # 本地级出现 ⇒ 首个"有配置"的层变为本地级（来源切换）——且与用户级**同键不同值**，
    # 用来证明低层键确实没有渗入
    write_config(work, "deeparche.toml",
                 'max_turns = 7\n[model]\nmodel = "local-model"\n')
    cfg_local = load_config(str(work))
    assert cfg_local.get("model", {}).get("model") == "local-model"
    assert cfg_local.get("max_turns") == 7, \
        "只读来源层的文件——低层（用户级）同键不得渗入（来源唯一）"
    assert resolve_config_source(str(work)).layer == "local"
    assert local_config_path(str(work)) == work / ".deeparche" / "deeparche.toml"
    print("✅ 两级来源唯一（本地 > 用户；命中即停——低层键不渗入）")


def test_source_any_config_file():
    """来源判据 = 该层存在**任一**配置文件（不只 `deeparche.toml`）。

    为什么：只配权限（`permissions.toml`）或只配凭证（`.env`）是合法用法；
    只认 toml 会把它们判成"无配置"⇒ 权限判据整片退化为默认放行
    （2026-10-03 实测：改判据后权限相关用例 1/6 → 6/6）。
    """
    tmp = Path(tempfile.mkdtemp(prefix="cfg_anyfile_"))
    _patch_user_dir(tmp / "home")
    work = tmp / "proj"
    write_config(work, "permissions.toml", "[approval]\ntool_confirmation = true\n")
    src = resolve_config_source(str(work))
    assert src.layer == "local" and src.dir == work / ".deeparche", src
    # 只配 .env 同理
    other = tmp / "proj2"
    write_config(other, ".env", "K=1\n")
    assert resolve_config_source(str(other)).layer == "local"
    print("✅ 来源判据含任一配置文件（permissions / .env 单独存在也算有配置）")


def test_bootstrap_target_matrix():
    """bootstrap target 矩阵：自动层 / 遮蔽拒绝 / 非交互报错（OUT-000115）。

    写入必须与读取同层：
    - 无配置 + 非交互 ⇒ 报错（不静默选 local/user）；
    - 只有 local/user ⇒ 自动选该层；
    - 两层都有 ⇒ local 生效 + 提示 user 被遮蔽；
    - 显式 target 与来源不同 ⇒ 拒绝（包括 user 是唯一来源时的 local）。
    """
    import shutil
    root = Path(tempfile.mkdtemp(prefix="cfg_bt_"))
    old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for key in old:
        os.environ[key] = str(root / "home")
    work = root / "proj"
    work.mkdir(parents=True)
    try:
        # 无配置 + 非交互
        try:
            resolve_bootstrap_target(str(work), interactive=False)
            raise AssertionError("无 target 非交互竟静默选层")
        except BootstrapTargetError as exc:
            assert "非交互" in str(exc), exc

        # 只有 local
        write_config(work, "deeparche.toml", "max_turns = 3\n")
        assert resolve_bootstrap_target(str(work), interactive=False).layer == "local"
        try:
            resolve_bootstrap_target(str(work), "user", interactive=False)
            raise AssertionError("local 存在时写 user 竟被接受")
        except BootstrapTargetError as exc:
            assert "遮蔽" in str(exc), exc

        # local + user ⇒ local，且提示 user 被遮蔽
        write_config(root / "home", "deeparche.toml", "max_turns = 9\n")
        both = resolve_bootstrap_target(str(work), interactive=False)
        assert both.layer == "local", both
        assert "遮蔽" in both.notice and "用户级" in both.notice, both.notice
        try:
            resolve_bootstrap_target(str(work), "user", interactive=False)
            raise AssertionError("两层都有时写 user 竟被接受")
        except BootstrapTargetError as exc:
            assert "遮蔽" in str(exc), exc

        # 只有 user（删除 local）⇒ user 是唯一来源，写 local 必须拒绝
        shutil.rmtree(work / ".deeparche")
        only_user = resolve_bootstrap_target(str(work), interactive=False)
        assert only_user.layer == "user", only_user
        try:
            resolve_bootstrap_target(str(work), "local", interactive=False)
            raise AssertionError("user 唯一来源时 init local 竟静默接受")
        except BootstrapTargetError as exc:
            assert "--allow-shadow" in str(exc), exc
        shadow = resolve_bootstrap_target(
            str(work), "local", interactive=False, allow_shadow=True)
        assert shadow.layer == "local" and "遮蔽" in shadow.notice, shadow
        try:
            resolve_bootstrap_target(str(work), "local", interactive=False,
                                     intent="auth")
            raise AssertionError("auth 无 local 时竟接受")
        except BootstrapTargetError as exc:
            assert "config init --target local" in str(exc), exc
        assert resolve_bootstrap_target(str(work), "user",
                                        interactive=False).layer == "user"
        print("✅ bootstrap target 矩阵（无配置非交互报错 / 自动选层 / 遮蔽拒绝 / 同层）")
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_bootstrap_target_interactive_and_first_run_tip():
    """无配置 + 交互：询问 target → init → auth 同层 → CLI 提示。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli.auth import run_first_run_guide

    root = Path(tempfile.mkdtemp(prefix="cfg_bt_ask_"))
    old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for key in old:
        os.environ[key] = str(root / "home")
    work = root / "proj"
    work.mkdir(parents=True)
    old_isatty = sys.stdin.isatty
    sys.stdin.isatty = lambda: True
    buf = io.StringIO()
    try:
        with mock.patch.object(builtins, "input", return_value="2"), \
                mock.patch("deeparche.product.cli.auth.run_auth_wizard",
                           return_value=0) as wizard, \
                contextlib.redirect_stdout(buf):
            rc = run_first_run_guide("K", work_dir=work)
        out = buf.getvalue()
        assert rc == 0, out
        assert "配置层：user" in out, out
        assert "配置完成。" in out and "workspace_scaffold" in out, out
        assert wizard.call_args.args[0] == "user", wizard.call_args
        assert (root / "home" / ".deeparche" / "deeparche.toml").is_file()
        assert not (work / ".deeparche" / "deeparche.toml").exists()
        print("✅ 首次交互 target→init→auth 同层 + CLI 提示")
    finally:
        sys.stdin.isatty = old_isatty
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_no_upward_scan():
    """无向上扫描：父目录 toml 被忽略（v2 显式原则）。

    用户级独立于父目录（`tmp/home`）：`_patch_user_dir(tmp)` 会让**用户级**
    与父目录的本地级同路径（`tmp/.deeparche/`）——那时"被读到"来自用户级而非
    向上扫描，用例会失去判别力（2026-10-03 迁移实测：误判 99 被读）。
    """
    tmp = Path(tempfile.mkdtemp(prefix="cfg_noup_"))
    _patch_user_dir(tmp / "home")
    parent = tmp / "parent"
    write_config(parent, "deeparche.toml", 'max_turns = 99\n', encoding="utf-8")
    sub = parent / "a" / "b"
    sub.mkdir(parents=True)
    cfg = load_config(str(sub))
    assert cfg.get("max_turns") != 99, \
        f"父目录配置不应被读取: {cfg.get('max_turns')}"
    print("✅ 无向上扫描（父目录 toml 被忽略）")


def test_env_source_layer_exact_overrides_system():
    """`.env`：**只读来源层** + **精确 > 模糊**（2026-10-03 用户裁决）。

    断言**反转**说明：旧契约是"系统环境最高 + 本地>仓库>用户 三层叠加"；
    用户裁决为"来源层 `.env` 是**精确指定**，其中已配的键优先于系统环境变量；
    未被 `.env` 覆盖的键才回落系统环境"。两条断言因此与旧版**方向相反**。
    """
    tmp = Path(tempfile.mkdtemp(prefix="cfg_env_"))
    home = tmp / "home"
    _patch_user_dir(home)
    work = tmp / "proj"
    # 来源层（本地级）与**非来源层**（用户级）各写一个 .env
    write_config(work, ".env", "PROBE_EXACT=from_env\n")
    write_config(home, ".env", "PROBE_USER_ONLY=from_user\n")
    os.environ["PROBE_EXACT"] = "from_system"
    os.environ["PROBE_FALLBACK"] = "from_system_only"

    old_cwd = os.getcwd()
    os.chdir(str(work))
    try:
        load_env()
    finally:
        os.chdir(old_cwd)
    try:
        assert os.environ["PROBE_EXACT"] == "from_env", \
            f"来源层 .env 应覆盖系统环境: {os.environ['PROBE_EXACT']}"
        assert os.environ["PROBE_FALLBACK"] == "from_system_only", \
            ".env 未覆盖的键应回落系统环境"
        assert "PROBE_USER_ONLY" not in os.environ, \
            "非来源层的 .env 不得被读取（来源唯一——不再三层叠加）"
    finally:
        for k in ("PROBE_EXACT", "PROBE_FALLBACK", "PROBE_USER_ONLY"):
            os.environ.pop(k, None)
    print("✅ .env 精确 > 模糊（只读来源层；已配键覆盖系统变量；未覆盖键回落）")


def test_auth_writer_idempotent():
    """auth 写入器幂等：.env 替换/追加；toml 创建/追加/拒绝改写。"""
    from deeparche.product.process.auth import (
        write_env as _write_env,
        write_toml as _write_toml,
    )

    tmp = Path(tempfile.mkdtemp(prefix="auth_w_"))
    env_path = tmp / ".env"
    toml_path = tmp / "deeparche.toml"

    # .env：创建 → 追加第二键 → 替换第一键
    _write_env(env_path, "A_KEY", "a1")
    _write_env(env_path, "B_KEY", "b1")
    _write_env(env_path, "A_KEY", "a2")
    content = env_path.read_text(encoding="utf-8")
    assert "A_KEY=a2" in content and "A_KEY=a1" not in content
    assert "B_KEY=b1" in content

    # toml：创建 → 追加新节 → 拒绝同名节改写
    block1 = '[providers.v1]\napi_key = "${V1_API_KEY}"\n'
    r1 = _write_toml(toml_path, "v1", block1)
    assert r1 == "已创建" and "providers.v1" in toml_path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600, "新 .env 应 0600"
        assert stat.S_IMODE(toml_path.stat().st_mode) == 0o600, "新 toml 应 0600"
        os.chmod(env_path, 0o644)
        _write_env(env_path, "A_KEY", "a3")
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o644, "已有 0644 应保留"
        os.chmod(env_path, 0o600)
        _write_env(env_path, "A_KEY", "a4")
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600, "已有 0600 应保留"
        os.chmod(toml_path, 0o640)
    r2 = _write_toml(toml_path, "v2", '[providers.v2]\napi_key = "${V2_API_KEY}"\n')
    assert r2 == "已追加供应商节" and "providers.v2" in toml_path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(toml_path.stat().st_mode) == 0o640, "已有 toml 应保留"
    assert list((tmp / "config_backup").rglob("*.bak.*")), "追加已有 toml 应备份"
    r3 = _write_toml(toml_path, "v1", block1)
    assert "未改写" in r3 and "已存在同名供应商节" in r3
    bad = tmp / "bad.toml"
    bad.write_text("[broken toml\n", encoding="utf-8")
    try:
        _write_toml(bad, "v3", '[providers.v3]\napi_key = "${V3}"\n')
        raise AssertionError("非法 TOML 竟未拒写")
    except ValueError as exc:
        assert "非法" in str(exc), exc
    assert bad.read_text(encoding="utf-8") == "[broken toml\n"
    print("✅ auth 写入器幂等 + mode/backup（新 0600/已有 preserve；拒绝同名/非法 TOML）")


def test_auth_write_transaction_and_local_audit():
    """auth 成功：new .env 0600、TOML 可解析/回读、local audit 落点。"""
    import builtins
    import contextlib
    import io
    import tomllib
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    root = Path(tempfile.mkdtemp(prefix="auth_txn_"))
    work = root / "project"
    work.mkdir()
    old_input = builtins.input
    buf = io.StringIO()
    vals = iter(["v1", "Vendor", "https://example.invalid", "sk-secret",
                 "m1,m2", "m1"])
    builtins.input = lambda prompt="": next(vals)
    try:
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                contextlib.redirect_stdout(buf):
            rc = auth_mod.run_auth_wizard("local", work_dir=work)
    finally:
        builtins.input = old_input

    assert rc == 0, buf.getvalue()
    cfg = work / ".deeparche"
    env = cfg / ".env"
    toml = cfg / "deeparche.toml"
    assert env.is_file() and toml.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(env.stat().st_mode) == 0o600, "新 .env 应 0600"
        assert stat.S_IMODE(toml.stat().st_mode) == 0o600, "新 toml 应 0600"
    data = tomllib.loads(toml.read_text(encoding="utf-8"))
    assert data["providers"]["v1"]["api_key"] == "${V1_API_KEY}"
    assert data["providers"]["v1"]["models"] == ["m1", "m2"]
    audit = cfg / "audit.log"
    assert audit.is_file(), "local audit 应落在 work/.deeparche/audit.log"
    assert "v1" in audit.read_text(encoding="utf-8")
    assert "sk-secret" not in audit.read_text(encoding="utf-8"), "审计不得含密钥"
    print("✅ auth 成功事务：新 0600 + TOML 回读 + local audit 落点")


def test_auth_preflight_blocks_before_env():
    """已有同名 provider：预检在 .env/audit 之前拒绝。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    root = Path(tempfile.mkdtemp(prefix="auth_pre_"))
    work = root / "project"
    cfg = work / ".deeparche"
    cfg.mkdir(parents=True)
    env = cfg / ".env"
    env.write_text("OLD_KEY=old\n", encoding="utf-8")
    (cfg / "deeparche.toml").write_text(
        '[providers.v1]\napi_key = "${OLD_KEY}"\n', encoding="utf-8")
    old_input = builtins.input
    vals = iter(["v1", "", "", "sk-new", "", ""])
    builtins.input = lambda prompt="": next(vals)
    try:
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = auth_mod.run_auth_wizard("local", work_dir=work)
    finally:
        builtins.input = old_input
    assert rc == 1
    assert env.read_text(encoding="utf-8") == "OLD_KEY=old\n", "预检失败不得碰 .env"
    assert not (cfg / "audit.log").exists(), "预检失败不得写 audit"
    print("✅ auth 预检：已有 provider 时 .env/audit 不变")


def test_auth_write_rolls_back_on_toml_failure():
    """TOML 写入失败：新建 .env 必须回滚，audit 不落。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    work = Path(tempfile.mkdtemp(prefix="auth_rollback_")) / "project"
    work.mkdir()
    old_input = builtins.input
    vals = iter(["v1", "", "", "sk-secret", "", ""])
    builtins.input = lambda prompt="": next(vals)
    try:
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch("deeparche.product.process.auth.write_toml",
                           side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = auth_mod.run_auth_wizard("local", work_dir=work)
    finally:
        builtins.input = old_input
    assert rc == 1
    cfg = work / ".deeparche"
    assert not (cfg / ".env").exists(), "失败后 .env 应回滚删除"
    assert not (cfg / "deeparche.toml").exists()
    assert not (cfg / "audit.log").exists()
    print("✅ auth TOML 失败：.env 回滚、audit 不落")


def test_auth_user_audit_location():
    """user target：audit 落 ~/.deeparche/audit.log，不落项目。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    root = Path(tempfile.mkdtemp(prefix="auth_user_audit_"))
    home = root / "home"
    work = root / "project"
    home.mkdir()
    work.mkdir()
    old_env_vars = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
    os.environ["HOME"] = str(home)
    os.environ["USERPROFILE"] = str(home)
    old_input = builtins.input
    vals = iter(["v1", "", "", "sk-secret", "", ""])
    builtins.input = lambda prompt="": next(vals)
    try:
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = auth_mod.run_auth_wizard("user", work_dir=work)
    finally:
        builtins.input = old_input
        for key, value in old_env_vars.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    assert rc == 0
    assert (home / ".deeparche" / "audit.log").is_file(), "user audit 应在 home"
    assert not (work / ".deeparche" / "audit.log").exists(), "不得写项目 audit"
    print("✅ auth user target：audit 落在 ~/.deeparche/audit.log")


def test_auth_write_restores_previous_files():
    """TOML 失败：已有 .env/TOML 内容恢复到写入前。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    work = Path(tempfile.mkdtemp(prefix="auth_restore_")) / "project"
    cfg = work / ".deeparche"
    cfg.mkdir(parents=True)
    env = cfg / ".env"
    toml = cfg / "deeparche.toml"
    env.write_text("OLD_KEY=old\n", encoding="utf-8")
    toml.write_text("[display]\nverbose = false\n", encoding="utf-8")
    old_input = builtins.input
    vals = iter(["v1", "", "", "sk-secret", "", ""])
    builtins.input = lambda prompt="": next(vals)
    try:
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch("deeparche.product.process.auth.write_toml",
                           side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = auth_mod.run_auth_wizard("local", work_dir=work)
    finally:
        builtins.input = old_input
    assert rc == 1
    assert env.read_text(encoding="utf-8") == "OLD_KEY=old\n"
    assert toml.read_text(encoding="utf-8") == "[display]\nverbose = false\n"
    assert not (cfg / "audit.log").exists()
    print("✅ auth TOML 失败：已有 .env/TOML 原文恢复")


def test_auth_audit_failure_rolls_back():
    """audit 失败也属事务失败：配置回滚、失败可见。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    work = Path(tempfile.mkdtemp(prefix="auth_audit_fail_")) / "project"
    work.mkdir()
    old_input = builtins.input
    vals = iter(["v1", "", "", "sk-secret", "", ""])
    builtins.input = lambda prompt="": next(vals)
    try:
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                mock.patch("deeparche.product.process.auth.audit_auth",
                           side_effect=RuntimeError("audit down")), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = auth_mod.run_auth_wizard("local", work_dir=work)
    finally:
        builtins.input = old_input
    assert rc == 1
    cfg = work / ".deeparche"
    assert not (cfg / ".env").exists()
    assert not (cfg / "deeparche.toml").exists()
    print("✅ auth audit 失败：配置回滚")


def _auth_existing_work(prefix: str):
    work = Path(tempfile.mkdtemp(prefix=prefix)) / "project"
    cfg = work / ".deeparche"
    cfg.mkdir(parents=True)
    toml = cfg / "deeparche.toml"
    env = cfg / ".env"
    toml.write_text(
        '[providers.mimo]\nname = "MiMo"\n'
        'base_url = "https://old.example/v1"\n'
        'api_key = "${MIMO_API_KEY}"\n'
        '# preserve provider comment\n'
        '[display]\nverbose = false  # preserve display comment\n',
        encoding="utf-8")
    return work, cfg, toml, env


def _run_auth_with_inputs(work, values, *, provider=None, mode=None):
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod
    old_input = builtins.input
    vals = iter(values)
    builtins.input = lambda prompt="": next(vals)
    buf = io.StringIO()
    try:
        with mock.patch.object(auth_mod.sys.stdin, "isatty",
                               return_value=False), \
                contextlib.redirect_stdout(buf):
            rc = auth_mod.run_auth_wizard(
                "local", work_dir=work, provider_id=provider, mode=mode)
    finally:
        builtins.input = old_input
    return rc, buf.getvalue()


def test_auth_existing_reauth_only_env():
    """既有 ${VAR} 未配置：reauth 只写 .env，TOML 逐字不变。"""
    import os
    work, cfg, toml, env = _auth_existing_work("auth_reauth_")
    old = os.environ.pop("MIMO_API_KEY", None)
    try:
        before = toml.read_bytes()
        rc, out = _run_auth_with_inputs(
            work, ["sk-new"], provider="mimo", mode="reauth")
        assert rc == 0, out
        assert "sk-new" not in out, "reauth stdout 泄漏密钥"
        assert toml.read_bytes() == before, "reauth 不得改 TOML"
        assert "MIMO_API_KEY=sk-new" in env.read_text(encoding="utf-8")
        assert "mode=reauth" in (cfg / "audit.log").read_text(encoding="utf-8")
    finally:
        if old is not None:
            os.environ["MIMO_API_KEY"] = old
    print("✅ auth existing reauth：只写 .env，TOML hash 不变，audit=reauth")


def test_auth_configured_reauth_needs_confirmation():
    """已有可用凭证：二次确认；拒绝时 env/TOML/audit 不变。"""
    import os
    work, cfg, toml, env = _auth_existing_work("auth_confirm_")
    env.write_text("MIMO_API_KEY=old\n", encoding="utf-8")
    old = os.environ.pop("MIMO_API_KEY", None)
    try:
        before_toml = toml.read_bytes()
        before_env = env.read_bytes()
        rc, out = _run_auth_with_inputs(
            work, ["n"], provider="mimo", mode="reauth")
        assert rc == 1 and "已取消" in out, out
        assert toml.read_bytes() == before_toml
        assert env.read_bytes() == before_env
        rc, out = _run_auth_with_inputs(
            work, ["y", "new"], provider="mimo", mode="reauth")
        assert rc == 0, out
        assert "MIMO_API_KEY=new" in env.read_text(encoding="utf-8")
        assert toml.read_bytes() == before_toml
    finally:
        if old is not None:
            os.environ["MIMO_API_KEY"] = old
    print("✅ auth configured reauth：二次确认；拒绝不改写，确认只改 .env")


def test_auth_reconfigure_updates_definition_preserves_rest():
    """reconfigure：更新 provider 字段，保留其它节/注释，备份+回读。"""
    import os
    import tomllib
    work, cfg, toml, env = _auth_existing_work("auth_reconf_")
    old = os.environ.pop("MIMO_API_KEY", None)
    try:
        rc, out = _run_auth_with_inputs(
            work, ["MiMo2", "https://new.example/v1", "sk-new",
                   "m1,m2", "m2", "y"],
            provider="mimo", mode="reconfigure")
        assert rc == 0, out
        text = toml.read_text(encoding="utf-8")
        data = tomllib.loads(text)
        assert data["providers"]["mimo"]["name"] == "MiMo2"
        assert data["providers"]["mimo"]["base_url"] == "https://new.example/v1"
        assert data["providers"]["mimo"]["models"] == ["m1", "m2"]
        assert data["providers"]["mimo"]["api_key"] == "${MIMO_API_KEY}"
        assert data["display"]["verbose"] is False
        assert "preserve provider comment" in text
        assert "preserve display comment" in text
        assert "MIMO_API_KEY=sk-new" in env.read_text(encoding="utf-8")
        assert list((cfg / "config_backup").rglob("*.bak.*")), "缺少备份"
        assert "mode=reconfigure" in (cfg / "audit.log").read_text(encoding="utf-8")
    finally:
        if old is not None:
            os.environ["MIMO_API_KEY"] = old
    print("✅ auth reconfigure：字段更新 + 其他节/注释保留 + 备份/回读")


def test_auth_plaintext_and_invalid_and_non_tty_are_safe():
    """明文不 env 覆盖；非法 TOML 不写；非 TTY existing 不静默选择。"""
    import os
    work, cfg, toml, env = _auth_existing_work("auth_safe_")
    old = os.environ.pop("MIMO_API_KEY", None)
    try:
        toml.write_text(
            '[providers.mimo]\nbase_url = "https://x"\n'
            'api_key = "sk-plain"\n', encoding="utf-8")
        before = toml.read_bytes()
        rc, out = _run_auth_with_inputs(
            work, ["sk-new"], provider="mimo", mode="reauth")
        assert rc == 1 and "明文" in out, out
        assert toml.read_bytes() == before

        rc, out = _run_auth_with_inputs(work, [], provider="mimo")
        assert rc == 1 and "--reauth" in out, out

        toml.write_text("[broken toml\n", encoding="utf-8")
        before = toml.read_bytes()
        rc, out = _run_auth_with_inputs(
            work, [], provider="mimo", mode="reauth")
        assert rc == 1 and "非法" in out, out
        assert not env.exists()
        assert not (cfg / "audit.log").exists()
    finally:
        if old is not None:
            os.environ["MIMO_API_KEY"] = old
    print("✅ auth 明文/非法 TOML/非 TTY existing：可见拒绝且不落盘")


def test_auth_secret_redaction_and_missing_key_reconfigure():
    """reconfigure 不显示明文 secret；缺失 api_key 可 reconfigure 修复。"""
    import os
    import tomllib
    from unittest import mock
    from deeparche.product.process import auth as auth_api

    work, cfg, toml, env = _auth_existing_work("auth_redact_")
    old = os.environ.pop("MIMO_API_KEY", None)
    try:
        secret = "sk-live-secret"
        toml.write_text(
            f'[providers.mimo]\nname = "MiMo"\nbase_url = "https://x"\n'
            f'api_key = "{secret}"\n', encoding="utf-8")
        rc, out = _run_auth_with_inputs(
            work, ["MiMo2", "https://new", "sk-new", "m1", "m1", "y"],
            provider="mimo", mode="reconfigure")
        assert rc == 0, out
        assert secret not in out, "reconfigure stdout 泄漏明文 secret"
        data = tomllib.loads(toml.read_text(encoding="utf-8"))
        assert data["providers"]["mimo"]["api_key"] == "${MIMO_API_KEY}"

        # 错误路径也不得把旧 secret 放进异常文本。
        rc, out = _run_auth_with_inputs(
            work, ["MiMo3", "https://new2", "sk-new2", "m1", "m1", "y"],
            provider="mimo", mode="reconfigure")
        assert rc == 0, out
        before = toml.read_bytes()
        with mock.patch.object(
                auth_api, "_update_toml",
                side_effect=RuntimeError("backend rejected sk-new3")):
            rc, out = _run_auth_with_inputs(
                work, ["MiMo4", "https://new3", "sk-new3", "m1", "m1", "y"],
                provider="mimo", mode="reconfigure")
        assert rc == 1 and secret not in out, out
        assert toml.read_bytes() == before, "失败回滚应恢复 TOML"

        # api_key 缺失：reconfigure 用约定变量修复。
        missing, mcfg, mtoml, menv = _auth_existing_work("auth_missing_")
        mtoml.write_text(
            '[providers.mimo]\nname = "MiMo"\nbase_url = "https://x"\n',
            encoding="utf-8")
        rc, out = _run_auth_with_inputs(
            missing, ["MiMo", "https://x", "sk-missing", "m1", "m1", "y"],
            provider="mimo", mode="reconfigure")
        assert rc == 0, out
        mdata = tomllib.loads(mtoml.read_text(encoding="utf-8"))
        assert mdata["providers"]["mimo"]["api_key"] == "${MIMO_API_KEY}"
        assert "sk-missing" not in out
    finally:
        if old is not None:
            os.environ["MIMO_API_KEY"] = old
    print("✅ auth secret redaction：diff/错误不泄漏；缺失 api_key reconfigure 修复")


def test_config_new_file_modes():
    """`/config` 新建 deeparche=0600 / permissions=0644（已有 preserve）。"""
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.actions.config import run_config

    work = Path(tempfile.mkdtemp(prefix="cfg_new_mode_"))
    write_config(work, ".env", "PROBE=1\n")   # 让来源层固定为 local
    ctx = CommandContext(work_dir=str(work))
    out: list[tuple[str, str]] = []
    ctx.emit = lambda text, level="info": out.append((level, text))
    assert run_config(ctx, "--file deeparche set approval.tool_confirmation false")
    assert run_config(ctx, "--file permissions set approval.tool_confirmation false")
    deep = work / ".deeparche" / "deeparche.toml"
    perm = work / ".deeparche" / "permissions.toml"
    assert deep.is_file() and perm.is_file(), out
    import tomllib
    assert tomllib.loads(deep.read_text(encoding="utf-8"))[
        "approval"]["tool_confirmation"] is False
    assert tomllib.loads(perm.read_text(encoding="utf-8"))[
        "approval"]["tool_confirmation"] is False
    if os.name == "posix":
        assert stat.S_IMODE(deep.stat().st_mode) == 0o600, "deeparche 新文件应 0600"
        assert stat.S_IMODE(perm.stat().st_mode) == 0o644, "permissions 新文件应 0644"
    print("✅ /config 新建 mode（deeparche 0600 / permissions 0644）")


def test_toml_quote_escaping():
    """TOML 转义（2026-08-15 F3 加固——注入防御）。"""
    from deeparche.product.process.auth import _provider_block
    block = _provider_block("evil", 'a"b', "https://x/\n# 注入", "E_API_KEY",
                            ["m1"], 'd"m')
    assert 'name = "a\\"b"' in block, f"引号应转义: {block}"
    assert "\\n" in block and "\n# 注入" not in block, "换行应转义"
    # 产物可被 tomllib 解析（无注入节）
    import tomllib
    parsed = tomllib.loads(block)
    assert parsed["providers"]["evil"]["name"] == 'a"b'
    assert "injected" not in parsed, "不应注入额外节"
    print("✅ TOML 转义（引号/换行——注入防御 + tomllib 可解析）")


def test_dach_env_overrides():
    """DACH_CONFIG_FILE / DACH_LOCAL_DIR 环境变量覆盖（2026-08-15 F5）。"""
    tmp = Path(tempfile.mkdtemp(prefix="cfg_override_"))
    _patch_user_dir(tmp)
    os.environ["DACH_CONFIG_FILE"] = "product.toml"
    os.environ["DACH_LOCAL_DIR"] = ".product"
    try:
        local_dir = tmp / ".product"
        local_dir.mkdir(exist_ok=True)
        (local_dir / "product.toml").write_text(
            "max_turns = 55\nthinking = true\n", encoding="utf-8")
        cfg = load_config(str(tmp))
        assert cfg.get("max_turns") == 55, "本地级（自定义目录名+文件名）应生效"
        assert cfg.get("thinking") is True
        assert local_config_path(str(tmp)) == tmp / ".product" / "product.toml"
    finally:
        os.environ.pop("DACH_CONFIG_FILE", None)
        os.environ.pop("DACH_LOCAL_DIR", None)
    print("✅ DACH_CONFIG_FILE/DACH_LOCAL_DIR 覆盖（派生产品零改代码）")


def test_first_run_guide_non_tty():
    """首次引导非交互：无现有来源 ⇒ 可见报错 + 退出码 1（不静默选层）。"""
    import contextlib
    import io
    from deeparche.product.cli.auth import run_first_run_guide

    root = Path(tempfile.mkdtemp(prefix="cfg_first_"))
    old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for key in old:
        os.environ[key] = str(root / "home")
    real_isatty = sys.stdin.isatty
    sys.stdin.isatty = lambda: False
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = run_first_run_guide("SMOKE_API_KEY", work_dir=root / "proj")
    finally:
        sys.stdin.isatty = real_isatty
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    out = buf.getvalue()
    assert rc == 1, rc
    assert "非交互环境" in out and "target" in out, out
    print("✅ 首次配置引导非交互路径（可见报错 + 退出码）")


def test_auth_command_registered():
    """/auth 业务命令注册（2026-08-15 F2）。"""
    from deeparche.product.api.commands import CommandContext, register_commands
    from deeparche.core.tools import ToolRegistry
    reg = ToolRegistry()
    register_commands(reg)
    spec = reg.find_command("/auth")
    assert spec is not None, "/auth 应注册"
    ctx = CommandContext()
    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    spec.handler(ctx, "")
    assert any("config auth" in f for f in feedback), feedback
    print("✅ /auth 业务命令注册（两级指引文案）")


def test_provider_id_validation():
    """供应商 id 校验（2026-08-16 审查修复 BUG-3——toml 节头注入/嵌套）。"""
    from deeparche.product.process.auth import validate_provider_id
    for ok in ("myvendor", "my-vendor_2", "X123"):
        assert validate_provider_id(ok), f"{ok} 应合法"
    for bad in ("a.b", 'a"b', "a]b", "a b", "a/b", ""):
        assert not validate_provider_id(bad), f"{bad} 应非法"
    print("✅ 供应商 id 校验（点号嵌套/引号注入拒绝）")


def test_auth_paths_follow_dach_overrides():
    """auth 写路径遵循 DACH 覆盖（2026-08-16 审查修复 BUG-2）。"""
    from deeparche.product.cli.auth import run_auth_wizard
    import builtins
    import contextlib
    import io

    tmp = Path(tempfile.mkdtemp(prefix="auth_dach_"))
    os.environ["DACH_CONFIG_FILE"] = "product.toml"
    os.environ["DACH_LOCAL_DIR"] = ".product"
    old_cwd = os.getcwd()
    old_input = builtins.input
    os.chdir(str(tmp))
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = run_auth_wizard("local")
    finally:
        builtins.input = old_input
        os.chdir(old_cwd)
        os.environ.pop("DACH_CONFIG_FILE", None)
        os.environ.pop("DACH_LOCAL_DIR", None)
    assert rc == 130, f"EOF 应优雅取消 130: {rc}"
    # 未写入任何文件（EOF 在首问即取消）——目录名一致性由公开函数保证
    assert not (tmp / ".deeparche").exists(), "不应创建默认名目录"
    print("✅ auth 写路径遵循 DACH 覆盖（公开函数单一来源）")


def test_auth_prescan_broken_toml():
    """config auth 预扫：toml 损坏时 auth 仍可运行（2026-08-16 BUG-1——自救）。"""
    import builtins
    import contextlib
    import io

    tmp = Path(tempfile.mkdtemp(prefix="auth_prescan_"))
    _patch_user_dir(tmp)
    write_config(tmp, "deeparche.toml", "[broken toml 故意损坏\n", encoding="utf-8")
    old_cwd = os.getcwd()
    old_argv = sys.argv
    old_input = builtins.input
    os.chdir(str(tmp))
    sys.argv = ["deeparche-cli", "config", "auth", "--target", "local"]
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    buf = io.StringIO()
    try:
        from deeparche.product.cli.main import main
        with contextlib.redirect_stdout(buf):
            main()
        assert False, "auth 分支应 sys.exit（130）"
    except SystemExit as e:
        assert e.code == 130, f"EOF 取消退出码 130: {e.code}"
    finally:
        builtins.input = old_input
        sys.argv = old_argv
        os.chdir(old_cwd)
    print("✅ config auth 预扫（toml 损坏仍可自救——不崩于 load_config）")


def test_defaults_have_no_legacy_safety():
    """内置默认不含 [safety]（零兼容）：空配置合并结果不应携带旧节。"""
    from deeparche.product.orch.config import DEFAULTS
    assert "safety" not in DEFAULTS, f"DEFAULTS 仍含 safety: {DEFAULTS.get('safety')}"
    tmp = Path(tempfile.mkdtemp(prefix="cfg_nosafety_"))
    _patch_user_dir(tmp)
    cfg = load_config(str(tmp))
    assert "safety" not in cfg, f"空配置合并结果不应含 safety: {cfg.get('safety')}"
    print("✅ 内置默认无 [safety]（废弃告警不再对空配置误报）")


def test_config_composition_foundation():
    """OUT-000308/314：list 字段组合（extend/replace）与零兼容旧字段拒绝。

    覆盖：默认 extend、replace 覆盖、空数组语义、旧 *_extend/_replace
    出现即 fail-visible、路径 identity、`[tools.file]` / media / sandbox /
    发现集合 / 缺失工具 manifest warning+skip。
    """
    import warnings

    from deeparche.product.orch.config_compose import (
        ConfigComposeError,
        path_identity,
        resolve_agent_directory_settings,
        resolve_file_tools_config,
        resolve_instruction_settings,
        resolve_list_setting,
        resolve_media_exts,
        resolve_skill_directories,
        resolve_tool_paths,
        map_merge,
    )
    from deeparche.product.orch.sandbox_policy import (
        resolve_sandbox_env_whitelist,
    )

    # 基础：extend（默认）/ replace / [] 语义
    assert resolve_list_setting(
        {"items": ["b", "b"]}, "items", default=("a",)) == ["a", "b"]
    assert resolve_list_setting(
        {"items": ["b"], "items_mode": "replace"},
        "items", default=("a",)) == ["b"]
    assert resolve_list_setting(
        {"items": []}, "items", default=("a",)) == ["a"]
    assert resolve_list_setting(
        {"items": [], "items_mode": "replace"},
        "items", default=("a",)) == []

    # map_merge：映射键级覆盖；数组整体替换（不递归拼接）
    merged = map_merge(
        {"providers": {"p": {"pricing": {"a": 1, "b": 1},
                             "models": ["m1"]}},
         "workspace": {"one": 1}, "prompts": {"p1": "base"}},
        {"providers": {"p": {"pricing": {"b": 2, "c": 3},
                             "models": ["m2"]}},
         "workspace": {"two": 2}, "prompts": {"p2": "override"}},
    )
    assert merged["providers"]["p"]["pricing"] == {"a": 1, "b": 2, "c": 3}
    assert merged["providers"]["p"]["models"] == ["m2"]
    assert merged["workspace"] == {"one": 1, "two": 2}
    assert merged["prompts"] == {"p1": "base", "p2": "override"}

    # 旧 *_extend/*_replace 不再识别/报错；当前 X + X_mode 语义继续生效
    assert resolve_list_setting(
        {"items": ["a"], "items_extend": ["b"]}, "items") == ["a"]
    assert resolve_list_setting(
        {"items_extend": ["b"]}, "items", default=("a",)) == ["a"]
    for bad in (
        {"items": ["a"], "items_mode": "nope"},
        {"items": "not-a-list"},
    ):
        try:
            resolve_list_setting(bad, "items")
            raise AssertionError(f"坏配置未报错: {bad}")
        except ConfigComposeError:
            pass

    # 路径 identity：相对/绝对归一与 expanduser；保持首次出现的原值
    assert path_identity("./a/../b") == path_identity("b")
    assert resolve_tool_paths(
        {"paths": ["tools/a.toml", "./tools/a.toml", "tools/b.toml"]}
    ) == ["tools/a.toml", "tools/b.toml"]
    assert resolve_instruction_settings(
        {"agent": {"instructions_files": ["A.md", "./A.md"]}}).values == ("A.md",)
    assert resolve_agent_directory_settings(
        {"agents": {"directories": ["d", "./d"]}}).values == ("d",)

    # settings：replace 必须关闭默认锚定；replace + [] 可见高风险提示
    ads = resolve_agent_directory_settings(
        {"agents": {"directories": ["d"], "directories_mode": "replace"}})
    assert ads.values == ("d",) and ads.mode == "replace"
    assert ads.include_defaults is False
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        empty_ads = resolve_agent_directory_settings(
            {"agents": {"directories": [], "directories_mode": "replace"}})
    assert empty_ads.values == () and empty_ads.include_defaults is False
    assert any("replace + []" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]

    ins = resolve_instruction_settings(
        {"agent": {"instructions_files": ["x.md"],
                   "instructions_files_mode": "replace"}})
    assert ins.values == ("x.md",) and ins.include_anchors is False
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        empty_ins = resolve_instruction_settings(
            {"agent": {"instructions_files": [],
                       "instructions_files_mode": "replace"}})
    assert empty_ins.values == () and empty_ins.include_anchors is False
    assert any("replace + []" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    assert resolve_instruction_settings(
        {"agent": {"instructions_files": ["x.md"]}}).include_anchors is True

    from deeparche.product.orch.config_compose import composition_summary
    _summary = composition_summary({
        "agents": {"directories": ["x"], "directories_mode": "replace"},
        "tools": {"file": {"skip_dirs": [], "skip_dirs_mode": "replace"}},
    })
    assert any("[agents].directories=replace" in line for line in _summary), _summary
    assert any("[tools.file].skip_dirs=replace" in line for line in _summary), _summary

    # `[tools.file]`：skip_* 交给 builtin 合并；ignore_files 产品默认 extend
    fc = resolve_file_tools_config({
        "skip_dirs": ["generated"],
        "skip_dirs_mode": "extend",
        "readonly_paths": [],
        "readonly_paths_mode": "replace",
        "ignore_files": [".cursorignore"],
    })
    assert fc["skip_dirs"] == ["generated"] and fc["skip_dirs_mode"] == "extend"
    assert fc["readonly_paths"] == [] and fc["readonly_paths_mode"] == "replace"
    assert fc["ignore_files"] == [
        ".gitignore", ".deeparcheignore", ".cursorignore"]

    # 产品接线：product_tools_config 也走同一组合器（含 .deeparche 注入）
    from deeparche.product.tools.registry import product_tools_config
    pfc = product_tools_config({"file": {
        "skip_dirs": ["generated"],
        "skip_dirs_mode": "extend",
        "ignore_files": [".cursorignore"],
        "ignore_files_mode": "replace",
    }})
    assert pfc["skip_dirs"] == ["generated", ".deeparche"]
    assert pfc["ignore_files"] == [".cursorignore"]

    # 媒体：默认 extend；replace 覆盖
    media_default = resolve_media_exts({"media": {}})
    assert ".png" in media_default and ".mp4" in media_default
    assert resolve_media_exts({"media": {
        "media_exts": [], "media_exts_mode": "replace"}}) == frozenset()
    assert resolve_media_exts({"media": {
        "media_exts": [".png"]}}) == media_default
    assert resolve_media_exts({"media": {
        "media_exts": [".png"], "media_exts_mode": "replace"}}) == frozenset({".png"})

    # sandbox：None = 未配置（core 默认）；extend + [] = 默认；replace + [] = 清空
    assert resolve_sandbox_env_whitelist({}) is None
    ext = resolve_sandbox_env_whitelist({
        "sandbox": {"env_whitelist": ["HTTP_PROXY"]}})
    assert ext is not None and "HTTP_PROXY" in ext and "PATH" in ext
    assert resolve_sandbox_env_whitelist({
        "sandbox": {"env_whitelist": [], "env_whitelist_mode": "replace"}}) == []

    # 发现集合：replace 完全接管（技能默认目录不再注入）
    assert resolve_skill_directories({
        "skills": {"directories": ["x"], "directories_mode": "replace"}},
        defaults=("d1", "d2")) == ["x"]
    assert resolve_skill_directories({
        "skills": {"directories": ["x"]}}, defaults=("d1", "d2")) == ["d1", "d2", "x"]

    # 缺失工具 manifest：warning + skip，不阻断（OUT-000307 行为保留）
    from deeparche.product.orch.tools_loader import load_tool_registrars
    with tempfile.TemporaryDirectory(prefix="cfg_compose_") as work:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            regs = load_tool_registrars(["missing/tool.toml"], work)
    assert regs == [], "缺失 manifest 应被跳过"
    assert any("已跳过不可用工具包" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    print("✅ 配置组合基础（extend/replace/旧字段拒绝/identity/过滤/缺失跳过）")


def test_file_text_encodings_config():
    """`[tools.file].text_encodings`：字符串数组 + codec 校验 + 产品单源返回。"""
    from deeparche.product.orch.config_compose import (
        ConfigComposeError,
        resolve_file_tools_config,
    )
    from deeparche.product.tools.registry import product_tools_config

    fc = resolve_file_tools_config({"text_encodings": ["GBK", "shift_jis"]})
    assert fc["text_encodings"] == ["gbk", "shift_jis"]
    assert resolve_file_tools_config({})["text_encodings"] == []
    # product_tools_config 仍返回同一策略（供各消费者注入）
    pfc = product_tools_config({"file": {"text_encodings": ["gbk"]}})
    assert pfc["text_encodings"] == ["gbk"]

    bad_values = (
        "gbk",                    # 字符串不是数组
        1,                        # 非数组
        {"gbk": True},            # 映射不是数组
        ["gbk", 1],               # 项不是字符串
        ["gbk", ""],              # 空项
        ["no-such-codec"],        # 未知 codec
    )
    for bad in bad_values:
        try:
            resolve_file_tools_config({"text_encodings": bad})
        except (ConfigComposeError, ValueError) as exc:
            assert "[tools.file]" in str(exc), (bad, exc)
        else:
            raise AssertionError(f"应 fail-visible: {bad!r}")
    print("✅ [tools.file].text_encodings：字符串数组 + codec 校验 + 产品返回")


def test_mode_only_semantics():
    """DEC-000078 A：X_mode 无 X 是显式声明（replace=[] / extend=默认）。"""
    from deeparche.product.orch.config_compose import (
        resolve_agent_directory_settings,
        resolve_file_tools_config,
        resolve_instruction_settings,
        resolve_list_setting,
        resolve_media_exts,
        resolve_skill_directories,
        resolve_tool_paths,
    )
    from deeparche.product.orch.sandbox_policy import (
        resolve_sandbox_env_whitelist,
    )

    # env：mode-only replace 清空，extend 默认；未配置 None
    assert resolve_sandbox_env_whitelist({
        "sandbox": {"env_whitelist_mode": "replace"}}) == []
    env_ext = resolve_sandbox_env_whitelist({
        "sandbox": {"env_whitelist_mode": "extend"}})
    assert env_ext is not None and "PATH" in env_ext
    assert resolve_sandbox_env_whitelist({}) is None

    # media
    assert resolve_media_exts({
        "media": {"media_exts_mode": "replace"}}) == frozenset()
    assert ".png" in resolve_media_exts({
        "media": {"media_exts_mode": "extend"}})

    # skills
    assert resolve_skill_directories({
        "skills": {"directories_mode": "replace"}},
        defaults=("d1", "d2")) == []
    assert resolve_skill_directories({
        "skills": {"directories_mode": "extend"}},
        defaults=("d1", "d2")) == ["d1", "d2"]

    # agents / instructions settings
    ads = resolve_agent_directory_settings(
        {"agents": {"directories_mode": "replace"}})
    assert ads.values == () and ads.configured is True
    assert ads.include_defaults is False
    assert resolve_agent_directory_settings(
        {"agents": {"directories_mode": "extend"}}).include_defaults is True
    ins = resolve_instruction_settings(
        {"agent": {"instructions_files_mode": "replace"}})
    assert ins.values == () and ins.configured is True
    assert ins.include_anchors is False
    assert resolve_instruction_settings(
        {"agent": {"instructions_files_mode": "extend"}}).include_anchors is True

    # tools.paths
    assert resolve_tool_paths({"tools": {"paths_mode": "replace"}}) == []
    assert resolve_tool_paths({"tools": {"paths_mode": "extend"}}) == []

    # [tools.file]：skip_* / ignore_files
    fc = resolve_file_tools_config({
        "skip_dirs_mode": "replace",
        "skip_files_mode": "replace",
        "readonly_paths_mode": "replace",
        "ignore_files_mode": "replace",
    })
    assert fc["skip_dirs"] == [] and fc["skip_files"] == []
    assert fc["readonly_paths"] == [] and fc["ignore_files"] == []
    assert fc["skip_dirs_mode"] == "replace"
    fc_ext = resolve_file_tools_config({"ignore_files_mode": "extend"})
    assert fc_ext["ignore_files"] == [".gitignore", ".deeparcheignore"]

    # 实际 skill consumer：mode-only replace 不保留默认技能目录
    from deeparche.product.orch.app import make_skill_manager
    with tempfile.TemporaryDirectory(prefix="cfg_mode_skill_") as work:
        mgr = make_skill_manager(
            work, {"skills": {"directories_mode": "replace"}})
        assert mgr.resolved_directories() == []

    # snapshot.exclude（generic mode-only）
    assert resolve_list_setting(
        {"exclude_mode": "replace"}, "exclude", path="[snapshot]") == []
    assert resolve_list_setting(
        {"exclude_mode": "extend"}, "exclude", default=("x",),
        path="[snapshot]") == ["x"]

    # 显式空值仍遵循 replace/extend
    assert resolve_list_setting(
        {"items": [], "items_mode": "replace"}, "items",
        default=("a",)) == []
    assert resolve_list_setting(
        {"items": [], "items_mode": "extend"}, "items",
        default=("a",)) == ["a"]
    print("✅ DEC-078 mode-only：replace=空 / extend=默认（全字段）")


def test_auth_invalid_provider_shape_fail_visible_no_write():
    """B10/M2：providers 非表 / provider 非表 / api_key 非字符串不写 .env/audit。"""
    import builtins
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.cli import auth as auth_mod

    cases = [
        ('providers = "not-a-table"\n', "providers 非表"),
        ('[providers.bad]\napi_key = [1, 2]\n', "api_key 非字符串"),
        ('providers.bad = "not-a-section"\n', "provider 非表"),
    ]
    for body, label in cases:
        root = Path(tempfile.mkdtemp(prefix="auth_shape_"))
        cfg = root / "project" / ".deeparche"
        cfg.mkdir(parents=True)
        env = cfg / ".env"
        toml = cfg / "deeparche.toml"
        env.write_text("OLD_KEY=old\n", encoding="utf-8")
        toml.write_text(body, encoding="utf-8")
        with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = auth_mod.run_auth_wizard(
                "local", work_dir=cfg.parent, provider_id="bad")
        assert rc == 1, (label, rc)
        assert env.read_text(encoding="utf-8") == "OLD_KEY=old\n", label
        assert not (cfg / "audit.log").exists(), label
        assert toml.read_text(encoding="utf-8") == body, label
    print("✅ B10/M2：非法 provider 形状 fail-visible，不写 env/audit")

def test_auth_new_does_not_ignore_toml_refusal():
    """B10：write_toml 返回未改写时 commit_new 必须失败并回滚 .env。"""
    import contextlib
    import io
    from unittest import mock
    from deeparche.product.process import auth as auth_api

    root = Path(tempfile.mkdtemp(prefix="auth_refuse_"))
    cfg = root / "project" / ".deeparche"
    cfg.mkdir(parents=True)
    env = cfg / ".env"
    toml = cfg / "deeparche.toml"
    fields = {
        "name": "Bad", "base_url": "https://example.invalid",
        "api_key": "${BAD_API_KEY}", "models": ["m"],
        "default_model": "m", "_key": "sk-secret",
    }
    with mock.patch.object(auth_api, "_preflight_toml", lambda *a: None), \
            mock.patch.object(auth_api, "write_toml",
                              return_value="已存在同名供应商节——未改写"), \
            contextlib.redirect_stdout(io.StringIO()):
        rc = auth_api.commit_new_provider(
            "bad", fields, target="local", env_path=env, toml_path=toml,
            cfg_dir=cfg, note="test")
    assert rc == 1
    assert not env.exists(), "TOML 拒绝后不得留下 .env"
    assert not (cfg / "audit.log").exists()
    print("✅ B10：TOML 未写入不再被当成成功，env 回滚")

def test_auth_command_subcommands_and_help_spec():
    """/auth 子命令与 /help /auth 使用同一 auth spec。"""
    from types import SimpleNamespace
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands, CommandContext
    from deeparche.product.orch.actions.base import cmd_help
    from deeparche.product.orch.command_args import (
        AUTH_SUBCOMMANDS, STATIC_ARGS,
    )

    reg = ToolRegistry()
    register_commands(reg)
    spec = reg.find_command("/auth")
    assert spec is not None and spec.grammar is not None, spec
    assert spec.grammar.label_source == "auth_args", spec.grammar
    for sub in ("reauth", "reconfigure"):
        node = spec.grammar.subcommands[sub]
        assert node.positionals[0].source == "providers", node
    assert STATIC_ARGS["auth_args"] == AUTH_SUBCOMMANDS
    assert all(v in spec.help for v, _l, _f in AUTH_SUBCOMMANDS)

    ctx = CommandContext()
    out: list[str] = []
    ctx.emit = lambda text, level="info": out.append(text)
    ctx.providers = {"mimo": SimpleNamespace(
        api_key="sk-secret", base_url="https://example.invalid")}
    ctx.provider = "mimo"
    ctx.model = "m"
    ctx.work_dir = tempfile.mkdtemp(prefix="auth_cmd_")

    spec.handler(ctx, "")
    guide = list(out)
    out.clear()
    spec.handler(ctx, "guide")
    assert out == guide
    out.clear()
    spec.handler(ctx, "help")
    help_text = "\n".join(out)
    assert all(v in help_text for v, _l, _f in AUTH_SUBCOMMANDS), help_text
    out.clear()
    spec.handler(ctx, "status")
    status = "\n".join(out)
    assert "mimo" in status and "sk-secret" not in status, status
    out.clear()
    spec.handler(ctx, "reauth mimo")
    assert any("deeparche config auth --provider mimo --reauth" in x
               for x in out), out
    out.clear()
    spec.handler(ctx, "reconfigure mimo")
    assert any("deeparche config auth --provider mimo --reconfigure" in x
               for x in out), out
    out.clear()
    spec.handler(ctx, 'reauth "mimo x"')
    assert any('--provider "mimo x" --reauth' in x for x in out), out
    out.clear()
    r = spec.handler(ctx, "status extra")
    assert not r.ok and "尾随" in "\n".join(out), out
    out.clear()
    hctx = SimpleNamespace(master_tools=reg, local_commands={},
                           emit=lambda text, level="info": out.append(text))
    cmd_help(hctx, "auth")
    full = "\n".join(out)
    assert all(v in full for v, _l, _f in AUTH_SUBCOMMANDS), full
    print("✅ /auth 子命令 + /help /auth 同源 spec")

def test_init_local_shadow_and_auth_boundary():
    """init local 可显式遮蔽 user；auth 不创建 local。"""
    import builtins
    from unittest import mock

    root = Path(tempfile.mkdtemp(prefix="init_shadow_"))
    old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for key in old:
        os.environ[key] = str(root / "home")
    work = root / "proj"
    work.mkdir(parents=True)
    try:
        write_config(root / "home", "deeparche.toml", "max_turns = 9\n")
        assert resolve_config_source(str(work)).layer == "user"
        try:
            resolve_bootstrap_target(str(work), "local", interactive=False)
        except BootstrapTargetError as exc:
            assert "--allow-shadow" in str(exc), exc
        else:
            raise AssertionError("非交互 init local 未要求 --allow-shadow")
        allowed = resolve_bootstrap_target(
            str(work), "local", interactive=False, allow_shadow=True)
        assert allowed.layer == "local" and "遮蔽" in allowed.notice, allowed
        try:
            resolve_bootstrap_target(str(work), "local", interactive=False,
                                     intent="auth")
        except BootstrapTargetError as exc:
            assert "config init --target local" in str(exc), exc
        else:
            raise AssertionError("auth local 在 local 不存在时未提示 init")
        try:
            resolve_bootstrap_target(str(work), "local", interactive=False,
                                     intent="auth", allow_shadow=True)
        except BootstrapTargetError as exc:
            assert "--allow-shadow" in str(exc), exc
        else:
            raise AssertionError("auth 不应接受 --allow-shadow")

        # 交互 N：不创建；Y：返回 local；解析器本身不写盘。
        old_isatty = sys.stdin.isatty
        sys.stdin.isatty = lambda: True
        try:
            with mock.patch.object(builtins, "input", return_value="n"):
                try:
                    resolve_bootstrap_target(str(work), "local",
                                             interactive=True)
                except BootstrapTargetError as exc:
                    assert "取消" in str(exc), exc
                else:
                    raise AssertionError("交互 N 未取消")
            assert not (work / ".deeparche").exists()
            with mock.patch.object(builtins, "input", return_value="y"):
                yes = resolve_bootstrap_target(str(work), "local",
                                                interactive=True)
            assert yes.layer == "local" and not (work / ".deeparche").exists()
        finally:
            sys.stdin.isatty = old_isatty

        write_config(work, "deeparche.toml", "max_turns = 3\n")
        assert resolve_config_source(str(work)).layer == "local"
        assert resolve_bootstrap_target(
            str(work), "local", interactive=False,
            intent="auth").layer == "local"
        try:
            resolve_bootstrap_target(str(work), "user", interactive=False)
        except BootstrapTargetError as exc:
            assert "遮蔽" in str(exc), exc
        else:
            raise AssertionError("local 存在时 init --target user 未拒绝")
        print("✅ init local：交互 y/N · --allow-shadow · auth/init 边界")
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

def test_public_config_dir_helper_single_source():
    """U5：公共 config-dir helper 复用 ConfigSource 单源；显式/缺失/非法可见。"""
    from dataclasses import fields
    import shutil

    from deeparche.product import (
        ConfigDirInfo,
        resolve_config_dir,
    )
    from deeparche.product import channel_config_dir as pub_channel_config_dir
    from deeparche.product.channels import (
        ConfigDirInfo as ChannelsConfigDirInfo,
        resolve_config_dir as channels_resolve_config_dir,
    )
    from deeparche.product.orch.config import (
        channel_config_dir as internal_channel_config_dir,
    )
    from deeparche.product.process import config_env

    assert ChannelsConfigDirInfo is ConfigDirInfo
    assert channels_resolve_config_dir is resolve_config_dir
    assert config_env.resolve_config_dir is resolve_config_dir
    assert config_env.ConfigDirInfo is ConfigDirInfo
    assert "resolve_config_source" not in config_env.__all__
    assert not hasattr(config_env, "resolve_config_source")
    assert [f.name for f in fields(ConfigDirInfo)] == [
        "layer", "directory", "label"]

    product_root = Path(__file__).resolve().parent.parent / "product"
    for filename in ("launcher.py", "registry.py"):
        src = (product_root / "channels" / filename).read_text(
            encoding="utf-8")
        assert "deeparche.product.orch.config" not in src, (
            f"channels/{filename} 不得直接 import 内部 config 模块")

    with scoped_user_config(prefix="cfg_pubdir_home_") as home:
        root = Path(tempfile.mkdtemp(prefix="cfg_pubdir_"))
        work = root / "proj"
        work.mkdir(parents=True)
        try:
            before = sorted(str(p.relative_to(root))
                            for p in root.rglob("*"))
            none = resolve_config_dir(str(work))
            src_none = resolve_config_source(str(work))
            assert none == ConfigDirInfo(
                src_none.layer, None, src_none.label), none
            assert (none.layer, none.directory, none.label) == (
                "none", None, "内置默认"), none
            assert sorted(str(p.relative_to(root))
                          for p in root.rglob("*")) == before, \
                "resolve_config_dir 不得写盘/创建目录"

            write_config(
                work, "deeparche.toml",
                '[providers.demo]\napi_key = "sk-super-secret"\n',
                encoding="utf-8")
            before = sorted(str(p.relative_to(root))
                            for p in root.rglob("*"))
            local = resolve_config_dir(str(work))
            src_local = resolve_config_source(str(work))
            assert local.layer == src_local.layer == "local", local
            assert local.directory == str(src_local.dir), (
                local, src_local)
            assert local.label == src_local.label, local
            assert "sk-super-secret" not in repr(local), \
                "配置目录投影不得泄露配置内容/secret"
            assert sorted(str(p.relative_to(root))
                          for p in root.rglob("*")) == before, \
                "resolve_config_dir 不得写盘"
            assert pub_channel_config_dir(
                "demo", work_dir=str(work), include_user=False,
            ) == internal_channel_config_dir(
                "demo", work_dir=str(work), include_user=False)

            (work / ".deeparche" / "deeparche.toml").unlink()
            write_config(home, "deeparche.toml",
                         '[providers.demo]\napi_key = "sk-user-secret"\n',
                         encoding="utf-8")
            user = resolve_config_dir(str(work))
            src_user = resolve_config_source(str(work))
            assert user.layer == src_user.layer == "user", user
            assert user.directory == str(src_user.dir), (user, src_user)
            assert user.label == src_user.label, user
            local_only = resolve_config_dir(
                str(work), include_user=False)
            assert (local_only.layer, local_only.directory) == (
                "none", None), local_only

            explicit = work / "显式 目录"
            explicit.mkdir()
            before = sorted(str(p.relative_to(root))
                            for p in root.rglob("*"))
            info = resolve_config_dir(
                str(work), config_dir=str(explicit))
            assert info.layer == "explicit" and info.label == "显式目录"
            assert Path(info.directory) == explicit.absolute(), info
            rel = resolve_config_dir(str(work), config_dir="显式 目录")
            assert Path(rel.directory) == explicit.absolute(), rel
            assert sorted(str(p.relative_to(root))
                          for p in root.rglob("*")) == before, \
                "显式 config_dir 解析不得写盘"

            missing = root / "缺失 目录"
            file_path = work / "not_a_dir.txt"
            file_path.write_text("x", encoding="utf-8")
            bad_inputs = [
                str(missing), str(file_path), "", "   ", "\x00bad",
                123, True,
            ]
            for bad in bad_inputs:
                try:
                    resolve_config_dir(str(work), config_dir=bad)
                except ValueError:
                    pass
                else:
                    raise AssertionError(
                        f"非法/缺失 config_dir 未 fail-visible: {bad!r}")
            assert not missing.exists(), "缺失路径拒绝后不得隐式创建目录"
        finally:
            shutil.rmtree(root, ignore_errors=True)
    print("✅ 公共 config-dir helper 单源（默认/显式/缺失/非法 fail-visible/无 secret）")


def test_channel_config_dir_paths():
    """DEC-000137：渠道配置目录 = 来源层/config/channels/<name>（绝对路径）。

    - local 来源：<work>/.deeparche/config/channels/<name>；
    - user 来源：~/.deeparche/config/channels/<name>（隔离 home）；
    - 无来源：与 source_dir 现有创建点一致（默认 user；include_user=False 退 local）；
    - 返回绝对路径；create=False 不创建任何目录（含 config/channels 中间层）。
    """
    from deeparche.product.orch.config import channel_config_dir, source_dir

    root = Path(tempfile.mkdtemp(prefix="cfg_channel_dir_"))
    home = root / "home"
    _patch_user_dir(home)
    work = root / "proj"
    work.mkdir()

    # 无来源：与 source_dir 的创建点一致（默认 user；隔离后 = home）
    none_user = channel_config_dir("demo", work_dir=str(work))
    assert none_user == (source_dir(str(work))
                         / "config" / "channels" / "demo"), none_user
    assert none_user == (home / ".deeparche" / "config" / "channels" / "demo"), \
        none_user
    assert none_user.is_absolute()
    assert not none_user.parent.exists(), "create=False 不得创建 config/"
    none_local = channel_config_dir(
        "demo", work_dir=str(work), include_user=False)
    assert none_local == (work / ".deeparche" / "config" / "channels"
                          / "demo"), none_local
    assert none_local.is_absolute()

    # local 来源：本地级出现配置后，路径随来源切到 <work>/.deeparche
    write_config(work, "deeparche.toml", "max_turns = 3\n")
    assert resolve_config_source(str(work)).layer == "local"
    local = channel_config_dir("demo", work_dir=str(work))
    assert local == (work / ".deeparche" / "config" / "channels"
                     / "demo"), local
    assert local.is_absolute()
    assert not local.exists() and not local.parent.exists()

    # user 来源：删除本地级、只在隔离 home 放配置
    import shutil
    shutil.rmtree(work / ".deeparche")
    write_config(home, "deeparche.toml", "max_turns = 5\n")
    assert resolve_config_source(str(work)).layer == "user"
    user = channel_config_dir("demo", work_dir=str(work))
    assert user == (home / ".deeparche" / "config" / "channels"
                    / "demo"), user
    assert user.is_absolute()
    assert not user.exists() and not user.parent.exists()
    print("✅ channel 配置路径（local/user/无来源；绝对；create=False 不创建）")


def test_channel_config_dir_create_and_guards():
    """DEC-000137：create=True 创建；非法名拒绝；旧扁平文件不读/不 fallback。"""
    from unittest import mock
    from deeparche.product.orch.config import channel_config_dir

    root = Path(tempfile.mkdtemp(prefix="cfg_channel_guard_"))
    _patch_user_dir(root / "home")
    work = root / "proj"
    write_config(work, "deeparche.toml", "max_turns = 3\n")

    created = channel_config_dir("demo", work_dir=str(work), create=True)
    assert created.is_absolute()
    assert created == (work / ".deeparche" / "config" / "channels"
                       / "demo"), created
    assert created.is_dir(), "create=True 应创建目录"
    # 幂等（exist_ok=True）
    assert channel_config_dir("demo", work_dir=str(work),
                              create=True) == created

    # 旧扁平 <config>/channels/<name>.toml 存在：路径仍指向新命名空间；
    # 调用期间禁止读取配置内容（机械守卫：不读、不 fallback）。
    legacy = work / ".deeparche" / "channels" / "demo.toml"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("[broken toml\n", encoding="utf-8")
    with mock.patch.object(Path, "read_text",
                           side_effect=AssertionError("不得读取配置内容")), \
            mock.patch.object(Path, "open",
                              side_effect=AssertionError("不得读取配置内容")):
        resolved = channel_config_dir("demo", work_dir=str(work))
    assert resolved == created and resolved != legacy, resolved
    assert resolved.name == "demo"
    assert resolved.parent.name == "channels"
    assert resolved.parent.parent.name == "config"
    assert legacy.read_text(encoding="utf-8") == "[broken toml\n", \
        "旧扁平文件应原样保留（不读/不迁移）"

    # 非法名：空 / 分隔符 / 穿越 / NUL（显式拒绝，不猜改名）
    bad_names = ["", ".", "..", "a/b", "a\\b", "a\x00b", "../escape"]
    for bad in bad_names:
        try:
            channel_config_dir(bad, work_dir=str(work), include_user=False)
        except ValueError as exc:
            assert "channel_name" in str(exc), exc
        else:
            raise AssertionError(f"非法 channel_name 未拒绝: {bad!r}")
    # 拒绝发生在创建之前：create=True 也不得落盘穿越目录
    try:
        channel_config_dir("../escape", work_dir=str(work),
                           include_user=False, create=True)
    except ValueError:
        pass
    else:
        raise AssertionError("穿越名 create=True 未拒绝")
    assert not (work / "escape").exists()
    print("✅ channel 配置目录守卫（create=True/非法名/旧扁平不读不 fallback）")


if __name__ == "__main__":
    tests = [
        test_two_layer_first_hit_source,
        test_source_any_config_file,
        test_bootstrap_target_matrix,
        test_init_local_shadow_and_auth_boundary,
        test_bootstrap_target_interactive_and_first_run_tip,
        test_no_upward_scan,
        test_env_source_layer_exact_overrides_system,
        test_auth_writer_idempotent,
        test_auth_write_transaction_and_local_audit,
        test_auth_preflight_blocks_before_env,
        test_auth_invalid_provider_shape_fail_visible_no_write,
        test_auth_new_does_not_ignore_toml_refusal,
        test_auth_write_rolls_back_on_toml_failure,
        test_auth_write_restores_previous_files,
        test_auth_user_audit_location,
        test_auth_audit_failure_rolls_back,
        test_auth_existing_reauth_only_env,
        test_auth_configured_reauth_needs_confirmation,
        test_auth_reconfigure_updates_definition_preserves_rest,
        test_auth_plaintext_and_invalid_and_non_tty_are_safe,
        test_auth_secret_redaction_and_missing_key_reconfigure,
        test_config_new_file_modes,
        test_toml_quote_escaping,
        test_dach_env_overrides,
        test_first_run_guide_non_tty,
        test_auth_command_registered,
        test_auth_command_subcommands_and_help_spec,
        test_provider_id_validation,
        test_auth_paths_follow_dach_overrides,
        test_auth_prescan_broken_toml,
        test_defaults_have_no_legacy_safety,
        test_config_composition_foundation,
        test_file_text_encodings_config,
        test_mode_only_semantics,
        test_public_config_dir_helper_single_source,
        test_channel_config_dir_paths,
        test_channel_config_dir_create_and_guards,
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
        print(f"\n配置层级测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n配置层级测试全部通过 ✅（{len(tests)} 项）")
