#!/usr/bin/env python3
"""CLI 命令面**真实交互序列**：配置写入只落工作区（2026-10-03 · T6）。

判据（用户实测缺陷的端到端验收）：
1. 干净项目目录 + 用户级有配置 ⇒ 跑完一串**真实命令**（经 `main()` 与命令注册表，
   与用户键入**同一路径**：CLI 交互 / `--exec` / WebUI 三端同源）后，项目里
   **不得出现任何配置文件**（`deeparche.toml` / `permissions.toml` / `.env`）
   ——那正是"闭环自破坏"的入口（自建的小文件下次会成为来源、遮蔽用户级配置）；
2. 配置类写入**只落在来源层**（本场景 = 用户级）——写后能读回；
3. 运行期数据（会话/审计/快照）仍锚定 `<work_dir>/.deeparche/`（用户裁决第 6 条，
   本用例仅断言"配置"与"运行时数据"两类**分别落位**）。

OUT-000115 2026-11-04 增补：
4. `config init --target local` 经真实 CLI 生成模板、不覆盖、不写 `.env`、不装配；
5. `/config init` 已删除（未知子命令可见报错）；旧 bootstrap flags 已删除
   （退出码 2）；`config auth` 只写 CLI，不进入模型上下文。

为什么用 `--exec` 而不是直接调 handler：`--exec` 与交互路径**同一注册表、同一
handler**（`test_cli_integration::test_c4b_exec_same_handler_as_interactive` 已锁），
因此它测的是**真实命令面**——不是桩。

隔离：本文件在 import 产品模块**之前**把 HOME/USERPROFILE/APPDATA 指向临时目录
（不碰开发机真实用户配置）。
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn, Usage  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.tests.support.context_fixture import prompt_spec_dict  # noqa: E402

_FAKE_HOME = tempfile.mkdtemp(prefix="cli_cfg_home_")
os.environ["HOME"] = _FAKE_HOME
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["APPDATA"] = _FAKE_HOME

_USER_DIR = Path(_FAKE_HOME) / ".deeparche"

# 来源层（用户级）配置：一个可用的假供应商（命令序列不发起真实网络调用）
_USER_TOML = """\
[agent]
provider = "fake"

# Wave2：本套件验证配置命令落位，不测 git 快照。
[snapshot]
enabled = false

[providers.fake]
name = "假供应商"
base_url = "https://fake.invalid/v1"
api_key = "${CLI_CFG_KEY}"
protocol = "compatible"
default_model = "fake-model"
"""

# 用户裁决要覆盖的命令面（配置读写为主，含审批/工作区/沙箱/供应商/模型/成本）
SEQUENCE = (
    "/config list",
    "/config set display.verbose true",
    "/config show display.verbose",
    "/approval status",
    "/approval mode manual",
    "/approval mode full",
    "/approval mode reset",
    "/workspace list",
    "/sandbox",
    "/provider fake",
    "/model fake-model",
    "/cost",
)

CONFIG_NAMES = ("deeparche.toml", "permissions.toml", ".env")


def _seed_user_level() -> None:
    _USER_DIR.mkdir(parents=True, exist_ok=True)
    (_USER_DIR / "deeparche.toml").write_text(_USER_TOML, encoding="utf-8")


@contextlib.contextmanager
def _fresh_home(prefix: str):
    """本用例**专用**的干净 HOME（产出其用户级 `.deeparche/` 目录）。

    `_FAKE_HOME` 是模块级共享的：`/approval` 会在其中留下 `permissions.toml`
    ⇒ "init **新生成**了什么"这类断言会随用例执行顺序抖动。`user_config_dir()`
    在**调用时**读 `Path.home()`（`config.py::user_config_dir`），因此换环境变量
    即换用户级层——退出时还原。
    """
    home = tempfile.mkdtemp(prefix=prefix)
    keys = ("HOME", "USERPROFILE", "APPDATA")
    old = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ[k] = home
    try:
        yield Path(home) / ".deeparche"
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _config_files(root: Path) -> list[str]:
    """root 下的**配置文件**（不含运行时数据：会话/审计/快照）。"""
    if not root.is_dir():
        return []
    return [str(p.relative_to(root)) for p in root.rglob("*")
            if p.is_file() and p.name in CONFIG_NAMES]


def _seed_user_level_at(layer: Path) -> None:
    """把可用假供应商配置写入指定用户级 `.deeparche/`（不触真实 HOME）。"""
    layer.mkdir(parents=True, exist_ok=True)
    (layer / "deeparche.toml").write_text(_USER_TOML, encoding="utf-8")


def _workspace_table(layer: Path) -> dict:
    import tomllib
    target = layer / "deeparche.toml"
    if not target.is_file():
        return {}
    return tomllib.loads(target.read_text(encoding="utf-8")).get(
        "workspace") or {}


def _workspace_trust_audit_lines(proj: Path) -> list[str]:
    from deeparche.product.orch.approval import audit_path
    target = audit_path(str(proj))
    if not target.is_file():
        return []
    return [line for line in target.read_text(encoding="utf-8").splitlines()
            if "workspace-trust" in line]


def _make_session(proj: Path, sid: str = "sess-fixed",
                  checkpoint: dict | None = None) -> Path:
    """写一个最小可恢复会话（Phase 2：产品默认 SQLite 后端）。"""
    store = make_session_store(sessions_dir(str(proj)))
    ctx = ContextManager("SYS")
    journal = store.open_journal(sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hello")
    ctx.add_assistant(
        Turn(role="assistant", parts=[Part(type="text", text="world")]),
        usage=Usage(input_tokens=1, output_tokens=1))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint=dict(checkpoint or {}), message_count=2,
        count_is_estimate=False)
    return store.sessions_dir


def _session_dirs(root: Path) -> set[str]:
    # 2026-12-02 RES-089：.locks/ 是中央锁元数据，不是会话目录。
    return ({p.name for p in root.iterdir()
             if p.is_dir() and not p.name.startswith(".")}
            if root.is_dir() else set())


def _run_cli(proj: Path, command: str) -> tuple[int, str]:
    """跑一次真实 CLI（`--exec <命令>`）——返回 (退出码, 标准输出)。"""
    return _run_argv(proj, ["--exec", command])


class _FakeTty:
    """最小 TTY stdin（仅满足 `isatty()`；输入统一走 patched `input`）。"""

    def isatty(self) -> bool:
        return True


def _run_argv(proj: Path, argv: list[str], *,
              allow_workdir: bool = True,
              tty_inputs: list[str] | None = None,
              input_log: list[str] | None = None) -> tuple[int, str]:
    """跑一次真实 CLI（显式 argv）——bootstrap 分支会 sys.exit。

    `allow_workdir=False` 提供显式 no-allow 启动路径（不得让所有 CLI 用例
    都被 `--allow-workdir` 绕过启动交互）。`tty_inputs` 给定时模拟 TTY：
    `input()` 按序消费并记录 prompt（`input_log`），耗尽即 EOF。
    """
    import builtins
    from deeparche.product.cli.main import main as cli_main

    old_argv, old_cwd, old_input = sys.argv, os.getcwd(), builtins.input
    old_stdin = sys.stdin
    prefix = (["--allow-workdir", str(proj)]
              if allow_workdir and argv[:1] != ["config"] else [])
    sys.argv = ["deeparche", *prefix, *argv]
    if tty_inputs is None:
        builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
        sys.stdin = io.StringIO("")      # 非交互：bootstrap 不经 TTY 询问
    else:
        pending = list(tty_inputs)
        log = input_log if input_log is not None else []

        def _fake_input(prompt: str = "") -> str:
            log.append(str(prompt))
            if not pending:
                raise EOFError()
            return pending.pop(0)

        builtins.input = _fake_input
        sys.stdin = _FakeTty()
    buf = io.StringIO()
    os.chdir(str(proj))
    rc = 0
    try:
        # stderr 一并吞掉：CLI 的启动提示（沙箱回落/能力表未收录）与断言无关
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                rc = cli_main()
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv, builtins.input = old_argv, old_input
        sys.stdin = old_stdin
        os.chdir(old_cwd)
    return int(rc or 0), buf.getvalue()


def test_cli_sequence_writes_only_workspace():
    """整串命令跑完：项目里零配置文件；配置只落来源层且写后读回一致。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_cfg_proj_"))
    os.environ["CLI_CFG_KEY"] = "k"
    failures: list[str] = []
    try:
        for cmd in SEQUENCE:
            rc, out = _run_cli(proj, cmd)
            if rc != 0:
                failures.append(f"{cmd} → rc={rc}：{out[-300:]}")
        assert not failures, "命令未全部成功：\n" + "\n".join(failures)

        leaked = _config_files(proj)
        assert leaked == [], \
            f"项目目录不得出现配置文件（闭环自破坏的入口）：{leaked}"

        # 配置只落来源层（用户级）：/config set 的写入应在此
        user_toml = (_USER_DIR / "deeparche.toml").read_text(encoding="utf-8")
        assert "display" in user_toml and "verbose" in user_toml, user_toml[-400:]
        assert (_USER_DIR / "permissions.toml").is_file(), \
            "`/approval` 的权限写入应落在同一工作区（用户级）"
        print(f"✅ {len(SEQUENCE)} 条真实命令全部成功 · 项目零配置文件 · "
              f"配置只落来源层（用户级）")
    finally:
        os.environ.pop("CLI_CFG_KEY", None)


def test_cli_runtime_data_still_anchored_to_work_dir():
    """运行时数据仍锚定 `<work_dir>/.deeparche/`（用户裁决第 6 条）。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_cfg_rt_"))
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        rc, out = _run_cli(proj, "/config list")
        assert rc == 0, out[-300:]
        local_dir = proj / ".deeparche"
        # 配置**不**在项目层；而运行时数据（审计/会话/快照之一）在项目层
        assert not [n for n in CONFIG_NAMES if (local_dir / n).is_file()], \
            f"项目层不得有配置：{sorted(p.name for p in local_dir.glob('*'))}"
        runtime = [p.name for p in local_dir.iterdir()] if local_dir.is_dir() else []
        assert runtime, "运行时数据应锚定 <work_dir>/.deeparche/（未创建任何目录）"
        print(f"✅ 运行时数据锚定工作目录（{sorted(runtime)}）· 配置不在项目层")
    finally:
        os.environ.pop("CLI_CFG_KEY", None)


def test_cli_init_bootstrap_creates_templates_only():
    """`config init --target local`：生成模板、不写 .env、不装配/不调模型。"""
    with _fresh_home("cli_cfg_init_") as _layer:
        proj = Path(tempfile.mkdtemp(prefix="cli_cfg_init_proj_"))
        rc, out = _run_argv(proj, ["config", "init", "--target", "local"])
        assert rc == 0, out[-400:]
        assert "配置层：local" in out and "toml：" in out and "env ：" in out, out
        assert "init 完成：" in out, out
        assert "权限：已生成" in out, out
        assert (proj / ".deeparche" / "deeparche.toml").is_file()
        perm = proj / ".deeparche" / "permissions.toml"
        assert perm.is_file()
        perm_lines = perm.read_text(encoding="utf-8").splitlines()
        assert perm_lines[0] == "# 历史/迁移/旧键说明：见同目录 HISTORY.md"
        assert perm_lines[1].startswith("# permissions.toml 实例模板")
        assert not (proj / ".deeparche" / "HISTORY.md").exists(), (
            "init 不应复制 HISTORY.md")
        assert not (proj / ".deeparche" / ".env").exists(), "init 不应写 .env"
        assert "DeepArche" not in out or "启动" not in out, "init 不应装配/起会话"
        before = (proj / ".deeparche" / "deeparche.toml").read_bytes()
        rc2, out2 = _run_argv(
            proj, ["config", "init", "--target", "local"])
        assert rc2 == 0 and "未改动" in out2, out2
        assert (proj / ".deeparche" / "deeparche.toml").read_bytes() == before
        print("✅ `config init --target local`：模板生成 · 不覆盖 · 不写 .env · 不装配")


def test_cli_config_init_command_removed():
    """`/config init` 已删除：命令面必须可见拒绝（不是静默摘要/空转）。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_cfg_init_removed_"))
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        rc, out = _run_cli(proj, "/config init")
        assert rc == 2, out[-300:]       # F11：user_error ⇒ --exec 非零
        assert "未知子命令：init" in out, out[-500:]
        assert "用法：" in out, out[-500:]
        print("✅ `/config init` 已删除（未知子命令 + 用法可见）")
    finally:
        os.environ.pop("CLI_CFG_KEY", None)


def test_cli_exec_batch_aggregates_user_error():
    """F11：--exec 单条失败不中断，末尾按 CommandResult 聚合非零退出码。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_exec_batch_"))
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        rc, out = _run_argv(proj, [
            "--exec", "/help",
            "--exec", "/config --file",
        ])
        assert rc == 2, out[-400:]
        assert "缺少取值：--file" in out, out[-500:]
        assert "/help" in out, out[-800:]       # 首条命令确实执行
        rc_ok, out_ok = _run_argv(proj, ["--exec", "/help"])
        assert rc_ok == 0, out_ok[-300:]
        print("✅ --exec 批处理失败不中断 · user_error 聚合 2 · 全成功 0")
    finally:
        os.environ.pop("CLI_CFG_KEY", None)


def test_cli_exec_batch_continues_on_user_state_errors():
    """D2/D3/D4：用户状态错误 → exit2，但 --exec batch 继续执行后续命令。"""
    with _fresh_home("cli_batch_user_errors_") as layer:
        layer.mkdir(parents=True, exist_ok=True)
        (layer / "deeparche.toml").write_text(_USER_TOML, encoding="utf-8")
        proj = Path(tempfile.mkdtemp(prefix="cli_batch_err_"))
        os.environ["CLI_CFG_KEY"] = "k"
        try:
            cases = (
                (["--exec", "/config restore definitely-missing.bak",
                  "--exec", "/help"], 2, "备份不存在"),
                (["--exec", "/sessions revert both turn 1", "--exec", "/help"], 2,
                 "当前仅 0 轮"),
                (["--exec", "/sessions revert undo abc", "--exec", "/help"], 2,
                 "次数必须是"),
            )
            for argv, expected_rc, needle in cases:
                rc, out = _run_argv(proj, argv)
                assert rc == expected_rc, (argv, out[-500:])
                assert needle in out, (argv, out[-800:])
                assert "命令：" in out, (argv, "batch 在用户错误后中止", out[-400:])
                assert out.index(needle) < out.index("命令："), (
                    argv, "后续 /help 未执行", out[-600:])

            # D5：grammar 放行无参 add，handler 默认 ctx.work_dir（此处 = proj）。
            rc, out = _run_argv(
                proj, ["--exec", "/workspace add", "--exec", "/help"])
            assert rc == 0, out[-500:]
            assert "已登记工作区" in out, out[-600:]
            assert "命令：" in out, out[-600:]
            import tomllib
            user_toml = (layer / "deeparche.toml").read_text(encoding="utf-8")
            keys = list((tomllib.loads(user_toml).get("workspace") or {}).keys())
            assert len(keys) == 1, user_toml
            assert Path(keys[0]).resolve() == proj.resolve(), keys
        finally:
            os.environ.pop("CLI_CFG_KEY", None)
    print("✅ --exec batch：D2/D3/D4 user_error 继续 · D5 无参 add 成功")


def test_cli_workdir_file_or_missing_is_clean_error():
    """P1：--work-dir 指向文件/不存在目录 → 干净 Error + EXIT=2（无 traceback）。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_wd_invalid_"))
    file_target = proj / "not_a_dir.txt"
    file_target.write_text("x", encoding="utf-8")
    for target in (file_target, proj / "no-such-dir"):
        rc, out = _run_argv(
            proj, ["--work-dir", str(target), "--exec", "/help"])
        assert rc == 2, (target, out[-800:])
        assert "Error: 工作目录不存在或不可用" in out, (target, out[-800:])
        assert "workspace_not_found" in out, (target, out[-800:])
        assert "Traceback" not in out and "HarnessError" not in out, (
            target, out[-800:])
    print("✅ --work-dir 文件/不存在目录：干净 Error + EXIT=2（无 traceback）")


def test_cli_bootstrap_flags_rejected():
    """主 parser 不再接受 7 个 bootstrap flags；config 子命令拒绝旧别名。"""
    proj = Path(tempfile.mkdtemp(prefix="cli_cfg_bootstrap_removed_"))
    for flag in ("--init", "--auth", "--allow-shadow",
                 "--provider", "--reauth", "--reconfigure"):
        rc, out = _run_argv(proj, [flag])
        assert rc == 2, (flag, out[-400:])
        assert "unrecognized" in out.lower() or "error" in out.lower(), (flag, out)
    rc, out = _run_argv(proj, ["--target", "local"])
    assert rc == 2 and (
        "unrecognized" in out.lower() or "error" in out.lower()), out[-400:]
    rc, out = _run_argv(
        proj, ["config", "auth", "--target", "local", "--auth-target", "local"])
    assert rc == 2 and "auth-target" in out, out[-400:]
    print("✅ 旧 bootstrap flags 已从主 parser 删除；config 子命令拒绝旧别名")


def test_config_auth_is_cli_only():
    """config init/auth 只操作配置层；auth 不写 .env/EventLog/模型上下文。"""
    from unittest import mock

    with _fresh_home("cli_cfg_tip_") as _layer:
        proj = Path(tempfile.mkdtemp(prefix="cli_cfg_tip_proj_"))
        rc, out = _run_argv(proj, ["config", "init", "--target", "local"])
        assert rc == 0, out
        assert (proj / ".deeparche" / "deeparche.toml").is_file(), out
        with mock.patch("deeparche.product.cli.auth.run_auth_wizard",
                        return_value=0) as wizard:
            rc, out = _run_argv(
                proj, ["config", "auth", "--target", "local"])
        assert rc == 0, out
        assert wizard.call_args.args[0] == "local", wizard.call_args
        assert Path(wizard.call_args.kwargs["work_dir"]) == proj, wizard.call_args
        assert not (proj / ".deeparche" / ".env").exists(), "mock auth 不应写 .env"
        assert "EventLog" not in out and "system" not in out.lower(), out
        print("✅ config init→auth 同层；auth 仅 CLI 输出")


def test_cli_config_read_precedes_env_load():
    """CLI 读配置必须**先加载来源层 `.env`**（2026-10-16 用户实测报障）。

    缺陷：`load_config` **只解析 `${VAR}`、不加载 `.env`**——契约是"**环境就绪由
    调用方保证**"（它自己加载会绕过 `AgentFacade` / `ProductRuntime` 的
    `load_env=False` 隔离契约，有既有回归测试）。而 CLI 的**早读**（argparse 默认值
    来自配置）此前直接调 `load_config`、**漏了** `load_env` ⇒ 每次启动误报 9 条
    `[配置] 配置.providers.*.api_key 引用的环境变量 … 未设置（该字段保留原样）`，
    而变量都写在 `.env` 里 —— 用户会以为配置坏了。

    本用例双锁：
    ① **行为**：`_load_config_ready` 在"只有 `.env`、系统环境没有该变量"时也能
       解析出值，且**零告警**；
    ② **源码**：`cli/main.py` 不得直连 orch config/env/actions.config；
       启动读取经 `harness.bootstrap`，命令面重载经 process `load_config`，
       且两条路径都必须先 `load_env`（否则同一缺陷随时可复现）。

    专用 HOME：共享 `_FAKE_HOME` 的用户级配置含 `${CLI_CFG_KEY}`（其它用例的
    假供应商）；其变量未设置时的告警会污染本用例的"零告警"断言。
    """
    var = "DACH_ENVREADY_PROBE"
    saved = os.environ.pop(var, None)
    try:
        with _fresh_home("cli_cfg_envready_"):
            with tempfile.TemporaryDirectory() as d:
                local = Path(d) / ".deeparche"
                local.mkdir(parents=True)
                (local / "deeparche.toml").write_text(
                    '[providers.probe]\n'
                    'base_url = "https://probe.local"\n'
                    f'api_key = "${{{var}}}"\n', encoding="utf-8")
                (local / ".env").write_text(f"{var}=probe-secret\n",
                                            encoding="utf-8")
                assert var not in os.environ, "前置：系统环境里不应有该变量"

                from deeparche.product.cli.main import _load_config_ready
                with warnings.catch_warnings(record=True) as got:
                    warnings.simplefilter("always")
                    cfg = _load_config_ready(d)
                bad = [str(w.message) for w in got if "未设置" in str(w.message)]
                assert not bad, f"读配置前 .env 未就绪 ⇒ 误报告警: {bad}"
                assert ((cfg.get("providers") or {}).get("probe") or {}).get(
                    "api_key") == "probe-secret", cfg.get("providers")
                print("✅ ① 行为：读配置前先加载 .env（零告警 + 值已解析）")
    finally:
        os.environ.pop(var, None)
        if saved is not None:
            os.environ[var] = saved

    import inspect
    from deeparche.product.cli import main as cli_main

    src = Path(inspect.getsourcefile(cli_main)).read_text(encoding="utf-8")
    assert "from deeparche.product.orch.config" not in src, (
        "`cli/main.py` 不得直连 orch.config（经 process/harness）")
    assert "from deeparche.product.orch.env" not in src, (
        "`cli/main.py` 不得直连 orch.env（经 process/harness）")
    assert "product.orch.actions.config" not in src, (
        "`cli/main.py` 不得直连 orch.actions.config（经 process）")
    ready_src = inspect.getsource(cli_main._load_config_ready)
    assert "load_env(" in ready_src and "config_env.load_config(" in ready_src, (
        f"`_load_config_ready` 必须 env → config 单源: {ready_src}")
    assert ready_src.index("load_env(") < ready_src.index(
        "config_env.load_config("), "来源层 .env 必须先于配置读取（零告警契约）"
    boot_src = inspect.getsource(cli_main._bootstrap_startup)
    assert "load_env(" in boot_src and "bootstrap(" in boot_src, (
        f"`_bootstrap_startup` 必须 env → bootstrap 单源: {boot_src}")
    assert boot_src.index("load_env(") < boot_src.index("bootstrap("), (
        "来源层 .env 必须先于 bootstrap 加载（零告警契约）")
    print("✅ ② 源码：env 先行（reload=process load_config；startup=harness.bootstrap）")


def test_cli_auth_provider_mode_flags_wire():
    """config auth 将 --provider/--reauth/--reconfigure 传给 wizard。"""
    from unittest import mock

    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_auth_flags_"))
    with mock.patch("deeparche.product.cli.auth.run_auth_wizard",
                    return_value=0) as wizard:
        rc, out = _run_argv(
            proj, ["config", "auth", "--target", "user",
                   "--provider", "mimo", "--reauth"])
    assert rc == 0, out
    assert wizard.call_args.kwargs["provider_id"] == "mimo", wizard.call_args
    assert wizard.call_args.kwargs["mode"] == "reauth", wizard.call_args
    with mock.patch("deeparche.product.cli.auth.run_auth_wizard",
                    return_value=0) as wizard:
        rc, out = _run_argv(
            proj, ["config", "auth", "--target", "user",
                   "--provider=mimo", "--reconfigure"])
    assert rc == 0, out
    assert wizard.call_args.kwargs["mode"] == "reconfigure", wizard.call_args
    print("✅ config auth flags：provider/mode 显式接线")


def test_cli_config_help_and_removed_flags():
    """主 help 暴露 config；config init/auth help 与 target 语义一致。"""
    proj = Path(tempfile.mkdtemp(prefix="cli_help_auth_"))
    rc, out = _run_argv(proj, ["--help"])
    assert rc == 0, out
    assert "config" in out and "配置初始化与认证" in out, out[-800:]
    # F28A：顶层 subparser 只显示 config；supervise 只承诺实际支持的入口。
    assert "{config}" in out and "{init,auth}" not in out, out[-1200:]
    assert "--task/--resume" not in out and "/sessions resume" in out, out[-1200:]
    rc, out = _run_argv(proj, ["config", "init", "--help"])
    assert rc == 0 and "--target" in out and "--allow-shadow" in out, out[-800:]
    assert "auth 要求所选层已存在" in out, out
    rc, out = _run_argv(proj, ["config", "auth", "--help"])
    assert rc == 0, out
    for flag in ("--target", "--provider", "--reauth", "--reconfigure"):
        assert flag in out, (flag, out[-800:])
    assert "目标层须已存在" in out, out
    assert "auth 要求所选层已存在" in out, out
    for flag in ("--init", "--auth", "--target", "--allow-shadow",
                 "--provider", "--reauth", "--reconfigure"):
        rc, out = _run_argv(proj, [flag])
        assert rc == 2, (flag, out[-300:])
    for argv in (
            ["config", "init", "--task", "x"],
            ["config", "init", "--exec", "/help"],
            ["config", "init", "--supervise"],
            ["config", "init", "--channel", "demo"],
            ["config", "auth", "--reauth"],
            ["config", "auth", "--reauth", "--reconfigure"]):
        rc, out = _run_argv(proj, argv)
        assert rc == 2, (argv, out[-300:])
    print("✅ 主 help 暴露 config；config help/target 一致；运行参数与旧 flags 可见拒绝")

def test_cli_parser_strictness_and_ranges():
    """P1/P2：禁止 argparse 前缀缩写；剩余显式参数组合 fail-visible。"""
    from deeparche.product.cli.main import (
        _build_arg_parser, _validate_cli_args)
    from deeparche.product.orch.config import resolve_session_config

    defaults = resolve_session_config({})
    parser = _build_arg_parser(defaults, channel_names=("cli",))
    bad_abbrev = (
        ["--work-d", "x"], ["--exe", "/cost"], ["--tas", "x"],
        ["--supervise-time", "1"],
    )
    old_argv = sys.argv
    try:
        for argv in bad_abbrev:
            sys.argv = ["deeparche", *argv]
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    parser.parse_args(argv)
                    code = 0
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
            assert code == 2, ("缩写被接受", argv, err.getvalue())
        # 精确参数仍可解析（值本身不触发装配）。
        parser.parse_args(["--work-dir", "."])
        parser.parse_args(["config", "init", "--target", "local"])
        parser.parse_args(["config", "auth", "--target", "user",
                           "--provider", "mimo", "--reauth"])
        for argv in (["--init"], ["--auth"], ["--target", "local"],
                     ["--allow-shadow"], ["--provider", "mimo"],
                     ["--reauth"], ["--reconfigure"],
                     ["config", "init", "--task", "x"],
                     ["config", "auth", "--exec", "/help"]):
            sys.argv = ["deeparche", *argv]
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    parser.parse_args(argv)
                    code = 0
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
            assert code == 2, ("旧/运行参数被接受", argv, err.getvalue())

        removed = ("replay", "max_output_tokens", "thinking_effort",
                   "context_window", "sandbox", "approval_presenter",
                   "verbose", "history_max", "compact_soft", "compact_hard",
                   "compact_force", "compact_tail", "compact_tail_turns",
                   "supervise_timeout", "supervise_startup_grace",
                   "supervise_max_restarts", "supervise_backoff",
                   "task", "exec")
        parsed = vars(parser.parse_args([]))
        for field in removed:
            assert field not in parsed, f"已删除 flag 仍产生 args.{field}"

        def problem(argv):
            args = parser.parse_args(argv)
            return _validate_cli_args(args)

        cases = (
            (["--task", ""], "--task 不能为空"),
        )
        for argv, needle in cases:
            text = problem(argv)
            assert text and needle in text, (argv, text)
        assert problem(["--exec", "/sessions resume main s",
                        "--task", "go"]) is None
        print("✅ P1/P2：无前缀缩写；task/supervise 组合严格；"
              "删除 flag 不再产生 args 字段；config 独立子命令")
    finally:
        sys.argv = old_argv


def test_cli_help_precedence_and_unknown_without_config():
    """P2：config help 不依赖配置；无配置未知 flag 不被首次引导遮蔽。"""
    proj = Path(tempfile.mkdtemp(prefix="cli_help_precedence_"))
    _seed_user_level()
    rc, out = _run_argv(proj, ["config", "init", "--help"])
    assert rc == 0 and "usage:" in out.lower(), (rc, out[-500:])
    assert not (proj / ".deeparche" / "deeparche.toml").exists()
    rc, out = _run_argv(
        proj, ["config", "auth", "--target", "user", "--help"])
    assert rc == 0 and "usage:" in out.lower(), (rc, out[-500:])
    rc, out = _run_argv(proj, ["--version"])
    assert rc == 0 and "deeparche" in out.lower(), (rc, out[-500:])

    rc, out = _run_argv(proj, ["config", "init", "--exec", "noop"])
    assert rc == 2 and "unrecognized" in out.lower(), (rc, out[-500:])

    rc, out = _run_argv(proj, ["--replay"])
    assert rc == 2 and "unrecognized" in out.lower(), (rc, out[-500:])

    with _fresh_home("cli_unknown_home_"):
        proj2 = Path(tempfile.mkdtemp(prefix="cli_unknown_flag_"))
        rc, out = _run_argv(proj2, ["--bogus"])
        assert rc == 2, (rc, out[-500:])
        assert "bogus" in out.lower() or "unrecognized" in out.lower(), out[-500:]
    print("✅ P2：config help 优先；无配置未知 flag 拒绝")


def test_cli_init_local_shadow_gate():
    """真实 CLI：user 唯一来源时 config init local 需 --allow-shadow。"""
    proj = Path(tempfile.mkdtemp(prefix="cli_init_shadow_"))
    _seed_user_level()
    rc, out = _run_argv(proj, ["config", "init", "--target", "local"])
    assert rc == 1 and "--allow-shadow" in out, (rc, out[-500:])
    rc, out = _run_argv(
        proj, ["config", "init", "--target", "local", "--allow-shadow"])
    assert rc == 0, (rc, out[-500:])
    assert (proj / ".deeparche" / "deeparche.toml").is_file()
    rc, out = _run_argv(proj, ["config", "init", "--target", "user"])
    assert rc == 1 and "遮蔽" in out, (rc, out[-500:])
    print("✅ config init local：shadow gate / --allow-shadow / init user 拒绝")

def test_cli_session_startup_restore():
    """--session：交互/--exec 启动前恢复；缺失可见拒绝；无空新会话落盘。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_session_launch_"))
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        sessions = _make_session(proj, "sess-fixed")
        rc, out = _run_argv(
            proj, ["--session", "sess-fixed", "--exec", "/cost"])
        assert rc == 0, out[-800:]
        assert "恢复会话: sess-fixed" in out, out[-800:]
        assert _session_dirs(sessions) == {"sess-fixed"}, _session_dirs(sessions)

        # 交互式：stdin EOF 立即退出；启动仍必须先恢复。
        rc, out = _run_argv(proj, ["--session", "sess-fixed"])
        assert rc == 0, out[-800:]
        assert "恢复会话: sess-fixed" in out, out[-800:]
        assert _session_dirs(sessions) == {"sess-fixed"}, _session_dirs(sessions)

        # --task：先恢复，再用同一 env 执行一轮（fake 模型，无真实 API）。
        from unittest import mock

        def _fake_stream(self, messages, tools=None, capabilities=None,
                         response_format=None, *, reasoning=()):
            yield {"type": "text", "delta": "FAKE_SESSION_OK"}
            yield {"type": "done", "finish_reason": "stop"}

        with mock.patch("deeparche.llm.adapter.ProtocolAdapter.chat_stream",
                        _fake_stream):
            rc, out = _run_argv(
                proj, ["--session", "sess-fixed", "--task", "say ok"])
        assert rc == 0, out[-1200:]
        assert "恢复会话: sess-fixed" in out and "FAKE_SESSION_OK" in out, \
            out[-1200:]

        rc, out = _run_argv(
            proj, ["--session", "missing-id", "--exec", "/cost"])
        assert rc == 2 and "不存在" in out, out[-800:]
        _make_session(proj, "corrupt-id")
        (sessions / "corrupt-id" / "session.db").write_bytes(
            b"not-a-sqlite-db")
        rc, out = _run_argv(
            proj, ["--session", "corrupt-id", "--exec", "/cost"])
        assert rc == 2 and ("损坏" in out or "不可恢复" in out), out[-800:]
        # SQLite 读连接/OS 文件句柄可能瞬时占用：重试清理，避免半删目录
        # （缺 session.meta.json + 坏 session.db）污染后续 list。
        import gc
        gc.collect()
        for _ in range(20):
            shutil.rmtree(sessions / "corrupt-id", ignore_errors=True)
            if not (sessions / "corrupt-id").exists():
                break
            time.sleep(0.05)
        assert not (sessions / "corrupt-id").exists(), \
            "损坏会话目录清理失败（测试夹具）"
        rc, out = _run_argv(proj, ["--session-id", "sess-fixed"])
        assert rc == 2 and "unrecognized" in out.lower(), out[-800:]
        rc, out = _run_argv(proj, ["--session", ""])
        assert rc == 2 and "--session" in out, out[-800:]

        # S4：子会话在父不活跃时统一恢复 + 根绑定（kind 不变、不静默 promote）
        _make_session(proj, "parent-1", {"agent": "code"})
        _make_session(
            proj, "sub-child",
            {"agent_type": "subagent", "parent": "parent-1",
             "root": "parent-1", "lineage": ["parent-1"], "agent": "code"})
        rc, out = _run_argv(
            proj, ["--session", "sub-child", "--exec", "/cost"])
        assert rc == 0 and "恢复会话: sub-child" in out, out[-1200:]
        _child_store = make_session_store(sessions)
        _child_loaded = _child_store.load_window("sub-child")
        assert _child_loaded is not None
        try:
            child_cp = _child_loaded["checkpoint"]
        finally:
            _child_loaded["event_archive"].close()
        assert child_cp.get("agent_type") == "subagent", child_cp
        assert "0.45.7" not in out, out[-800:]

        # S4：父活跃（同工作区 supervisor 心跳）⇒ 拒绝并提示 --detach
        sup_dir = proj / ".deeparche" / "supervisor"
        sup_dir.mkdir(parents=True, exist_ok=True)
        hb = sup_dir / "heartbeat-test.json"
        hb.write_text(json.dumps({
            "pid": os.getpid(), "session_id": "parent-1",
            "phase": "ready", "ts": time.time(),
        }), encoding="utf-8")
        rc, out = _run_argv(
            proj, ["--session", "sub-child", "--exec", "/cost"])
        assert rc == 2 and "--detach" in out, out[-1200:]
        assert "/sessions resume subagent sub-child" in out, out[-1200:]
        hb.unlink()

        # S4：/resume 已移除 —— --exec 旧形式必须未知命令拒绝
        rc, out = _run_argv(proj, ["--exec", "/resume sess-fixed"])
        assert rc == 2 and "未知命令" in out, out[-1000:]
        print("✅ --session：恢复后进入/执行；子会话统一恢复；父活跃拒绝；"
              "/resume --exec 拒绝；无空新会话")
    finally:
        os.environ.pop("CLI_CFG_KEY", None)


def test_cli_invocation_plan_repeated_tasks_and_mixed():
    """F25E：重复 --task 全执行；task/exec 混排按 argv 顺序。"""
    _seed_user_level()
    proj = Path(tempfile.mkdtemp(prefix="cli_plan_"))
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        from unittest import mock

        def _fake_stream(self, messages, tools=None, capabilities=None,
                         response_format=None, *, reasoning=()):
            yield {"type": "text", "delta": "PLAN_OK"}
            yield {"type": "done", "finish_reason": "stop"}

        with mock.patch("deeparche.llm.adapter.ProtocolAdapter.chat_stream",
                        _fake_stream):
            rc, out = _run_argv(proj, ["--task", "FIRST", "--task", "SECOND"])
        assert rc == 0, out[-1200:]
        first, second = out.find("> FIRST"), out.find("> SECOND")
        assert -1 < first < second, out[-1200:]

        with mock.patch("deeparche.llm.adapter.ProtocolAdapter.chat_stream",
                        _fake_stream):
            rc, out = _run_argv(
                proj, ["--task", "FIRST", "--exec", "/cost",
                       "--task", "SECOND"])
        assert rc == 0, out[-1200:]
        assert -1 < out.find("> FIRST") < out.find("> SECOND"), out[-1200:]

        # 用户错误聚合：继续后续命令，最终退出 2。
        rc, out = _run_argv(
            proj, ["--exec", "/no-such-command", "--exec", "/also-no"])
        assert rc == 2 and out.count("未知命令") >= 2, out[-1200:]
        print("✅ InvocationPlan：重复 task 全执行；task/exec 按序；"
              "用户错误聚合继续")
    finally:
        os.environ.pop("CLI_CFG_KEY", None)


def test_cli_plan_internal_error_stops():
    """F27C：CommandStep internal_error 立即停止，后续步骤不执行。"""
    from types import SimpleNamespace as _NS
    from unittest import mock

    from deeparche.product.harness import CommandOutcome, CommandResultInfo
    from deeparche.product.cli.main import (
        CommandStep, InvocationPlan, _run_plan)

    calls: list[str] = []

    class _Control:
        def command(self, text, **_kwargs):
            calls.append(text)
            if text == "/one":
                return CommandOutcome(
                    ok=False,
                    last_command_result=CommandResultInfo(
                        ok=False, status="internal_error", exit_code=1))
            return CommandOutcome(ok=True)

        def close(self) -> None:
            return None

    env = _NS(control=_Control(), work_dir=tempfile.mkdtemp(prefix="plan_ie_"),
              args=_NS(verbose=False), history=None)

    with mock.patch("deeparche.product.cli.main._cleanup_subagents"):
        rc = _run_plan(
            env, InvocationPlan((CommandStep("/one"), CommandStep("/two"))))
    assert rc == 1, rc
    assert calls == ["/one"], calls
    print("✅ F27C：internal_error 立即停止（后续 CommandStep 不执行）")


def test_cli_removed_config_override_flags_fail_visible():
    """F25B：12 个配置覆盖 flag + --replay 全部 unknown fail-visible。"""
    proj = Path(tempfile.mkdtemp(prefix="cli_cfg_flags_removed_"))
    removed = (
        ("--max-output-tokens", "1"),
        ("--thinking-effort", "high"),
        ("--context-window", "1"),
        ("--sandbox", "auto"),
        ("--approval-presenter", "local"),
        ("--verbose", None),
        ("--history-max", "1"),
        ("--compact-soft", "0.5"),
        ("--compact-hard", "0.8"),
        ("--compact-force", "0.9"),
        ("--compact-tail", "1"),
        ("--compact-tail-turns", "1"),
        ("--replay", None),
        ("--auto-title", None),
    )
    for flag, value in removed:
        argv = [flag] if value is None else [flag, value]
        rc, out = _run_argv(proj, argv)
        assert rc == 2, (flag, out[-300:])
        assert "unrecognized" in out.lower(), (flag, out[-400:])
    print("✅ 12 个配置覆盖 flag + --replay：全部 unknown fail-visible")


def test_cli_removed_model_flags_unknown_not_invalid_choice():
    """A4：C4b 已删除的模型/供应商 flag 顶层识别为 unknown。

    此前带值时 argparse 把值当 `{config}` 位置参数 ⇒
    `argument {config}: invalid choice: '<value>'`，不指出未知 flag。
    config auth --provider 仍是合法子命令参数（不得误伤）。
    """
    proj = Path(tempfile.mkdtemp(prefix="cli_model_flags_removed_"))
    for flag, value in (("--agent", "code"), ("--provider", "mimo"),
                        ("--model", "fake-model"), ("--thinking", "high"),
                        ("--max-turns", "3"), ("--auto-title", "x")):
        rc, out = _run_argv(proj, [flag, value])
        assert rc == 2, (flag, out[-300:])
        assert f"unrecognized arguments: {flag}" in out.lower(), \
            (flag, out[-400:])
        assert "invalid choice" not in out.lower(), (flag, out[-400:])

    from unittest import mock

    _seed_user_level()
    with mock.patch("deeparche.product.cli.auth.run_auth_wizard",
                    return_value=0) as wizard:
        rc, out = _run_argv(
            proj, ["config", "auth", "--target", "user",
                   "--provider", "mimo"])
    assert rc == 0, out[-400:]
    assert wizard.call_args.kwargs["provider_id"] == "mimo", wizard.call_args
    print("✅ 已删除模型/供应商 flag：unknown fail-visible（不再 invalid choice）；"
          "config auth --provider 合法")


def test_cli_allow_workdir_audit_keeps_long_path_tail():
    """A3：`--allow-workdir` 长路径审计摘要保留尾部（只修审计展示）。"""
    from deeparche.product.orch.approval import audit_path

    _seed_user_level()
    root = Path(tempfile.mkdtemp(prefix="cli_audit_long_"))
    proj = (root / ("long1_" + "x" * 50) / ("long2_" + "y" * 50)
            / "tmp_all")
    proj.mkdir(parents=True)
    os.environ["CLI_CFG_KEY"] = "k"
    try:
        rc, out = _run_argv(proj, ["--exec", "/help"])
        assert rc == 0, out[-400:]
        text = audit_path(str(proj)).read_text(encoding="utf-8")
        assert "workspace-trust" in text and "allow-flag" in text, text
        line = next(ln for ln in text.splitlines() if "workspace-trust" in ln)
        mid = line.split("allow-flag | ", 1)[1].split(" | 审批人", 1)[0]
        assert len(mid) == 120 and "…" in mid, mid
        assert str(proj)[-60:] in mid, mid
        assert "tmp_all" in mid, mid
    finally:
        os.environ.pop("CLI_CFG_KEY", None)
    print("✅ --allow-workdir 长路径：审计摘要保留路径尾部")


def test_cli_startup_confirm_joins_and_second_start_is_trusted():
    """真实 CLI 启动 y ⇒ joined 落用户级；第二次启动 trusted 不再询问。"""
    from unittest import mock

    with _fresh_home("cli_startup_trust_home_") as user_dir:
        _seed_user_level_at(user_dir)
        proj = Path(tempfile.mkdtemp(prefix="cli_startup_trust_proj_"))
        os.environ["CLI_CFG_KEY"] = "k"
        try:
            prompts: list[str] = []
            with mock.patch(
                    "deeparche.product.cli.repl.HAS_PROMPT_TOOLKIT", False):
                rc, out = _run_argv(
                    proj, [], allow_workdir=False,
                    tty_inputs=["y", "/quit"], input_log=prompts)
            assert rc == 0, out[-800:]
            assert any("加入工作区" in p for p in prompts), prompts
            assert "未登记工作区，拒绝启动" not in out, out[-800:]

            key = os.path.realpath(proj).replace("\\", "/")
            table = _workspace_table(user_dir)
            assert key in table, (key, table)
            from deeparche.product.orch.workspaces import is_trusted_workspace
            assert is_trusted_workspace(proj), "y 后必须精确命中信任"
            assert _workspace_trust_audit_lines(proj) == [], "joined 不新增审计"

            second: list[str] = []
            with mock.patch(
                    "deeparche.product.cli.repl.HAS_PROMPT_TOOLKIT", False):
                rc2, out2 = _run_argv(
                    proj, [], allow_workdir=False,
                    tty_inputs=["/quit"], input_log=second)
            assert rc2 == 0, out2[-800:]
            assert not any("加入工作区" in p for p in second), second
            assert "未登记工作区" not in out2, out2[-800:]
            assert _workspace_table(user_dir) == table, "trusted 不得改写配置"
        finally:
            os.environ.pop("CLI_CFG_KEY", None)
    print("✅ 真实 CLI 启动 y ⇒ joined；第二次 trusted 不再询问")


def test_cli_startup_refuse_writes_nothing_and_exits_3():
    """真实 CLI 启动 n ⇒ refused：不写配置、退出码 3、无新增审计。"""
    from unittest import mock

    with _fresh_home("cli_startup_refuse_home_") as user_dir:
        _seed_user_level_at(user_dir)
        proj = Path(tempfile.mkdtemp(prefix="cli_startup_refuse_proj_"))
        os.environ["CLI_CFG_KEY"] = "k"
        try:
            prompts: list[str] = []
            with mock.patch(
                    "deeparche.product.cli.repl.HAS_PROMPT_TOOLKIT", False):
                rc, out = _run_argv(
                    proj, [], allow_workdir=False,
                    tty_inputs=["n"], input_log=prompts)
            assert rc == 3, (rc, out[-800:])
            assert any("加入工作区" in p for p in prompts), prompts
            assert "未登记工作区，拒绝启动" in out, out[-800:]
            assert _workspace_table(user_dir) == {}, "n 不得写用户声明"
            assert _workspace_trust_audit_lines(proj) == [], "refused 不新增审计"
        finally:
            os.environ.pop("CLI_CFG_KEY", None)
    print("✅ 真实 CLI 启动 n ⇒ refused：不写、退出码 3、无新增审计")


def test_cli_allow_workdir_is_one_shot_and_audited_once():
    """--allow-workdir ⇒ 放行但不写用户声明；allow-flag 审计恰好一条。"""
    with _fresh_home("cli_allow_flag_home_") as user_dir:
        _seed_user_level_at(user_dir)
        proj = Path(tempfile.mkdtemp(prefix="cli_allow_flag_proj_"))
        os.environ["CLI_CFG_KEY"] = "k"
        try:
            rc, out = _run_argv(proj, ["--exec", "/help"])
            assert rc == 0, out[-800:]
            assert _workspace_table(user_dir) == {}, "allow-flag 不得写声明"
            from deeparche.product.orch.workspaces import is_trusted_workspace
            assert not is_trusted_workspace(proj), "allow-flag 不得持久登记"
            lines = _workspace_trust_audit_lines(proj)
            assert len(lines) == 1, lines
            assert "allow-flag" in lines[0], lines
        finally:
            os.environ.pop("CLI_CFG_KEY", None)
    print("✅ --allow-workdir 一次性放行、不写声明、allow-flag 审计恰好一条")


def test_cli_startup_gate_uses_canonical_entry_without_confirmed():
    """CLI 启动门禁必须走 canonical DTO；`mode="confirmed"` 必须消失。"""
    from types import SimpleNamespace as NS
    from deeparche.product.cli import main as cli_main

    src = (Path(__file__).parent.parent / "product" / "cli"
           / "main.py").read_text(encoding="utf-8")
    assert 'mode = "confirmed"' not in src, "confirmed 第二套放行语义必须删除"
    assert "control.startup_trust(" in src, "启动门禁必须走 canonical 决策入口"
    assert "info.trusted" not in src, "启动门禁不得复用只读状态做放行判定"

    # show=True 的 work_dir 回执：路径与中文括号之间有一个空格（token 两侧可双击）
    class _Ctl:
        def trust(self, path):
            assert path == "D:/demo", path

        def startup_trust(self, path, *, interactive, allow_flag=False,
                          confirm=None):
            return NS(allowed=True, mode="trusted", fix_hint="", paths=())

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        gate = cli_main._startup_trust_gate(
            NS(allow_workdir=None, invocation_plan=cli_main.InvocationPlan()),
            "D:/demo", _Ctl(), show=True)
    assert gate.allowed, gate
    assert "工作区: D:/demo （trusted）" in buf.getvalue(), buf.getvalue()
    print("✅ 启动门禁走 canonical startup_trust；confirmed 分支已删除")


def test_cli_supervise_tuning_flags_fail_visible():
    """F25C：四个 supervisor 调参 flag 全部 unknown fail-visible。"""
    proj = Path(tempfile.mkdtemp(prefix="cli_sup_flags_removed_"))
    for flag in ("--supervise-timeout", "--supervise-startup-grace",
                 "--supervise-max-restarts", "--supervise-backoff"):
        rc, out = _run_argv(proj, [flag, "1"])
        assert rc == 2, (flag, out[-300:])
        assert "unrecognized" in out.lower(), (flag, out[-400:])
    print("✅ 四个 supervisor 调参 flag：全部 unknown fail-visible")


def test_cli_config_auth_requires_existing_layer():
    """config auth 不创建层：local/user 缺失时提示先 config init。"""
    with _fresh_home("cli_cfg_auth_missing_") as _layer:
        proj = Path(tempfile.mkdtemp(prefix="cli_cfg_auth_missing_proj_"))
        for target in ("local", "user"):
            rc, out = _run_argv(
                proj, ["config", "auth", "--target", target])
            assert rc == 1, (target, out[-400:])
            assert f"config init --target {target}" in out, (target, out[-500:])
        print("✅ config auth 不创建层；local/user 缺失均可见提示 config init")


def test_cli_exec_command_confirmation_switch():
    """`[approval].command_confirmation`：--exec 破坏性命令的全局开关（T2）。

    默认 true：非 TTY `--exec` 仍发布总线确认（`DACH_APPROVAL_TIMEOUT_S`
    到点按拒绝处理 → 会话保留）；false：同一命令直接执行（不发布确认、
    不等待）——证明门禁在 `CommandContext.confirm` 单点，且 --exec 同源。
    """
    with _fresh_home("cli_cmd_confirm_home_") as user_dir:
        _seed_user_level_at(user_dir)
        proj = Path(tempfile.mkdtemp(prefix="cli_cmd_confirm_proj_"))
        os.environ["CLI_CFG_KEY"] = "k"
        os.environ["DACH_APPROVAL_TIMEOUT_S"] = "1"
        try:
            sessions_root = _make_session(proj, "sess-cmd-confirm")
            # 默认 true：确认照旧（非 TTY auto -> bus；无作答 → 超时拒绝）
            rc, out = _run_cli(proj, "/sessions delete sess-cmd-confirm")
            assert rc == 0, out[-800:]
            assert "需要确认" in out, out[-800:]
            assert "sess-cmd-confirm" in _session_dirs(sessions_root), \
                "默认 true：无人作答必须拒绝删除"
            # false：同一命令不再发布确认/不等待，直接删除
            (user_dir / "permissions.toml").write_text(
                "[approval]\ncommand_confirmation = false\n",
                encoding="utf-8")
            rc, out = _run_cli(proj, "/sessions delete sess-cmd-confirm")
            assert rc == 0, out[-800:]
            assert "需要确认" not in out, out[-800:]
            assert "已删除会话 sess-cmd-confirm" in out, out[-800:]
            assert "sess-cmd-confirm" not in _session_dirs(sessions_root)
        finally:
            os.environ.pop("CLI_CFG_KEY", None)
            os.environ.pop("DACH_APPROVAL_TIMEOUT_S", None)
    print("✅ --exec 命令确认开关：默认 true 走总线；false 直接执行")


if __name__ == "__main__":
    tests = [
        test_cli_sequence_writes_only_workspace,
        test_cli_runtime_data_still_anchored_to_work_dir,
        test_cli_init_bootstrap_creates_templates_only,
        test_cli_config_init_command_removed,
        test_cli_exec_batch_continues_on_user_state_errors,
        test_cli_bootstrap_flags_rejected,
        test_config_auth_is_cli_only,
        test_cli_auth_provider_mode_flags_wire,
        test_cli_config_help_and_removed_flags,
        test_cli_parser_strictness_and_ranges,
        test_cli_help_precedence_and_unknown_without_config,
        test_cli_init_local_shadow_gate,
        test_cli_session_startup_restore,
        test_cli_invocation_plan_repeated_tasks_and_mixed,
        test_cli_workdir_file_or_missing_is_clean_error,
        test_cli_removed_config_override_flags_fail_visible,
        test_cli_removed_model_flags_unknown_not_invalid_choice,
        test_cli_allow_workdir_audit_keeps_long_path_tail,
        test_cli_startup_confirm_joins_and_second_start_is_trusted,
        test_cli_startup_refuse_writes_nothing_and_exits_3,
        test_cli_allow_workdir_is_one_shot_and_audited_once,
        test_cli_startup_gate_uses_canonical_entry_without_confirmed,
        test_cli_plan_internal_error_stops,
        test_cli_supervise_tuning_flags_fail_visible,
        test_cli_config_auth_requires_existing_layer,
        test_cli_config_read_precedes_env_load,
        test_cli_exec_command_confirmation_switch,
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
        print(f"\nCLI 配置隔离测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nCLI 配置隔离测试全部通过 ✅（{len(tests)} 项）")
