#!/usr/bin/env python3
"""默认工作区启动偏好测试（PLAN-000503 / OUT-000846）。

覆盖：
1. default 只来自当前生效配置源：local 遮蔽 user、无 local 时 user 生效、local 胜；
2. 优先级：显式 --work-dir > 当前 source default > cwd；显式空/空白报错不回落；
3. default 绝对路径/目录校验、无效值 fail-visible；未登记/未授权走既有 trust 门禁；
4. help/version 在 default 解析前短路；config init/auth 不使用 default；
5. workspaces.py 仅跳过 reserved default key，不进入 entries_for/trust/alias/pinned；
6. resolve_work_dir(None) / ProductRuntime(work_dir=None) 保持 cwd 契约；
7. 目标工作区配置按目标自身 source 加载（不合并 cwd source）；
8. CLI 解析结果统一回填 args.work_dir（app/assembly 同源）；
9. default 探测走统一 load_config(cwd, env=effective, missing="ignore")：
   不 raw TOML / 不 find_user_config / 不 load_env / 不写 os.environ；
   default 支持 ${VAR}（source .env 覆盖 os.environ）；无关配置错误 fail-visible。

运行：python code/deeparche/tests/test_workspace_default.py
"""

import contextlib
import io
import os
import sys
import warnings
from pathlib import Path
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # noqa: E402
    assert_raises,
    scratch_path,
    scoped_user_config,
    setup_stdout,
)
from deeparche.tests._config_fixture import write_config  # noqa: E402
import deeparche.product.orch.config as cfg_mod  # noqa: E402
from deeparche.product.orch.config import (  # noqa: E402
    StartupWorkDirError,
    load_config,
    resolve_config_source,
    resolve_startup_work_dir,
    resolve_work_dir,
)
from deeparche.product.orch.workspaces import (  # noqa: E402
    entries_for,
    is_trusted_workspace,
    path_key,
)

_PROVIDER_TOML = """\
[agent]
provider = "fake"

[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local/v1"
api_key = "sk-test"
protocol = "compatible"
default_model = "fake-model"
"""


def _fwd(path: Path) -> str:
    return str(path).replace("\\", "/")


def _toml_user_config(default_value: str | None = None, *,
                      trust: Path | None = None) -> str:
    text = _PROVIDER_TOML
    if default_value is not None or trust is not None:
        text += "\n[workspace]\n"
    if default_value is not None:
        text += f"default = {default_value}\n"
    if trust is not None:
        text += f'\n[workspace."{_fwd(trust)}"]\nname = "target"\n'
    return text


def _write_user(home: str, text: str) -> None:
    write_config(Path(home), "deeparche.toml", text)


def _chdir(path: Path):
    @contextlib.contextmanager
    def _cm():
        old = os.getcwd()
        os.chdir(str(path))
        try:
            yield
        finally:
            os.chdir(old)
    return _cm()


def _run_cli(argv: list[str], cwd: Path) -> tuple[int, str, str]:
    import builtins
    from deeparche.product.cli.main import main as cli_main

    old_argv, old_cwd = sys.argv, os.getcwd()
    old_input, old_stdin = builtins.input, sys.stdin
    sys.argv = ["deeparche", *argv]
    builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
    sys.stdin = io.StringIO("")
    out, err = io.StringIO(), io.StringIO()
    os.chdir(str(cwd))
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli_main()
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv, builtins.input, sys.stdin = old_argv, old_input, old_stdin
        os.chdir(old_cwd)
    return int(rc or 0), out.getvalue(), err.getvalue()


def test_user_default_enters_default_when_no_local():
    with scoped_user_config(prefix="wd_default_u_home_") as home:
        target = Path(scratch_path("wd_default_u_target_"))
        start = Path(scratch_path("wd_default_u_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        assert resolve_config_source(str(start)).layer == "user"
        with _chdir(start):
            res = resolve_startup_work_dir()
        assert res.source == "default-user", res
        assert res.work_dir == resolve_work_dir(str(target)), res
    print("✅ 无 local + user default ⇒ 进入 user default（source=default-user）")


def test_local_without_default_shadows_user_default():
    with scoped_user_config(prefix="wd_default_shadow_home_") as home:
        target = Path(scratch_path("wd_default_shadow_target_"))
        start = Path(scratch_path("wd_default_shadow_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        write_config(start, "deeparche.toml", _PROVIDER_TOML)
        with _chdir(start):
            res = resolve_startup_work_dir()
            cwd = os.getcwd()
        assert res.source == "cwd", res
        assert res.work_dir == cwd, (res.work_dir, cwd)
        assert Path(res.work_dir) == start
    print("✅ cwd 有 local 且 local 无 default ⇒ user default 不生效，保持 cwd")


def test_local_without_default_does_not_read_user_warning():
    with scoped_user_config(prefix="wd_default_nowarn_home_") as home:
        target = Path(scratch_path("wd_default_nowarn_target_"))
        start = Path(scratch_path("wd_default_nowarn_start_"))
        # 用户级故意含未设置变量：local 为来源时绝不能被 load_config 读到。
        user_cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', 'api_key = "${WD_DEFAULT_UNSET_VAR}"')
        user_cfg += f"\n[workspace]\ndefault = \"{_fwd(target)}\"\n"
        _write_user(home, user_cfg)
        write_config(start, "deeparche.toml", _PROVIDER_TOML)
        os.environ.pop("WD_DEFAULT_UNSET_VAR", None)
        orig_find = cfg_mod.find_user_config

        def boom():
            raise AssertionError("startup resolver 不得直接 find_user_config")

        cfg_mod.find_user_config = boom
        try:
            with _chdir(start), warnings.catch_warnings(record=True) as got:
                warnings.simplefilter("always")
                res = resolve_startup_work_dir()
        finally:
            cfg_mod.find_user_config = orig_find
        assert res.source == "cwd", res
        assert Path(res.work_dir) == start
        assert not got, [str(w.message) for w in got]
    print("✅ local 为来源时不读 user default（无偷读告警；不调 find_user_config）")


def test_local_default_wins_over_user_default():
    with scoped_user_config(prefix="wd_default_win_home_") as home:
        target_u = Path(scratch_path("wd_default_win_user_"))
        target_l = Path(scratch_path("wd_default_win_local_"))
        start = Path(scratch_path("wd_default_win_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target_u)}"'))
        write_config(
            start, "deeparche.toml",
            _PROVIDER_TOML + f"\n[workspace]\ndefault = \"{_fwd(target_l)}\"\n")
        with _chdir(start):
            res = resolve_startup_work_dir()
        assert res.source == "default-local", res
        assert res.work_dir == resolve_work_dir(str(target_l)), res
        assert res.work_dir != resolve_work_dir(str(target_u))
    print("✅ cwd 有 local default ⇒ local 胜（source=default-local）")


def test_explicit_work_dir_priority_and_skip_config_read():
    root = Path(scratch_path("wd_default_explicit_"))
    start = root / "start"
    default_target = root / "default_target"
    other = start / "other"
    start.mkdir()
    default_target.mkdir()
    other.mkdir()
    write_config(
        start, "deeparche.toml",
        _PROVIDER_TOML
        + f"\n[workspace]\ndefault = \"{_fwd(default_target)}\"\n")
    expected = resolve_work_dir(str(other))
    with _chdir(start):
        res_rel = resolve_startup_work_dir("other")
        res_abs = resolve_startup_work_dir(other)
    assert res_rel.source == "cli" and res_rel.work_dir == expected, res_rel
    assert res_abs.source == "cli" and res_abs.work_dir == expected, res_abs

    orig_load = cfg_mod.load_config

    def boom(*_args, **_kwargs):
        raise AssertionError("显式 --work-dir 不得读取 cwd default 配置")

    cfg_mod.load_config = boom
    try:
        res = resolve_startup_work_dir(str(other))
    finally:
        cfg_mod.load_config = orig_load
    assert res.source == "cli" and res.work_dir == expected, res
    print("✅ 显式 --work-dir（相对/绝对）覆盖 default 且不读 cwd default 配置")


def test_explicit_empty_or_blank_fails_without_fallthrough():
    with scoped_user_config(prefix="wd_default_empty_home_") as home:
        target = Path(scratch_path("wd_default_empty_target_"))
        start = Path(scratch_path("wd_default_empty_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        for value in ("", "   ", "\t"):
            with _chdir(start):
                with assert_raises(StartupWorkDirError) as ctx:
                    resolve_startup_work_dir(value)
            assert "--work-dir" in str(ctx.value), ctx.value
    print("✅ 显式空/空白 --work-dir 报错，不 fallthrough 到 default/cwd")


def test_no_default_returns_verbatim_cwd_and_calls_resolve_none():
    with scoped_user_config(prefix="wd_default_cwd_home_") as _home:
        start = Path(scratch_path("wd_default_cwd_start_"))
        write_config(start, "deeparche.toml", _PROVIDER_TOML)
        calls: list[object] = []
        orig = cfg_mod.resolve_work_dir

        def spy(specified=None):
            calls.append(specified)
            return orig(specified)

        cfg_mod.resolve_work_dir = spy
        try:
            with _chdir(start):
                res = resolve_startup_work_dir()
                cwd = os.getcwd()
        finally:
            cfg_mod.resolve_work_dir = orig
        assert res.source == "cwd", res
        assert res.work_dir == cwd, (res.work_dir, cwd)
        assert calls == [None], calls

    with scoped_user_config(prefix="wd_default_none_home_") as _home2:
        start2 = Path(scratch_path("wd_default_none_start_"))
        with _chdir(start2):
            res2 = resolve_startup_work_dir()
            cwd2 = os.getcwd()
        assert res2.source == "cwd" and res2.work_dir == cwd2, res2
    print("✅ 无 default ⇒ 调用 resolve_work_dir(None) 原样 cwd（逐字节一致）")


def test_default_source_uses_unified_load_config_with_effective_env():
    with scoped_user_config(prefix="wd_default_src_home_") as home:
        target = Path(scratch_path("wd_default_src_target_"))
        start = Path(scratch_path("wd_default_src_start_"))
        var = "WD_DEFAULT_SRC_PATH"
        os.environ.pop(var, None)
        user_cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', 'api_key = "${WD_DEFAULT_SRC_UNSET}"')
        user_cfg += f'\n[workspace]\ndefault = "${{{var}}}"\n'
        _write_user(home, user_cfg)
        write_config(home, ".env", f"{var}={_fwd(target)}\n")
        calls: list[tuple] = []
        orig_load = cfg_mod.load_config
        orig_find = cfg_mod.find_user_config
        from deeparche.product.orch import env as env_mod
        orig_env = env_mod.load_env

        def spy_load(work_dir, **kwargs):
            calls.append((str(work_dir), dict(kwargs.get("env") or {}),
                          kwargs.get("missing")))
            return orig_load(work_dir, **kwargs)

        def boom_find(*_args, **_kwargs):
            raise AssertionError("不得直接 find_user_config")

        def boom_env(*_args, **_kwargs):
            raise AssertionError("default 探测不得调用 load_env")

        cfg_mod.load_config = spy_load
        cfg_mod.find_user_config = boom_find
        env_mod.load_env = boom_env
        try:
            with _chdir(start):
                res = resolve_startup_work_dir()
        finally:
            cfg_mod.load_config = orig_load
            cfg_mod.find_user_config = orig_find
            env_mod.load_env = orig_env
        assert res.source == "default-user", res
        assert res.work_dir == resolve_work_dir(str(target))
        assert len(calls) == 1, calls
        called_dir, called_env, called_missing = calls[0]
        assert Path(called_dir) == start, calls
        assert called_env.get(var) == _fwd(target), called_env.get(var)
        assert called_missing == "ignore", calls
        assert var not in os.environ, "default 探测不得写 os.environ"
    print("✅ default 走统一 load_config(cwd, env=effective, missing=ignore)；"
          "支持 ${VAR}、不 raw TOML / 不 find_user_config / 不 load_env")


def test_env_var_dotenv_default_no_warning():
    with scoped_user_config(prefix="wd_default_env_home_") as home:
        target = Path(scratch_path("wd_default_env_target_"))
        start = Path(scratch_path("wd_default_env_start_"))
        var = "WD_DEFAULT_ENV_VAR"
        os.environ.pop(var, None)
        user_cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', f'api_key = "${{{var}}}"')
        user_cfg += f'\n[workspace]\ndefault = "{_fwd(target)}"\n'
        _write_user(home, user_cfg)
        write_config(home, ".env", f"{var}=sk-from-dotenv\n")
        try:
            with _chdir(start), warnings.catch_warnings(record=True) as got:
                warnings.simplefilter("always")
                res = resolve_startup_work_dir()
        finally:
            os.environ.pop(var, None)
        assert res.source == "default-user", res
        assert res.work_dir == resolve_work_dir(str(target)), res
        assert not got, [str(w.message) for w in got]
        assert var not in os.environ, "default 探测不得提前 load_env(.env)"
    print("✅ user source 含 ${VAR} + .env：default 生效且无缺变量告警（不加载 .env）")


def test_local_env_var_with_dotenv_shadows_user_default_no_warning():
    with scoped_user_config(prefix="wd_default_localenv_home_") as home:
        target_u = Path(scratch_path("wd_default_localenv_utarget_"))
        start = Path(scratch_path("wd_default_localenv_start_"))
        var = "WD_DEFAULT_LOCAL_ENV_VAR"
        os.environ.pop(var, None)
        user_cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', f'api_key = "${{{var}}}"')
        user_cfg += f'\n[workspace]\ndefault = "{_fwd(target_u)}"\n'
        _write_user(home, user_cfg)
        local_cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', f'api_key = "${{{var}}}"')
        write_config(start, "deeparche.toml", local_cfg)
        write_config(start, ".env", f"{var}=sk-local-dotenv\n")
        try:
            with _chdir(start), warnings.catch_warnings(record=True) as got:
                warnings.simplefilter("always")
                res = resolve_startup_work_dir()
        finally:
            os.environ.pop(var, None)
        assert res.source == "cwd", res
        assert Path(res.work_dir) == start
        assert not got, [str(w.message) for w in got]
        assert var not in os.environ
    print("✅ local source 含 ${VAR} + .env 且无 default：保持 cwd、无告警、不读 user")


def test_no_default_env_var_with_dotenv_no_warning():
    with scoped_user_config(prefix="wd_default_nodef_home_") as home:
        start = Path(scratch_path("wd_default_nodef_start_"))
        var = "WD_DEFAULT_NODEF_ENV_VAR"
        os.environ.pop(var, None)
        user_cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', f'api_key = "${{{var}}}"')
        _write_user(home, user_cfg)
        write_config(home, ".env", f"{var}=sk-nodef-dotenv\n")
        try:
            with _chdir(start), warnings.catch_warnings(record=True) as got:
                warnings.simplefilter("always")
                res = resolve_startup_work_dir()
                cwd = os.getcwd()
        finally:
            os.environ.pop(var, None)
        assert res.source == "cwd", res
        assert res.work_dir == cwd, (res.work_dir, cwd)
        assert not got, [str(w.message) for w in got]
        assert var not in os.environ
    print("✅ 无 default + ${VAR} + .env：保持 cwd、无告警、不加载 .env")


def test_default_probe_ignores_missing_env_without_warning():
    with scoped_user_config(prefix="wd_default_raw_home_") as home:
        target = Path(scratch_path("wd_default_raw_target_"))
        start = Path(scratch_path("wd_default_raw_start_"))
        var = "WD_DEFAULT_RAW_UNSET_VAR"
        os.environ.pop(var, None)
        cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', f'api_key = "${{{var}}}"')
        cfg += f'\n[workspace]\ndefault = "{_fwd(target)}"\n'
        write_config(start, "deeparche.toml", cfg)
        try:
            with _chdir(start), warnings.catch_warnings(record=True) as got:
                warnings.simplefilter("always")
                res = resolve_startup_work_dir()
            assert res.source == "default-local", res
            assert res.work_dir == resolve_work_dir(str(target)), res
            assert not got, [str(w.message) for w in got]
            assert var not in os.environ
        finally:
            os.environ.pop(var, None)
    print("✅ default 探测 missing=ignore：无关 ${VAR} 缺失不告警、不写 os.environ")


def test_default_probe_fails_visible_on_unrelated_config_errors():
    with scoped_user_config(prefix="wd_default_badcfg_home_") as home:
        target = Path(scratch_path("wd_default_badcfg_target_"))
        start = Path(scratch_path("wd_default_badcfg_start_"))
        cfg = _PROVIDER_TOML + (
            '\n[agents.inline]\nname = "bad"\n'
            f'\n[workspace]\ndefault = "{_fwd(target)}"\n'
        )
        write_config(start, "deeparche.toml", cfg)
        with _chdir(start):
            with assert_raises(ValueError) as ctx:
                resolve_startup_work_dir()
        assert "agents" in str(ctx.value), ctx.value
    print("✅ default 探测走统一 load_config：无关 [agents] 配置错误 fail-visible")


def test_empty_blank_and_env_ref_default_fail_visible():
    with scoped_user_config(prefix="wd_default_emptyval_home_") as home:
        start = Path(scratch_path("wd_default_emptyval_start_"))
        cases = (
            ('""', "绝对路径字符串"),
            ('"   "', "绝对路径字符串"),
            ('"\\t"', "绝对路径字符串"),
            ('"${WD_DEFAULT_RAW_VAR}"', "绝对路径"),
        )
        for raw, needle in cases:
            _write_user(home, _toml_user_config(raw))
            with _chdir(start):
                with assert_raises(StartupWorkDirError) as ctx:
                    resolve_startup_work_dir()
            assert needle in str(ctx.value), (raw, ctx.value)
    print("✅ default 空串/空白/制表符/${VAR} ⇒ fail-visible")


def test_cli_env_var_with_dotenv_no_missing_var_warning():
    with scoped_user_config(prefix="wd_default_cli_env_home_") as home:
        target = Path(scratch_path("wd_default_cli_env_target_"))
        start = Path(scratch_path("wd_default_cli_env_start_"))
        var = "WD_DEFAULT_CLI_ENV_VAR"
        os.environ.pop(var, None)
        cfg = _PROVIDER_TOML.replace(
            'api_key = "sk-test"', f'api_key = "${{{var}}}"')
        cfg += (
            f'\n[workspace]\ndefault = "{_fwd(target)}"\n'
            f'\n[workspace."{_fwd(target)}"]\nname = "target"\n'
        )
        _write_user(home, cfg)
        write_config(home, ".env", f"{var}=sk-cli-dotenv\n")
        try:
            rc, out, err = _run_cli(["--exec", "/help"], cwd=start)
        finally:
            os.environ.pop(var, None)
        text = out + err
        assert rc == 0, (rc, out[-800:], err[-800:])
        assert "未设置" not in text, text
        assert var not in text, text
    print("✅ CLI 真实启动（.env + ${VAR} + default）无缺变量告警")


def test_invalid_default_values_fail_visible():
    root = Path(scratch_path("wd_default_invalid_"))
    target_file = root / "not_a_dir.txt"
    target_file.write_text("x", encoding="utf-8")
    missing = root / "missing-dir"
    cases = (
        ('"relative/path"', "绝对路径"),
        ('"alias-name"', "绝对路径"),
        ("123", "绝对路径字符串"),
        ("true", "绝对路径字符串"),
        ('["x"]', "绝对路径字符串"),
        ('{ path = "x" }', "绝对路径字符串"),
        (f'"{_fwd(target_file)}"', "不是目录"),
        (f'"{_fwd(missing)}"', "不存在"),
    )
    with scoped_user_config(prefix="wd_default_invalid_home_") as home:
        start = Path(scratch_path("wd_default_invalid_start_"))
        for raw, needle in cases:
            _write_user(home, _toml_user_config(raw))
            with _chdir(start):
                with assert_raises(StartupWorkDirError) as ctx:
                    resolve_startup_work_dir()
            assert needle in str(ctx.value), (raw, ctx.value)
        # table 形态 [workspace.default]
        _write_user(
            home,
            _PROVIDER_TOML + "\n[workspace.default]\npath = \"x\"\n")
        with _chdir(start):
            with assert_raises(StartupWorkDirError) as ctx:
                resolve_startup_work_dir()
        assert "绝对路径字符串" in str(ctx.value), ctx.value
    print("✅ default 相对路径/alias/非字符串/table/文件/不存在 ⇒ fail-visible")


def test_workspaces_skips_reserved_default_key_only():
    with scoped_user_config(prefix="wd_default_ws_home_") as home:
        target = Path(scratch_path("wd_default_ws_target_"))
        start = Path(scratch_path("wd_default_ws_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        with warnings.catch_warnings(record=True) as got:
            warnings.simplefilter("always")
            entries = entries_for(str(start))
        assert entries == [], entries
        assert not got, [str(w.message) for w in got]
        assert not is_trusted_workspace(target), "default 不自动授予 trust"

        _write_user(
            home,
            _toml_user_config(f'"{_fwd(target)}"', trust=target))
        with warnings.catch_warnings(record=True) as got2:
            warnings.simplefilter("always")
            entries2 = entries_for(str(start))
        assert not got2, [str(w.message) for w in got2]
        assert len(entries2) == 1, entries2
        entry = entries2[0]
        assert path_key(entry.path) == path_key(str(target)), entry
        assert entry.source == "user"
        assert entry.alias == "" and entry.pinned is False
        assert is_trusted_workspace(target)

        # 非法的 default 值不进入 entries/trust（workspaces 不读取其值）
        _write_user(home, _toml_user_config("123"))
        with warnings.catch_warnings(record=True) as got3:
            warnings.simplefilter("always")
            entries3 = entries_for(str(start))
        assert entries3 == [] and not got3, (entries3, got3)
    print("✅ workspaces 仅跳过 reserved default key（无假告警、不入 entries/trust）")


def test_cli_default_unregistered_refused_and_trust_not_bypassed():
    with scoped_user_config(prefix="wd_default_unreg_home_") as home:
        target = Path(scratch_path("wd_default_unreg_target_"))
        start = Path(scratch_path("wd_default_unreg_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        before = (Path(home) / ".deeparche" / "deeparche.toml").read_bytes()
        rc, out, err = _run_cli(["--exec", "/help"], cwd=start)
        assert rc == 3, (rc, out[-500:], err[-500:])
        text = out + err
        assert "未登记工作区，拒绝启动" in text, text
        assert str(target.resolve()) in text or _fwd(target) in text, text
        after = (Path(home) / ".deeparche" / "deeparche.toml").read_bytes()
        assert after == before, "default 不得自动登记/改写配置"
    print("✅ default 未登记 ⇒ 既有 trust 门禁拒绝（不绕过/不自动 add）")


def test_cli_default_registered_and_allow_workdir_allowed():
    with scoped_user_config(prefix="wd_default_reg_home_") as home:
        target = Path(scratch_path("wd_default_reg_target_"))
        start = Path(scratch_path("wd_default_reg_start_"))
        _write_user(
            home,
            _toml_user_config(f'"{_fwd(target)}"', trust=target))
        before = (Path(home) / ".deeparche" / "deeparche.toml").read_bytes()
        rc, out, err = _run_cli(["--exec", "/help"], cwd=start)
        assert rc == 0, (rc, out[-800:], err[-800:])
        after = (Path(home) / ".deeparche" / "deeparche.toml").read_bytes()
        assert after == before

    with scoped_user_config(prefix="wd_default_allow_home_") as home2:
        target2 = Path(scratch_path("wd_default_allow_target_"))
        start2 = Path(scratch_path("wd_default_allow_start_"))
        _write_user(home2, _toml_user_config(f'"{_fwd(target2)}"'))
        rc, out, err = _run_cli(
            ["--allow-workdir", str(target2), "--exec", "/help"], cwd=start2)
        assert rc == 0, (rc, out[-800:], err[-800:])
        # --allow-workdir 必须匹配 resolved workdir（指向 cwd 不匹配）
        rc2, out2, err2 = _run_cli(
            ["--allow-workdir", str(start2), "--exec", "/help"], cwd=start2)
        assert rc2 == 3, (rc2, out2[-500:], err2[-500:])
        assert "不一致" in (out2 + err2), (out2, err2)
    print("✅ default 已登记 / --allow-workdir 匹配 ⇒ 正常；不匹配 ⇒ 拒绝")


def test_cli_explicit_work_dir_overrides_default_and_skips_cwd_config():
    with scoped_user_config(prefix="wd_default_expl_cli_home_") as home:
        target = Path(scratch_path("wd_default_expl_cli_target_"))
        start = Path(scratch_path("wd_default_expl_cli_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        # cwd 的 local 配置故意损坏：显式 --work-dir 不得读取它。
        write_config(start, "deeparche.toml", "[broken\n")
        rc, out, err = _run_cli(
            ["--work-dir", str(target), "--allow-workdir", str(target),
             "--exec", "/help"], cwd=start)
        assert rc == 0, (rc, out[-800:], err[-800:])
    print("✅ CLI 显式 --work-dir 覆盖 default 且跳过 cwd default/配置读取")


def test_cli_explicit_empty_work_dir_errors_before_default():
    with scoped_user_config(prefix="wd_default_empty_cli_home_") as home:
        target = Path(scratch_path("wd_default_empty_cli_target_"))
        start = Path(scratch_path("wd_default_empty_cli_start_"))
        _write_user(home, _toml_user_config(f'"{_fwd(target)}"'))
        for argv in (["--work-dir", "", "--exec", "/help"],
                     ["--work-dir=   ", "--exec", "/help"]):
            rc, out, err = _run_cli(argv, cwd=start)
            assert rc == 2, (argv, rc, out[-500:], err[-500:])
            assert "--work-dir 不能为空" in (out + err), (argv, out, err)
            assert "未登记工作区" not in (out + err)
    print("✅ CLI 显式空/空白 --work-dir ⇒ Error + 退出码 2（不 fallthrough）")


def test_cli_help_version_and_config_do_not_use_default():
    with scoped_user_config(prefix="wd_default_help_home_") as home:
        target = Path(scratch_path("wd_default_help_target_"))
        start = Path(scratch_path("wd_default_help_start_"))
        # default 故意写相对路径：若 help/version 触发 default 解析会报错。
        _write_user(home, _toml_user_config('"relative/bad"'))
        rc, out, err = _run_cli(["--help"], cwd=start)
        assert rc == 0 and "usage:" in (out + err).lower(), (rc, out[-400:], err[-400:])
        rc2, out2, err2 = _run_cli(["--version"], cwd=start)
        assert rc2 == 0 and "deeparche" in (out2 + err2).lower(), (
            rc2, out2[-400:], err2[-400:])

    with scoped_user_config(prefix="wd_default_init_home_") as home2:
        target2 = Path(scratch_path("wd_default_init_target_"))
        start2 = Path(scratch_path("wd_default_init_start_"))
        _write_user(home2, _toml_user_config(f'"{_fwd(target2)}"'))
        rc, out, err = _run_cli(
            ["config", "init", "--target", "local", "--allow-shadow"],
            cwd=start2)
        assert rc == 0, (rc, out[-500:], err[-500:])
        assert (start2 / ".deeparche" / "deeparche.toml").is_file(), out
        assert not (target2 / ".deeparche").exists(), "config init 不得跳到 default"

    with scoped_user_config(prefix="wd_default_auth_home_") as home3:
        target3 = Path(scratch_path("wd_default_auth_target_"))
        start3 = Path(scratch_path("wd_default_auth_start_"))
        _write_user(home3, _toml_user_config(f'"{_fwd(target3)}"'))
        write_config(start3, "deeparche.toml", _PROVIDER_TOML)
        with mock.patch(
                "deeparche.product.cli.auth.run_auth_wizard",
                return_value=0) as wizard:
            rc, out, err = _run_cli(
                ["config", "auth", "--target", "local"], cwd=start3)
        assert rc == 0, (rc, out[-500:], err[-500:])
        assert Path(wizard.call_args.kwargs["work_dir"]) == start3.resolve(), (
            wizard.call_args)
        assert not (target3 / ".deeparche").exists(), "config auth 不得跳到 default"
    print("✅ --help/--version 短路；config init/auth 不使用 default")


def test_cli_default_end_to_end_and_args_work_dir_backfill():
    with scoped_user_config(prefix="wd_default_e2e_home_") as home:
        target = Path(scratch_path("wd_default_e2e_target_"))
        start = Path(scratch_path("wd_default_e2e_start_"))
        _write_user(
            home,
            _toml_user_config(f'"{_fwd(target)}"', trust=target))
        from deeparche.product.cli import main as cli_main

        captured: dict[str, object] = {}
        orig_run_plan = cli_main._run_plan

        def fake_run_plan(env, plan, **_kwargs):
            captured["args_work_dir"] = env.args.work_dir
            captured["args_source"] = getattr(
                env.args, "work_dir_source", None)
            captured["env_work_dir"] = env.work_dir
            env.control.close()
            cli_main._cleanup_subagents(None)
            return 0

        cli_main._run_plan = fake_run_plan
        try:
            rc, out, err = _run_cli(["--exec", "/help"], cwd=start)
        finally:
            cli_main._run_plan = orig_run_plan
        expected = resolve_work_dir(str(target))
        assert rc == 0, (rc, out[-800:], err[-800:])
        assert captured["args_work_dir"] == expected, captured
        assert captured["args_source"] == "default-user", captured
        assert captured["env_work_dir"] == expected, captured
    print("✅ CLI default 端到端生效；args.work_dir/source 统一回填（app 同源）")


def test_target_workspace_config_uses_target_source_not_cwd_source():
    with scoped_user_config(prefix="wd_default_tgt_src_home_") as _home:
        target = Path(scratch_path("wd_default_tgt_src_target_"))
        start = Path(scratch_path("wd_default_tgt_src_start_"))
        cwd_cfg = (
            '[agent]\nprovider = "cwdprov"\n'
            '[providers.cwdprov]\nbase_url = "https://cwd.local/v1"\n'
            'api_key = "k"\ndefault_model = "cwd-model"\n'
            f'\n[workspace]\ndefault = "{_fwd(target)}"\n'
        )
        tgt_cfg = (
            '[agent]\nprovider = "tgtprov"\n'
            '[providers.tgtprov]\nbase_url = "https://tgt.local/v1"\n'
            'api_key = "k"\ndefault_model = "tgt-model"\n'
        )
        write_config(start, "deeparche.toml", cwd_cfg)
        write_config(target, "deeparche.toml", tgt_cfg)
        with _chdir(start):
            res = resolve_startup_work_dir()
        assert res.source == "default-local", res
        assert res.work_dir == resolve_work_dir(str(target)), res
        cfg = load_config(res.work_dir)
        providers = cfg.get("providers") or {}
        assert "tgtprov" in providers and "cwdprov" not in providers, providers
        assert "workspace" not in cfg, cfg.get("workspace")
        assert resolve_config_source(res.work_dir).layer == "local"
    print("✅ 目标工作区配置按目标自身 source 加载（不合并 cwd source）")


def test_windows_case_realpath_and_directory_normalization():
    with scoped_user_config(prefix="wd_default_norm_home_") as home:
        target = Path(scratch_path("wd_default_norm_target_"))
        start = Path(scratch_path("wd_default_norm_start_"))
        variants = [target.as_posix(), str(target) + os.sep]
        if os.name == "nt":
            variants.append(str(target).upper())
        for raw in variants:
            _write_user(home, _toml_user_config(f'"{_fwd(Path(raw))}"'))
            with _chdir(start):
                res = resolve_startup_work_dir()
            assert res.source == "default-user", (raw, res)
            assert path_key(res.work_dir) == path_key(str(target)), (raw, res)
            assert res.work_dir == resolve_work_dir(str(target)), (raw, res)
    print("✅ default 路径 realpath/大小写（Windows）/尾斜杠/目录校验归一")


def test_resolve_work_dir_none_and_product_runtime_default_unchanged():
    assert resolve_work_dir(None) == os.getcwd()
    assert resolve_work_dir("") == os.getcwd()

    with scoped_user_config(prefix="wd_default_rt_home_") as _home:
        work = Path(scratch_path("wd_default_rt_work_"))
        other = Path(scratch_path("wd_default_rt_other_"))
        write_config(
            work, "deeparche.toml",
            _PROVIDER_TOML + f"\n[workspace]\ndefault = \"{_fwd(other)}\"\n")
        import deeparche.orch.providers as providers_mod
        from deeparche.product.api import ProductRuntime

        class _FakeAdapter:
            model = "fake-model"
            base_url = "https://fake.local/v1"
            api_key = "k"
            thinking = None
            timeout = 120.0
            max_retries = 3
            append_suffix = True
            headers: dict = {}
            prompt_cache = None
            _client = None

        orig = providers_mod.build_adapter
        providers_mod.build_adapter = lambda **k: _FakeAdapter()
        rt = None
        try:
            with _chdir(work):
                rt = ProductRuntime(
                    provider="fake", model="fake-model", api_key="k",
                    work_dir=None, sandbox_mode="passthrough",
                    load_env=False)
                expected = Path(os.getcwd()).resolve()
                assert Path(rt.work_dir) == expected, (rt.work_dir, expected)
                assert Path(rt.work_dir) != other.resolve(), (
                    "ProductRuntime(work_dir=None) 不得偷读 default")
        finally:
            if rt is not None:
                rt.close()
            providers_mod.build_adapter = orig
    print("✅ resolve_work_dir(None) / ProductRuntime(work_dir=None) 仍 cwd")


TESTS = [
    test_user_default_enters_default_when_no_local,
    test_local_without_default_shadows_user_default,
    test_local_without_default_does_not_read_user_warning,
    test_local_default_wins_over_user_default,
    test_explicit_work_dir_priority_and_skip_config_read,
    test_explicit_empty_or_blank_fails_without_fallthrough,
    test_no_default_returns_verbatim_cwd_and_calls_resolve_none,
    test_default_source_uses_unified_load_config_with_effective_env,
    test_env_var_dotenv_default_no_warning,
    test_local_env_var_with_dotenv_shadows_user_default_no_warning,
    test_no_default_env_var_with_dotenv_no_warning,
    test_default_probe_ignores_missing_env_without_warning,
    test_default_probe_fails_visible_on_unrelated_config_errors,
    test_empty_blank_and_env_ref_default_fail_visible,
    test_cli_env_var_with_dotenv_no_missing_var_warning,
    test_invalid_default_values_fail_visible,
    test_workspaces_skips_reserved_default_key_only,
    test_cli_default_unregistered_refused_and_trust_not_bypassed,
    test_cli_default_registered_and_allow_workdir_allowed,
    test_cli_explicit_work_dir_overrides_default_and_skips_cwd_config,
    test_cli_explicit_empty_work_dir_errors_before_default,
    test_cli_help_version_and_config_do_not_use_default,
    test_cli_default_end_to_end_and_args_work_dir_backfill,
    test_target_workspace_config_uses_target_source_not_cwd_source,
    test_windows_case_realpath_and_directory_normalization,
    test_resolve_work_dir_none_and_product_runtime_default_unchanged,
]


def main() -> int:
    setup_stdout()
    failed = 0
    for fn in TESTS:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n默认工作区测试: {len(TESTS) - failed}/{len(TESTS)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n默认工作区测试全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
