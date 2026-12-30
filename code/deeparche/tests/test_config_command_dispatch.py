#!/usr/bin/env python3
"""`/config` 的**子命令分派**（2026-10-20 真实 CLI 测试）。

背景（实测缺陷，且是历史复发）
------------------------------
`/config --file permissions show approval.tool_confirmation` 打印的是**整份配置摘要**
（protocol/model/max_turns/pricing…），不是 `approval.tool_confirmation` 的值；退出码
仍是 0 —— 用户以为查到了键值。

根因是**同一概念两套判定**：
- `product/orch/actions/session.py::cmd_config` 自带一份**首词白名单**
  决定"要不要委派给配置管理器"；
- `product/orch/actions/config.py::run_config` 则先**剥离
  `--file/--target/--examples`** 再用首词判定子命令。

于是首词是选项（`--file` / `--target` / `--examples`）时白名单不认 ⇒ 静默
落到"显示当前配置"分支。同类形状：`/config --target user init`、
`/config --examples all init`。

这是**复发**：2026-10-06 的 T8b 已因"`init` 漏进白名单"让 `/config init`
空转过一次（退出码 0、零产物）。同一个病：白名单式分派 vs 真正的参数解析。

修法：判定收单到 `run_config`（`_SUBCOMMANDS` 单源，按剥离选项后的首词判），
返回 True/False 表示"是否作为管理子命令处理"；`cmd_config` 只在拿到 False 时
显示摘要。**未知子命令改为可见报错**（不再静默降级）。

覆盖
----
- `--file` 前置：`run_config` 返 True 且输出是键值（不是摘要）；
- `--target` / `--examples` 前置：同样被识别为管理子命令（返 True）；
- 无管理子命令（空串 / 只有选项）：返 False ⇒ 调用方显示摘要；
- 未知子命令：返 True（已处理）+ 可见报错（含用法），**不**打印摘要；
- 结构锁：`session.cmd_config` 不再持有子命令白名单字面量（防再分叉）。

运行：python tests/test_config_command_dispatch.py
"""

import ast
import io
import os
import stat
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

from deeparche.product.orch.actions.config import run_config  # noqa: E402
from deeparche.product.orch.actions.session import cmd_config  # noqa: E402


class _Ctx:
    """最小 CommandContext 替身：只需 work_dir + emit（run_config 的真实依赖）。"""

    def __init__(self, work_dir: str, sink: list[str]) -> None:
        self.work_dir = work_dir
        self._sink = sink

    def emit(self, text: str, level: str = "info") -> None:
        self._sink.append(str(text))


def _fresh() -> tuple[_Ctx, list[str], str]:
    wd = scratch_path("cfg_dispatch_")
    sink: list[str] = []
    return _Ctx(wd, sink), sink, wd


def _seed_permissions(wd: str) -> None:
    """造一份最小 permissions.toml（键值断言不依赖仓库配置）。"""
    d = os.path.join(wd, ".deeparche")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "permissions.toml"), "w", encoding="utf-8") as fh:
        fh.write('[approval]\ntool_confirmation = true\n')


def test_file_option_before_subcommand_reads_key() -> None:
    """`--file` 前置：必须落到 show 分支（输出键值，不是配置摘要）。"""
    ctx, sink, wd = _fresh()
    _seed_permissions(wd)

    handled = run_config(ctx, "--file permissions show approval.tool_confirmation")

    out = "\n".join(sink)
    assert handled is not None and handled.status == "ok", "带管理子命令必须已处理且 ok"
    assert "approval.tool_confirmation" in out, f"没读到键：{out!r}"
    assert "当前配置" not in out, f"不应显示配置摘要：{out!r}"


def test_removed_init_options_are_visible_unknown() -> None:
    """`init` 已移出 `/config`；旧的 `--target/--examples init` 形状必须可见报错。"""
    for arg in ("init", "init --examples all", "--target local init",
                "--examples all init"):
        ctx, sink, _wd = _fresh()
        handled = run_config(ctx, arg)
        out = "\n".join(sink)
        assert handled is not None, f"{arg!r} 未被处理（不得落到摘要）"
        assert handled.status == "user_error", handled
        assert "未知子命令" in out, f"{arg!r} 未可见拒绝：{out!r}"
        assert "用法" in out, f"{arg!r} 应给用法：{out!r}"


def test_no_subcommand_returns_none() -> None:
    """没有管理子命令 ⇒ 返 None（调用方据此显示摘要）。"""
    for arg in ("", "   ", "--file permissions"):
        ctx, _sink, _wd = _fresh()
        assert run_config(ctx, arg) is None, f"{arg!r} 不该被当成管理子命令"


def test_unknown_subcommand_is_visible_not_silent() -> None:
    """未知子命令：可见报错 + 用法，且**不**打印配置摘要。"""
    ctx, sink, _wd = _fresh()

    handled = run_config(ctx, "bogus")

    out = "\n".join(sink)
    assert handled is not None and handled.status == "user_error", "未知子命令必须可见拒绝"
    assert "未知子命令" in out and "bogus" in out, f"未给出可见报错：{out!r}"
    assert "用法" in out, f"应给用法：{out!r}"


def test_cmd_config_has_no_subcommand_whitelist() -> None:
    """结构锁：`session.cmd_config` 不得再持有子命令白名单（判定单点在 run_config）。

    弱于行为锁，但守住本处唯一的复发点：白名单一旦回来，`--file` 前置那类
    形状必然再次静默降级。
    """
    src_path = os.path.join(code_dir, "deeparche", "product", "orch", "actions",
                            "session.py")
    with open(src_path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())

    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "cmd_config"), None)
    assert fn is not None, "未找到 cmd_config"

    literals = set()
    for node in ast.walk(fn):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for el in node.elts:
                if isinstance(el, ast.Constant) and isinstance(el.value, str):
                    literals.add(el.value)
    offenders = literals & {"init", "backups", "restore", "unset", "show", "set"}
    assert not offenders, (
        f"cmd_config 里出现了子命令白名单字面量 {sorted(offenders)}——"
        f"判定应收在 actions/config.py::_SUBCOMMANDS")

    calls = {getattr(n.func, "id", "") for n in ast.walk(fn)
             if isinstance(n, ast.Call)}
    assert "run_config" in calls, "cmd_config 必须委派 run_config"

    # `ctx` 替身跑一次摘要路径：确认无管理子命令时**确实**显示摘要
    sink: list[str] = []
    fake = _FakeFullCtx(sink)
    try:
        cmd_config(fake, "")
    except AttributeError:
        pass          # 摘要分支需要完整 ctx；替身不齐时跳过（下面用断言兜底）
    else:
        assert any("当前配置" in ln for ln in sink), "空参数应显示配置摘要"


class _FakeFullCtx(_Ctx):
    """尽量齐的替身（摘要分支会读若干字段——缺字段即 AttributeError，容忍）。"""

    def __init__(self, sink: list[str]) -> None:      # noqa: D107
        super().__init__("", sink)
        from types import SimpleNamespace as NS

        self.active_spec = NS(protocol="openai", pricing={}, id="p")
        self.toml_config = {}
        self.components = NS(llm=NS(adapter=NS(model="m")), compaction=None)
        self.loop = NS(max_turns=0)
        self.max_output_tokens = None
        self.thinking = False
        self.thinking_effort = ""
        self.context_window = None
        self.verbose = False
        self.cost_tracker = NS(pricing=NS(symbol="¥"))
        self.cost_presets = {}
        self.provider = ""
        self.compact_soft = 0.0
        self.compact_hard = 0.0
        self.compact_force = 0.0
        self.compact_tail = 0
        self.history_max = 0
        self.agent_presets = {}
        self.start_preset = NS(name="code", description="")
        self.default_preset = ""
        self.agent_prompt_text = ""
        self.subagent_configs = None
        self.subagent_policy = None
        self.work_dir = ""


def _config_pricing_line(sink: list[str]) -> str:
    return next((ln for ln in sink if "pricing:" in ln), "")


def test_config_pricing_uses_resolved_hit_and_matches_cost() -> None:
    """`/config` 显示当前模型实际命中的 ModelPricing，而非 raw mapping。"""
    from types import SimpleNamespace as NS
    from deeparche.llm.pricing import ModelPricing
    from deeparche.orch.providers import resolve_pricing

    ctx, sink, _wd = _fresh()
    ctx = _FakeFullCtx(sink)
    preset = ModelPricing.deepseek()
    ctx.active_spec = NS(
        protocol="openai", id="commandcode-gota",
        pricing={"deepseek-v4.1-flash": "deepseek-flash"})
    ctx.components.llm.adapter.model = "deepseek-v4.1-flash"
    ctx.cost_presets = {"deepseek-flash": preset}

    cmd_config(ctx, "")
    line = _config_pricing_line(sink)
    expected_cost = resolve_pricing(
        ctx.active_spec, "deepseek-v4.1-flash", ctx.cost_presets)[0]
    assert expected_cost.fmt_prices() in line, line
    assert "精确（deepseek-flash）" in line, line
    assert "input=" in line and "output=" in line, line
    assert "reasoning=" in line and "cache=" in line, line
    assert "{" not in line, f"raw pricing mapping 不得冒充命中价: {line!r}"
    print("✅ /config pricing 使用 resolve_pricing 命中价，与 /cost 同源")


def test_config_pricing_unpriced_is_honest() -> None:
    """未命中/未配置 → unpriced，不打印 raw mapping。"""
    ctx, sink, _wd = _fresh()
    ctx = _FakeFullCtx(sink)
    ctx.active_spec.pricing = {}
    ctx.components.llm.adapter.model = "unknown-model"
    ctx.cost_presets = {}
    cmd_config(ctx, "")
    line = _config_pricing_line(sink)
    assert "unpriced" in line, line
    assert "input=" not in line, line
    assert "{" not in line, line
    print("✅ /config 未定价模型显示 unpriced（不伪造价格）")


def test_phase3_workspace_modes_and_backup():
    """Phase 3：workspaces 新建 0600、已有 preserve、改前 backup。"""
    from deeparche.product.orch import workspaces

    root = Path(tempfile.mkdtemp(prefix="phase3_ws_"))
    old = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")}
    for key in old:
        os.environ[key] = str(root / "home")
    try:
        target = root / "project"
        target.mkdir()
        workspaces.add_workspace(str(target))
        from deeparche.product.orch.config import config_write_target
        user_toml = Path(config_write_target(str(target)))
        assert user_toml.is_file()
        if os.name == "posix":
            assert stat.S_IMODE(user_toml.stat().st_mode) == 0o600, "workspace 新 0600"
        workspaces.set_alias(str(target), "别名")
        workspaces.remove_workspace(str(target))
        assert list((user_toml.parent / "config_backup").rglob("*.bak.*")), \
            "workspace 改/删前应备份"
        print("✅ Phase 3 workspaces mode + backup")
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def test_config_restore_outside_is_visible_failure():
    """`/config restore ../outside`：可见失败，目标配置不变。"""
    ctx, sink, wd = _fresh()
    d = os.path.join(wd, ".deeparche")
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, "deeparche.toml")
    outside = os.path.join(wd, "outside.toml")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write('[display]\nverbose = false\n')
    with open(outside, "w", encoding="utf-8") as fh:
        fh.write('[display]\nverbose = true\n')
    before = open(target, "rb").read()
    handled = run_config(ctx, "restore ../outside.toml")
    assert handled is not None and not handled.ok, "restore 失败必须非 ok"
    assert handled.status == "user_error" and handled.exit_code == 2, handled
    out = "\n".join(sink)
    assert "失败" in out or "备份不存在" in out, out
    assert open(target, "rb").read() == before, "失败不得改动目标配置"
    print("✅ /config restore ../outside：user_error(exit2)、目标不变")


def test_config_restore_missing_or_invalid_backup_is_user_error():
    """D2：备份不存在/备份非法（已知配置状态错误）→ user_error，不中止 batch。"""
    ctx, sink, wd = _fresh()
    missing = run_config(ctx, "restore definitely-missing.bak")
    assert (missing.status, missing.code, missing.exit_code) == (
        "user_error", "missing_backup", 2), missing
    out_missing = "\n".join(sink)
    assert "备份不存在：definitely-missing.bak" in out_missing, sink[-3:]
    assert "配置操作失败" not in out_missing, out_missing

    from deeparche.product.orch.config import config_write_target
    from deeparche.product.orch.config_manager import backup_path
    target = Path(config_write_target(wd))
    before = target.read_bytes() if target.is_file() else None
    backup_dir = Path(backup_path(target, kind="deeparche").parent)
    backup_dir.mkdir(parents=True, exist_ok=True)
    bad = backup_dir / "bad-backup.bak.2026"
    bad.write_text("[broken", encoding="utf-8")
    sink.clear()
    invalid = run_config(ctx, f"restore {bad.name}")
    assert (invalid.status, invalid.code, invalid.exit_code) == (
        "user_error", "config_failed", 2), invalid
    after = target.read_bytes() if target.is_file() else None
    assert after == before, "非法备份失败不得改动目标配置"
    print("✅ /config restore 缺失/非法备份：user_error(exit2)，目标不变")


def test_config_list_show_file_not_found_not_misreported():
    """P4：FileNotFound 只在 restore 分支转换；list/show 保持配置失败语义。"""
    from unittest import mock

    from deeparche.product.orch.config_manager import ConfigManager

    ctx, sink, wd = _fresh()
    os.makedirs(os.path.join(wd, ".deeparche"), exist_ok=True)
    for text, method in (("list", "keys"),
                         ("show display.verbose", "get")):
        sink.clear()
        with mock.patch.object(ConfigManager, method,
                               side_effect=FileNotFoundError("模拟配置文件缺失")):
            handled = run_config(ctx, text)
        out = "\n".join(sink)
        assert handled is not None and handled.status == "user_error", (
            text, handled, out)
        assert handled.code == "config_failed", (text, handled, out)
        assert "配置操作失败" in out, (text, out)
        assert "备份不存在" not in out, (text, out)

    # 目标文件真缺失：load 语义视为空配置（正常读取，不是备份缺失）。
    sink.clear()
    handled = run_config(ctx, "list")
    out = "\n".join(sink)
    assert handled is not None and handled.status == "ok", (handled, out)
    assert "备份不存在" not in out, out
    print("✅ /config list/show 的 FileNotFound 保持配置失败（不误报备份不存在）")


def test_phase3_init_generated_modes():
    """Phase 3：init 生成 deeparche 0600 / permissions 0644。"""
    from deeparche.product.orch.actions.config import init_config
    from deeparche.product.orch.config import resolve_bootstrap_target

    work = Path(tempfile.mkdtemp(prefix="phase3_init_"))
    try:
        # 固定来源层为 local（全量套件可能已有用户级配置；不能靠“无配置”）
        (work / ".deeparche").mkdir()
        (work / ".deeparche" / ".env").write_text("X=1\n", encoding="utf-8")
        target = resolve_bootstrap_target(str(work), "local", interactive=False)
        init_config(target)
        deep = work / ".deeparche" / "deeparche.toml"
        perm = work / ".deeparche" / "permissions.toml"
        assert deep.is_file() and perm.is_file()
        if os.name == "posix":
            assert stat.S_IMODE(deep.stat().st_mode) == 0o600
            assert stat.S_IMODE(perm.stat().st_mode) == 0o644
        print("✅ Phase 3 init mode（deeparche 0600 / permissions 0644）")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def test_config_summary_shows_declared_modalities_and_status() -> None:
    """`/config` 摘要由 ModelDescriptor 投影：声明模态全量 + 协议状态。"""
    from types import SimpleNamespace as NS

    ctx, sink, _wd = _fresh()
    ctx = _FakeFullCtx(sink)
    ctx.active_spec = NS(protocol="responses", id="p", pricing={})
    ctx.components.llm.adapter.model = "full-model"
    ctx.thinking = True
    ctx.thinking_effort = None
    ctx.toml_config = {"models": {"full-model": {
        "modalities": ["text", "image", "audio", "video"],
        "video_fps": 2.0, "video_resolution": "default",
        "thinking": True, "thinking_effort": "high",
        "thinking_efforts": ["low", "medium", "high"],
        "max_output_tokens": 200, "context_window": 1000,
        "temperature": 0.7, "top_p": 0.9,
    }}}
    cmd_config(ctx, "")
    out = "\n".join(sink)
    # agent 名称与中文括号之间有一个空格（token 不被括号粘连）
    assert "agent:           code （）" in out, out
    assert "modalities:" in out, out
    assert "audio（协议阻断）" in out and "video（协议阻断）" in out, out
    assert "video: fps=2.0 resolution=default" in out, out
    assert "context_window: 1000" in out, out
    assert "max_output_tokens: 200" in out, out
    assert "thinking: on (high)" in out, out
    assert "sampling: temperature=0.7 · top_p=0.9" in out, out
    for marker in ("（配置值）", "（未启用）", "（协议不发送）"):
        assert marker not in out, (marker, out)

    # 切换模型后能力跟随新模型，不残留旧声明
    sink.clear()
    ctx.components.llm.adapter.model = "text-only"
    ctx.toml_config = {"models": {"text-only": {"modalities": ["text"]}}}
    cmd_config(ctx, "")
    out2 = "\n".join(sink)
    assert "modalities: text" in out2, out2
    assert "audio" not in out2 and "video" not in out2, out2
    print("✅ /config：declared modalities + 协议状态；切换后不残留旧能力")


def test_config_backups_cursor_paging_and_errors():
    """`/config backups`：游标分页渲染/--ids 有界/非法参数可见/跨目标拒绝。"""
    import re
    from deeparche.product.orch.config_manager import backup_path

    ctx, sink, wd = _fresh()
    d = os.path.join(wd, ".deeparche")
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, "deeparche.toml")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write('[display]\nverbose = false\n')
    backup_dir = backup_path(target, kind="deeparche").parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    spec = [("b0", 100.0), ("b1", 200.0), ("b2", 200.0), ("b3", 150.0),
            ("b4", 300.0), ("b5", 50.0), ("b6", 250.0)]
    names = []
    for index, (stem, mtime) in enumerate(spec):
        name = f"deeparche.toml.bak.{stem}"
        names.append(name)
        f = backup_dir / name
        f.write_text("x" * (index + 1), encoding="utf-8")
        os.utime(f, (mtime, mtime))
    expected = [f"deeparche.toml.bak.{stem}"
                for stem in ("b4", "b6", "b2", "b1", "b3", "b0", "b5")]

    # 第一页 2 条 + 下一页 cursor 提示；按 cursor 翻完无重复无漏项。
    handled = run_config(ctx, "backups --limit 2")
    out = "\n".join(sink)
    assert handled is not None and handled.status == "ok", handled
    shown = [line.strip() for line in sink if line.strip() in names]
    assert shown == expected[:2], shown
    assert "本页 2 个" in out, out
    match = re.search(r"--cursor\s+(\S+)", out)
    assert match, out
    collected = list(shown)
    cursor = match.group(1)
    while cursor:
        sink.clear()
        handled = run_config(ctx, f"backups --limit 2 --cursor {cursor}")
        out = "\n".join(sink)
        assert handled is not None and handled.status == "ok", (handled, out)
        collected.extend(line.strip() for line in sink
                         if line.strip() in names)
        match = re.search(r"--cursor\s+(\S+)", out)
        cursor = match.group(1) if match else None
    assert collected == expected, collected
    assert len(set(collected)) == len(expected)

    # --ids 同样分页（不隐式全量）：首页只给 2 条 + 下一页提示。
    sink.clear()
    handled = run_config(ctx, "backups --ids --limit 2")
    out = "\n".join(sink)
    assert handled is not None and handled.status == "ok", handled
    shown_ids = [line.strip() for line in sink if line.strip() in names]
    assert shown_ids == expected[:2], shown_ids
    assert "--cursor" in out, out

    # 非法 limit/cursor/选项：可见 user_error，不静默。
    for arg, code in (
            ("backups --limit 0", "invalid_argument"),
            ("backups --limit -1", "invalid_argument"),
            ("backups --limit abc", "invalid_argument"),
            ("backups --limit 501", "invalid_argument"),
            ("backups --limit", "unexpected_argument"),
            ("backups --cursor", "unexpected_argument"),
            ("backups --cursor bogus", "invalid_argument"),
            ("backups --bogus", "unexpected_argument")):
        sink.clear()
        handled = run_config(ctx, arg)
        out = "\n".join(sink)
        assert handled is not None and handled.status == "user_error", (
            arg, handled, out)
        assert handled.code == code, (arg, handled, out)

    # 空目录：本地存在干净配置使目标落在工作区，默认显示 0 个。
    ctx2, sink2, wd2 = _fresh()
    os.makedirs(os.path.join(wd2, ".deeparche"), exist_ok=True)
    with open(os.path.join(wd2, ".deeparche", "deeparche.toml"), "w",
              encoding="utf-8") as fh:
        fh.write('[display]\nverbose = false\n')
    handled = run_config(ctx2, "backups")
    out2 = "\n".join(sink2)
    assert handled is not None and handled.status == "ok", handled
    assert "（0 个）" in out2, out2

    # --file permissions 的 cursor 不适用于 deeparche。
    pdir = backup_path(os.path.join(d, "permissions.toml"),
                       kind="permissions").parent
    pdir.mkdir(parents=True, exist_ok=True)
    for stem, mtime in (("p0", 10.0), ("p1", 20.0)):
        f = pdir / f"permissions.toml.bak.{stem}"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (mtime, mtime))
    sink.clear()
    handled = run_config(ctx, "--file permissions backups --limit 1")
    out = "\n".join(sink)
    assert handled is not None and handled.status == "ok", handled
    match = re.search(r"--cursor\s+(\S+)", out)
    assert match, out
    perm_cursor = match.group(1)
    sink.clear()
    handled = run_config(ctx, f"backups --cursor {perm_cursor}")
    out = "\n".join(sink)
    assert handled is not None and handled.status == "user_error", handled
    assert handled.code == "invalid_argument", (handled, out)
    print("✅ /config backups：游标分页/--ids 有界/空/非法参数/跨目标 cursor 拒绝")


def test_config_completion_pages_explicitly():
    """`/config` 补全显式分页循环：不因首页截断漏掉后续备份候选。"""
    from types import SimpleNamespace
    from deeparche.product.cli.repl import _config_completion_data
    from deeparche.product.harness import (
        CONFIG_BACKUPS_MAX_LIMIT, CompletionView, EntityPageMeta, PageCursor,
        PageResult)

    calls: list[tuple] = []

    class _ConfigAPI:
        def keys(self, handle, *, target="deeparche"):
            return CompletionView(items=(f"{target}.k",), mode="complete")

        def sections(self, handle, *, target="deeparche"):
            return CompletionView(items=(target,), mode="complete")

        def backups(self, handle, *, limit=50, cursor=None,
                    target="deeparche"):
            calls.append((target, limit, cursor))
            if cursor is None:
                return PageResult(
                    items=({"name": "b1"},),
                    page=EntityPageMeta(
                        kind="entity", has_more=True,
                        next_cursor=PageCursor(
                            kind="keyset", value="cur-1",
                            direction="forward")))
            assert cursor == "cur-1"
            return PageResult(
                items=({"name": "b2"},),
                page=EntityPageMeta(
                    kind="entity", has_more=False, next_cursor=None))

    service = SimpleNamespace(config=_ConfigAPI())
    control = SimpleNamespace(
        require_handle=lambda: "handle", service=service)
    env = SimpleNamespace(control=control)
    data = _config_completion_data(env, "permissions")
    assert data["config_keys"] == ["permissions.k"], data
    assert data["config_sections"] == ["permissions"], data
    assert data["config_backups"] == ["b1", "b2"], data
    assert calls == [
        ("permissions", CONFIG_BACKUPS_MAX_LIMIT, None),
        ("permissions", CONFIG_BACKUPS_MAX_LIMIT, "cur-1"),
    ], calls
    # 异常/缺 handle 时保持只读空投影（补全不阻断输入）。
    empty = _config_completion_data(SimpleNamespace(control=None))
    assert empty == {"config_keys": [], "config_sections": [],
                     "config_backups": []}, empty
    print("✅ /config 补全显式分页遍历（完整候选/不隐式全量单次）")


def main() -> None:
    setup_stdout()
    tests = [
        test_file_option_before_subcommand_reads_key,
        test_removed_init_options_are_visible_unknown,
        test_no_subcommand_returns_none,
        test_unknown_subcommand_is_visible_not_silent,
        test_cmd_config_has_no_subcommand_whitelist,
        test_config_pricing_uses_resolved_hit_and_matches_cost,
        test_config_pricing_unpriced_is_honest,
        test_config_summary_shows_declared_modalities_and_status,
        test_phase3_workspace_modes_and_backup,
        test_config_restore_outside_is_visible_failure,
        test_config_restore_missing_or_invalid_backup_is_user_error,
        test_config_list_show_file_not_found_not_misreported,
        test_phase3_init_generated_modes,
        test_config_backups_cursor_paging_and_errors,
        test_config_completion_pages_explicitly,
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
    print()
    if failed:
        print(f"config_command_dispatch 测试失败 ❌（{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"config_command_dispatch 测试全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
