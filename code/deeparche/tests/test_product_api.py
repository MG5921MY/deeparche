"""产品服务面测试（B3 2026-09-12——ProductRuntime：多前端稳定面）。

覆盖：
- 装配 + 回合（假 adapter 注入——不触网）+ 成本 sink 自动记账
- 流式事件（stream → DisplayEvent）
- 命令面：execute_command（/max-turns 生效 + 未命中返回 False）+ sessions()
- 落盘 + 续接（session_id）
"""

import contextlib
import os
import sys
import tempfile
import threading
import time
import warnings
from pathlib import Path
from typing import Any

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.core.types import Usage  # noqa: E402
from deeparche.llm.pricing import ModelPricing, PricingSnapshot  # noqa: E402
from deeparche.product.orch.cost_view import (  # noqa: E402
    build_step_cost_view)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
from deeparche.tests.support.context_fixture import prompt_spec_dict  # noqa: E402
import deeparche.orch.providers as _providers_mod  # noqa: E402  # R1 打桩点（LLM 构造单源）

_TOML = """\
[approval]
tool_confirmation = true

# Wave2：本套件验证服务面行为，不测 git 快照；显式关闭快照避免每个
# ProductRuntime 构造都做 baseline 子进程。真实 snapshot 语义由
# test_revert / test_commands_side_effects / test_checkpoint_perf 保留。
[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${FAKE_KEY}"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"
"""


class FakeAdapter:
    """假协议适配器（chat_stream 归一化事件 dict——LLMClient 契约）。"""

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

    def __init__(self):
        self.calls = 0

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        self.calls += 1
        from deeparche.core.types import Usage
        if self.calls == 1:
            yield {"type": "tool_call_done", "tool_call": {
                "id": "tc1", "name": "shell_execute",
                "arguments": '{"command": "echo runtime-test"}'}}
            yield {"type": "done",
                   "usage": Usage(input_tokens=5, output_tokens=1)}
        else:
            yield {"type": "text", "delta": "运行时回答完成。"}
            yield {"type": "done",
                   "usage": Usage(input_tokens=5, output_tokens=2)}


def _make_workdir() -> Path:
    work = Path(tempfile.mkdtemp(prefix="prodapi_"))
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    return work


@contextlib.contextmanager
def _isolated_user_config():
    """隔离用户级配置（单源：`_test_bootstrap.scoped_user_config`）。

    前缀保留仅为诊断（临时目录名可看出是哪个套件）；清理策略（Windows
    占用重试 + 可见告警）单源在 `_test_bootstrap`。
    """
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="prodapi_home_"):
        yield


def test_product_runtime_persistent_tools_present():
    """U2 2026-09-16：服务面 persistent 工具族（与 CLI 同源注册面单源）。

    背景：此前 persistent 仅在 CLI 的 app 注册段单独注册——服务面
    ProductRuntime 缺失整族工具（审计 U2 定位）。现收归
    register_product_tools（persistent_context_getter 注入）。
    """
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            names = [t.name for t in rt.master_tools.list_all()]
            for expected in ("persistent_list", "persistent_add",
                             "persistent_remove"):
                assert expected in names, f"服务面缺 {expected}（U2 单源注册）"
            # 延迟绑定有效性：context 已装配 → persistent_list 可真实执行
            out = rt.master_tools.execute("persistent_list", {})
            assert isinstance(out, str) and out, "persistent_list 应可执行"
            rt.close()
        print("✅ 服务面 persistent 工具族（U2 注册面单源 + 延迟绑定可执行）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_approval_audit_callpoint_single_source():
    """U3 2026-09-16：审批决策落盘唯一入口（防回潮守卫——源码扫描）。

    product 面**禁止**直接调用 log_audit（单点定义处 product/orch/
    approval.py 除外）——决策审计须经 audited_decision（截断/容错策略
    单点，新增审批面不得绕行）。
    """
    import re as _re

    root = Path(code_dir) / "deeparche" / "product"
    offenders: list = []
    for p in sorted(root.rglob("*.py")):
        if p.parent.name == "orch" and p.name == "approval.py":
            continue  # 单点定义处
        for i, line in enumerate(
                p.read_text(encoding="utf-8").splitlines(), 1):
            s = line.strip()
            if s.startswith("#") or "import" in s:
                continue
            if _re.search(r"(?<![\w.])log_audit\s*\(", s):
                offenders.append(f"{p.relative_to(root)}:{i}: {s[:90]}")
    assert not offenders, (
        "审批决策审计须经 audited_decision 单点（U3）——违规调用:\n"
        + "\n".join(offenders))
    print("✅ 审批审计调用点单源（product 面无直接 log_audit——防回潮）")


def test_resume_attaches_journal_save_and_full_fork():
    """P1-6/P1-7：resume 后 journal 可写；/name /checkpoint 落盘；/fork 全量复制。"""
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import Part, Turn
    from deeparche.orch.resume import rebuild_core
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.actions.session import (
        cmd_name, cmd_sessions_fork,
    )
    from deeparche.product.orch.session_store import make_session_store

    root = Path(tempfile.mkdtemp(prefix="resume_journal_")) / "sessions"
    sid = "resumej"
    store = make_session_store(root)
    ctx0 = ContextManager("SYS")
    journal = store.open_journal(sid)
    ctx0.attach_event_journal(journal)
    ctx0.ensure_epoch("SYS", [])
    for i in range(4):
        ctx0.add_user(f"u{i}")
        ctx0.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text=f"a{i}")]))
    ledger = ctx0.export_usage()
    ctx0.flush_event_journal()
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint={"usage_ledger": ledger},
        message_count=8, count_is_estimate=False)

    loaded = store.recover_window(sid)
    assert loaded is not None
    loop = AgentLoop(None, ContextManager("SYS"), ToolRegistry())
    context, loop = rebuild_core(
        loaded, loaded["transcript"], 0, loop=loop, tools=ToolRegistry(),
        require_spec=True, owner_id="test-root-owner", session_store=store)
    # P1-6：resume 后 Context 挂同一 session 的可写 journal。
    _journal = context.event_journal
    assert _journal is not None and _journal.session_id == sid
    assert getattr(_journal, "_read_only", True) is False
    context.add_user("after-resume")
    context.flush_event_journal()

    class _Snapshot:
        def checkpoint(self, label):
            return "a" * 40

    components = SimpleNamespace(
        loop=loop, context=context, compaction=None,
        checkpoint=_Snapshot())
    cmdctx = CommandContext(
        loop=loop, context=context,
        session=SimpleNamespace(
            system_message=loaded["system_prompt"],
            checkpoint=dict(loaded.get("checkpoint") or {})),
        components=components, master_tools=ToolRegistry(),
        tools=loop.tools, cost_tracker=None, session_mgr=store,
        writer_owner="test-root-owner",
        work_dir=str(Path(root).parent), current_session_id=sid,
        messages_log=[], emit=lambda text, level="info": None)

    # /name 与 /checkpoint 不再 warning 后成功：索引必须落盘。
    cmd_name(cmdctx, "resumed-name")
    meta = next(m for m in store.list_sessions() if m.session_id == sid)
    assert meta.name == "resumed-name", meta
    from deeparche.product.orch.actions.session import cmd_checkpoint
    cmd_checkpoint(cmdctx, "cp-resume")
    loaded2 = store.load_window(sid)
    points = (loaded2.get("checkpoint") or {}).get("points") or []
    assert [p.get("label") for p in points] == ["cp-resume"], points

    # P1-7：/fork 复制完整 journal（非当前窗口）。
    full_before = list(context.event_journal.iter_events())
    cmd_sessions_fork(cmdctx, [])
    new_sid = cmdctx.current_session_id
    assert new_sid and new_sid != sid
    _forked_journal = store.open_journal(new_sid, read_only=True)
    try:
        forked = list(_forked_journal.iter_events())
    finally:
        _forked_journal.close()
    assert [e["event_id"] for e in forked] == [
        e["event_id"] for e in full_before]
    new_journal = cmdctx.context.event_journal
    assert new_journal is not None and new_journal.session_id == new_sid
    new_journal.close()
    _scope = getattr(cmdctx, "scope", None)
    if _scope is not None:
        _scope.close()
    print("✅ resume attach journal；/name /checkpoint 落盘；"
          "/sessions fork 全量 journal")


def test_startup_pending_materializes_on_first_command():
    """2026-12-05：启动 pending 不落盘；首命令 materialize；/new pending；resume 保持。"""
    from deeparche.orch.session_lock import lock_path
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir

    work = Path(tempfile.mkdtemp(prefix="startup_pending_"))
    write_config(
        work, "deeparche.toml",
        _TOML.replace('models = ["fake-model"]',
                      'models = ["fake-model", "other-model"]'),
        encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                sid = rt.session_id
                sdir = sessions_dir(work)
                assert rt.context.event_journal is None, \
                    "启动 pending 不得创建 journal"
                assert rt.command_context().pending_session is True
                assert not (sdir / sid).exists(), "启动无输入不得落盘会话目录"
                assert not lock_path(sdir, sid).exists(), \
                    "启动无输入不得创建写租约"
                assert rt.session_mgr.list_sessions() == []

                # 第一次非生命周期命令（/config）→ 产品层 materialize。
                assert rt._execute_command_internal("/config") is True
                journal = rt.context.event_journal
                assert journal is not None and journal.session_id == sid
                assert (sdir / sid / "session.meta.json").is_file()
                assert (sdir / sid / "session.db").is_file()
                assert rt.command_context().pending_session is False

                # 只读命令（/help）按“任何命令输入”语义同样已物化。
                assert rt._execute_command_internal("/help") is True
                assert rt.context.event_journal is journal
                assert rt.session_id == sid

                # 首轮前（尚无 run_turn）切换 provider/model；save 必须成功。
                assert rt._execute_command_internal("/provider fake") is True
                assert rt._execute_command_internal("/model other-model") is True
                assert rt._active_provider == "fake"
                assert rt._active_model == "other-model"

                loaded = rt.session_mgr.load_window(sid)
                assert loaded is not None, "首轮前命令应落盘索引"
                try:
                    cp = loaded.get("checkpoint") or {}
                    assert cp.get("provider") == "fake", cp
                    assert cp.get("model") == "other-model", cp
                finally:
                    loaded["event_archive"].close()

                # /new：新 pending——不建 journal/目录/lock，旧 journal 关闭。
                assert rt._execute_command_internal("/new") is True
                new_sid = rt.session_id
                assert new_sid != sid
                assert getattr(journal, "_closed", False) is True
                assert rt.context.event_journal is None
                assert rt.command_context().pending_session is True
                assert not (sdir / new_sid).exists(), \
                    "/new 无输入不得落盘"
                assert not lock_path(sdir, new_sid).exists()
                assert {s.session_id
                        for s in rt.session_mgr.list_sessions()} == {sid}

                # /new 后第一条命令物化新会话（命令输入语义）。
                assert rt._execute_command_internal("/help") is True
                assert rt.context.event_journal is not None
                assert rt.context.event_journal.session_id == new_sid
                assert (sdir / new_sid / "session.meta.json").is_file()
                assert (sdir / new_sid / "session.db").is_file()
            finally:
                rt.close()

            # 重启恢复：有 journal、非 pending；临时装配不产生空会话。
            rt2 = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                session_id=sid, sandbox_mode="passthrough",
                load_env=False, restore_product_state=True)
            try:
                assert rt2.session_id == sid
                assert rt2._provider == "fake", rt2._provider
                assert rt2._model == "other-model", rt2._model
                assert rt2.context.event_journal is not None
                assert rt2.context.event_journal.session_id == sid
                assert rt2.command_context().pending_session is False
                assert {s.session_id
                        for s in rt2.session_mgr.list_sessions()} \
                    == {sid, new_sid}, "resume 不得为临时装配留下空会话"
            finally:
                rt2.close()
        print("✅ 启动 pending：无输入不落盘；首命令 materialize；resume 保持")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_pending_first_turn_materializes_through_run_turn():
    """2026-12-05：启动 pending 的第一次对话由 run_turn 通用 ensure 落盘。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                sid = rt.session_id
                sdir = sessions_dir(work)
                assert rt.context.event_journal is None
                result = rt.run("执行一个命令",
                                on_approval=lambda info: "approve")
                assert result.final_content
                assert rt.context.event_journal is not None
                assert rt.context.event_journal.session_id == sid
                loaded = rt.session_mgr.load_window(sid)
                assert loaded is not None, "首轮对话必须落盘索引"
                loaded["event_archive"].close()
                assert (sdir / sid / "session.meta.json").is_file()
                assert (sdir / sid / "session.db").is_file()
                assert not (sdir / sid / "events.jsonl").exists(), \
                    "产品默认 SQLite：不得再写旧 File 事件日志"
            finally:
                rt.close()
        print("✅ pending 首轮对话：run_turn 通用 ensure 落盘")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_session_config_snapshot_first_save():
    """PLAN-000418 T1：首次保存写 provider/model/agent；thinking 仅显式。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                sid = rt.session_id
                sdir = sessions_dir(work)
                assert not (sdir / sid).exists(), "无输入新会话不得落盘"
                cp = rt.session.checkpoint
                assert cp.get("agent") == "code", cp
                assert "provider" not in cp and "model" not in cp, \
                    f"provider/model 只能在首次保存写入: {cp}"
                assert "thinking_effort" not in cp, \
                    f"初始快照不得写模型默认 thinking_effort: {cp}"
                # 结构类型：helper 不得覆盖 agent_type
                cp["agent_type"] = "subagent"

                rt.run("执行一个命令", on_approval=lambda info: "approve")
                loaded = rt.session_mgr.load_window(sid)
                assert loaded is not None
                saved = loaded.get("checkpoint") or {}
                assert saved.get("provider") == "fake", saved
                assert saved.get("model") == "fake-model", saved
                assert saved.get("agent") == "code", saved
                assert "thinking_effort" not in saved, \
                    f"首次保存不得写默认档位: {saved}"
                assert saved.get("agent_type") == "subagent", \
                    f"快照 helper 不得覆盖 agent_type: {saved}"
                for _derived in ("max_output_tokens", "context_window",
                                 "active_spec", "model_ref", "api_key",
                                 "base_url", "system_spec"):
                    assert _derived not in saved, \
                        f"派生/运行时字段不得进入 active 快照: {_derived}"

                # /thinking 是显式选择 → 写入 checkpoint 并落盘。
                assert rt._execute_command_internal("/thinking high") is True
                loaded = rt.session_mgr.load_window(sid)
                assert (loaded.get("checkpoint") or {}).get(
                    "thinking_effort") == "high"
            finally:
                rt.close()
        print("✅ 首次保存配置快照（provider/model/agent）；thinking 仅显式；"
              "agent_type 不被覆盖")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_pending_first_command_snapshots_active_config():
    """PLAN-000418 T1：首条命令 materialize 时也写 active 配置快照。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                sid = rt.session_id
                sdir = sessions_dir(work)
                assert not (sdir / sid).exists()
                assert rt._execute_command_internal("/config") is True
                loaded = rt.session_mgr.load_window(sid)
                assert loaded is not None
                saved = loaded.get("checkpoint") or {}
                assert saved.get("provider") == "fake", saved
                assert saved.get("model") == "fake-model", saved
                assert saved.get("agent") == "code", saved
                assert "thinking_effort" not in saved, saved
            finally:
                rt.close()
        print("✅ 首条命令物化：active 配置快照进入 checkpoint")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_pending_cd_drops_empty_session_without_disk():
    """2026-12-05：/cd 切工作区 = 新 pending；旧 pending 与目标空会话都不落盘。"""
    from deeparche.orch.session_lock import lock_path
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.workspaces import add_workspace

    work = _make_workdir()
    target = Path(tempfile.mkdtemp(prefix="prodapi_target_"))
    write_config(target, "deeparche.toml", _TOML, encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            add_workspace(str(target))
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                old_sid = rt.session_id
                old_dir = sessions_dir(work)
                assert rt.context.event_journal is None
                assert not (old_dir / old_sid).exists()

                assert rt._execute_command_internal(
                    f"/cd {target}") is True
                new_sid = rt.session_id
                assert new_sid != old_sid
                assert os.path.realpath(rt.work_dir) == \
                    os.path.realpath(str(target))
                assert rt.context.event_journal is None, \
                    "/cd 新会话必须是 pending"
                assert rt.command_context().pending_session is True
                target_dir = sessions_dir(rt.work_dir)
                assert not (target_dir / new_sid).exists(), \
                    "/cd 无输入不得落盘目标会话"
                assert not lock_path(target_dir, new_sid).exists()
                assert rt.session_mgr.list_sessions() == []
                assert not (old_dir / old_sid).exists(), \
                    "/cd 不得把旧 pending 空会话落盘"

                # 切到目标后的第一条命令物化目标会话。
                assert rt._execute_command_internal("/help") is True
                assert rt.context.event_journal is not None
                assert rt.context.event_journal.session_id == new_sid
                assert (target_dir / new_sid / "session.meta.json").is_file()
                assert (target_dir / new_sid / "session.db").is_file()
            finally:
                rt.close()
        print("✅ /cd pending：旧空会话与目标空会话均不落盘；首命令物化")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_command_audit_context_rebind_and_lease_failure():
    """F3b：命令审计不静默吞 lease；重装配后换新 ctx；重建失败不写旧 journal。"""
    from types import SimpleNamespace

    from deeparche.core.command_grammar import CommandResult
    from deeparche.core.tools import CommandDef
    from deeparche.orch.session_lock import SessionLeaseLost
    from deeparche.product.orch.command_audit import run_command

    class _Sink:
        def __init__(self) -> None:
            self.rows: list[tuple[str, dict, Any]] = []

        def append_control(self, kind, payload, *, critical=None):
            self.rows.append((kind, dict(payload), critical))

    class _Lost:
        def __init__(self) -> None:
            self.rows: list[tuple[str, dict, Any]] = []

        def append_control(self, kind, payload, *, critical=None):
            self.rows.append((kind, dict(payload), critical))
            raise SessionLeaseLost("多 writer 租约冲突")

    def _spec():
        return CommandDef("/probe", "probe",
                          lambda ctx, arg: CommandResult.ok_result())

    def _ctx(sink):
        return SimpleNamespace(
            context=sink, emit=lambda text, level="info": None,
            last_command_result=None, parsed_args=None,
            command_name="", command_arg="")

    # 1) 重装配换 session：旧 ctx 的 journal 不写；input/output 成对落新 ctx。
    old_sink, new_sink = _Lost(), _Sink()
    old_ctx = _ctx(old_sink)
    new_ctx = _ctx(new_sink)
    old_ctx._resolve_command_context = lambda: new_ctx
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = run_command(old_ctx, _spec(), "x y")
    assert result.ok is True
    assert not caught, [str(w.message) for w in caught]
    assert old_ctx.context is old_sink, "不得原地改写旧 CommandContext"
    assert old_sink.rows == [], "重装配后不得再写旧 journal"
    assert [row[1]["direction"] for row in new_sink.rows] == [
        "input", "output"], new_sink.rows
    assert new_sink.rows[0][1]["call_id"] == new_sink.rows[1][1]["call_id"]
    assert all(row[2] is True for row in new_sink.rows), "审计必须 critical"

    # 2) 无法安全重建：不写旧 journal，但失败必须可见（不冒充审计成功）。
    sink = _Sink()
    ctx = _ctx(sink)

    def _boom():
        raise RuntimeError("cannot rebuild command context")

    ctx._resolve_command_context = _boom
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = run_command(ctx, _spec(), "")
    assert result.ok is True
    assert sink.rows == [], "重建失败不得退回旧 journal"
    assert any("命令审计上下文重绑失败" in str(w.message) for w in caught), (
        [str(w.message) for w in caught])

    # 3) 无重绑钩子时 SessionLeaseLost 仍可见（多 writer 不被静默吞掉）。
    ctx = _ctx(_Lost())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        run_command(ctx, _spec(), "")
    assert any("命令审计事件落盘失败" in str(w.message)
               and "租约" in str(w.message) for w in caught), (
        [str(w.message) for w in caught])
    print("✅ 命令审计：rebind 新 ctx 成对写；重建失败不写旧；lease 冲突可见")


def test_title_lease_lost_is_best_effort():
    """F3a：title 旧写者 lease 失效静默跳过；非 lease 异常仍 warning。"""
    from deeparche.orch.session_lock import SessionLeaseLost
    from deeparche.product.orch.model_calls import SystemModelCallService

    class _TitleAdapter:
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

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            yield {"type": "text", "delta": '{"title": "新标题"}'}
            yield {"type": "done", "usage": None, "finish_reason": "stop"}

    class _LeaseCtx:
        def append_request_intent(self, *args, **kwargs):
            return {"call_id": "req-lease"}

        def append_model_result(self, **kwargs):
            raise SessionLeaseLost("会话写租约已失效")

    class _RequestLeaseCtx:
        def append_request_intent(self, *args, **kwargs):
            raise SessionLeaseLost("会话写租约已失效")

        def append_model_result(self, **kwargs):        # pragma: no cover
            raise AssertionError("request intent 失败后不得继续写结果")

    class _BoomCtx:
        def append_request_intent(self, *args, **kwargs):
            return {"call_id": "req-boom"}

        def append_model_result(self, **kwargs):
            raise ValueError("boom")

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: _TitleAdapter()
    os.environ["FAKE_KEY"] = "k"
    try:
        with _isolated_user_config():
            def _service(event_context):
                return SystemModelCallService(
                    str(work), include_user=False,
                    fallback_provider="fake", fallback_model="fake-model",
                    event_context=event_context)

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                res = _service(_LeaseCtx()).invoke_detailed(
                    "title", first_user_message="hi",
                    assistant_summary="yo")
            assert res.value == "" and res.ok is False
            assert res.fallback_used is True
            assert not caught, [str(w.message) for w in caught]

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                res = _service(_RequestLeaseCtx()).invoke_detailed(
                    "title", first_user_message="hi",
                    assistant_summary="yo")
            assert res.value == "" and res.fallback_used is True
            assert not caught, [str(w.message) for w in caught]

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                res = _service(_BoomCtx()).invoke_detailed(
                    "title", first_user_message="hi",
                    assistant_summary="yo")
            assert res.ok is True and res.value == {"title": "新标题"}
            assert any("结果事件落盘失败" in str(w.message) for w in caught), (
                [str(w.message) for w in caught])
        print("✅ title 旧写者 lease 失效静默跳过；非 lease 异常仍可见")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_session_journal_helper_contract():
    """ensure helper：幂等、会话切换、无 sessions_dir、attach 失败恢复、save fail-visible。"""
    from types import SimpleNamespace

    from deeparche.core.context import ContextManager
    from deeparche.orch.session import FileSessionStore
    from deeparche.orch.session_journal import ensure_session_journal
    from deeparche.product.orch.actions.base import CommandContext, save_session

    root = Path(tempfile.mkdtemp(prefix="journal_helper_")) / "sessions"
    store = FileSessionStore(root)

    # 无 sessions_dir：不伪造 journal。
    ctx = ContextManager("SYS")
    assert ensure_session_journal(ctx, SimpleNamespace(), "s1") is None
    assert ctx.event_journal is None

    # 同 Context 同 session：幂等返回同一实例。
    j1 = ensure_session_journal(ctx, store, "s1", owner_id="test-root-owner")
    assert j1 is not None and ctx.event_journal is j1
    assert ensure_session_journal(
        ctx, store, "s1", owner_id="test-root-owner") is j1

    # 不同 session：新 journal attach；旧 journal 关闭（同一 Context 切换）。
    j2 = ensure_session_journal(ctx, store, "s2", owner_id="test-root-owner")
    assert j2 is not None and j2.session_id == "s2"
    assert ctx.event_journal is j2
    assert getattr(j1, "_closed", False) is True
    j2.close()

    # attach 新 journal 失败：关闭新建、恢复旧 journal，不返回半构造状态。
    ctx2 = ContextManager("SYS")
    old = ensure_session_journal(ctx2, store, "s3", owner_id="test-root-owner")
    assert old is not None
    orig_attach = ctx2.attach_event_journal

    def _fail_new(journal, *, sync=True):
        if journal is not old:
            raise RuntimeError("attach boom")
        return orig_attach(journal, sync=sync)

    ctx2.attach_event_journal = _fail_new
    try:
        ensure_session_journal(ctx2, store, "s4", owner_id="test-root-owner")
    except RuntimeError as exc:
        assert "attach boom" in str(exc)
    else:
        raise AssertionError("attach 失败必须抛出")
    assert ctx2.event_journal is old, "attach 失败必须恢复旧 journal"
    assert getattr(old, "_closed", False) is False
    old.close()

    # save_session 无 journal 仍 fail-visible（不是 warning 后成功）。
    ctx3 = ContextManager("SYS")
    cmdctx = CommandContext(
        context=ctx3, session=SimpleNamespace(
            system_message="SYS", checkpoint={}),
        session_mgr=store, current_session_id="nojournal",
        messages_log=[])
    try:
        save_session(cmdctx)
    except RuntimeError as exc:
        assert "EventJournal" in str(exc), exc
    else:
        raise AssertionError("无 journal 的 save_session 必须 RuntimeError")
    print("✅ journal helper：幂等/切换/无 sessions_dir/失败恢复/save 失败可见")


def test_private_coupling_guard():
    """R5 2026-09-16：product 内跨模块私有耦合守卫（防回潮）。

    禁止（product 源码扫描）：
    - 直改 SkillManager 私有目录属性（`._directories`）——改走公共
      `add_directory` / `remove_directories`；
    - 旧私有名 `_load_global_hooks` / `_make_mcp_manager`（已公开化为
      load_global_hooks / make_mcp_manager——出现即回潮）。
    """
    import re as _re

    root = Path(code_dir) / "deeparche" / "product"
    offenders: list = []
    for p in sorted(root.rglob("*.py")):
        text = p.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            s = line.strip()
            if s.startswith("#"):
                continue
            if _re.search(r"\._directories\b", s):
                offenders.append(f"{p.relative_to(root)}:{i}: {s[:90]}")
            for stale in ("_load_global_hooks", "_make_mcp_manager"):
                if stale in s:
                    offenders.append(f"{p.relative_to(root)}:{i}: {s[:90]}")
    assert not offenders, (
        "product 私有耦合回潮（R5 守卫）:\n" + "\n".join(offenders))
    print("✅ product 私有耦合守卫（目录属性/旧私有名——R5 防回潮）")


def test_product_runtime_roundtrip():
    """回合 + 命令 + 成本 + 流式 + 落盘/续接（全链）。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            # 2026-09-14 修复回归：服务面提示词基座与 CLI 同源（此前缺
            # FRAMEWORK_PROMPT / TOOLS_DESCRIPTION / 默认预设 → system 显著薄）
            _sys = rt.session.system_message
            assert "## 工具使用指引" in _sys, "服务面 system 应含工具描述基座"
            assert ("专业的编程助手" in _sys or "面向真实工程交付的编程 Agent" in _sys), \
                "服务面 system 应含框架倾向"
            assert rt.assembly.default_preset.name == "code", \
                rt.assembly.default_preset.name
            # 2026-09-14 修复回归：服务面子代理收口接线（装配结果 → 会话
            # 运行时；此前不传 subagent_mgr → 回合收口/close 空操作）
            assert rt._subagent_mgr is not None, "服务面应持有子代理管理器"
            assert rt._ensure_runtime().subagent_mgr is rt._subagent_mgr, \
                "新建会话运行时应接线子代理管理器"
            # 命令面：命中生效 / 未命中 False / 反馈回调
            emitted = []
            assert rt._execute_command_internal(
                "/max-turns 7", emit=lambda t, lv="info": emitted.append(t))
            assert rt.loop.max_turns == 7, "/max-turns 应作用到 loop"
            assert emitted, "命令应产生反馈"
            assert rt._execute_command_internal("/不存在") is False
            assert isinstance(rt.sessions(), list)

            # 回合（审批 allow → shell 执行；两调用回合）
            result = rt.run("执行一个命令", on_approval=lambda info: "approve")
            assert result.final_content, "应有最终正文"
            assert rt.session_id and rt.messages_log, "会话应建立"
            assert rt.cost_tracker.total.input_tokens > 0, "sink 应自动记账"
            assert isinstance(rt.cost_summary(), str)
            assert result.usage is not None, "TurnResult.usage 必须投影"
            assert result.cost is not None, "TurnResult.cost 必须投影"
            assert rt.cost_report().schema == 1

            # 流式
            events = list(rt.stream("继续"))
            assert any(getattr(e, "type", "") == "done" for e in events), \
                f"stream 应含 done: {[getattr(e,'type','') for e in events]}"

            sid = rt.session_id
            rt.close()

            # 续接
            rt2 = ProductRuntime(provider="fake", api_key="k",
                                 work_dir=str(work), session_id=sid,
                                 sandbox_mode="passthrough", load_env=False)
            assert rt2.session_id == sid
            assert len(rt2.messages_log) >= 2, "续接应恢复历史"
            # 续接运行时应接线子代理管理器（同修复回归）
            assert rt2._runtime is not None, "续接应建立会话运行时"
            assert rt2._runtime.subagent_mgr is rt2._subagent_mgr, \
                "续接运行时应接线子代理管理器"
            rt2.close()
        print("✅ ProductRuntime：命令/回合/成本/流式/落盘/续接 全链")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_resume_recovers_interleaved_tool_batch():
    """OUT-000245 S5：服务面 resume 对插队事件做显式 recovery 后可 build。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            sid = "poisoned"
            store = make_session_store(sessions_dir(work))
            ctx = ContextManager("SYS")
            journal = store.open_journal(sid)
            ctx.attach_event_journal(journal)
            ctx.ensure_epoch("SYS", [])
            ctx.reset_with_turns([
                Turn(role="user", parts=[Part(type="text", text="old")]),
                Turn(role="assistant", parts=[Part(
                    type="tool_call", tool_call_id="c1", tool_name="t",
                    tool_arguments={})]),
                Turn(role="user", parts=[Part(type="text", text="poison")]),
            ])
            journal.close()
            store.save_index(sid, name="poison", system_prompt="SYS",
                             system_spec=prompt_spec_dict("SYS"),
                             cost_data={}, checkpoint={}, message_count=3, count_is_estimate=False)

            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), session_id=sid,
                                sandbox_mode="passthrough", load_env=False)
            try:
                assert rt.session_id == sid
                roles = [t.role for t in rt.context.turns]
                assert roles == ["user", "assistant", "tool", "user"], roles
                assert rt.context.turns[2].parts[0].tool_call_id == "c1"
                rt.context.build_request()
                assert rt.context.last_recovery, "resume 应产生显式 recovery 报告"
            finally:
                rt.close()
        print("✅ 服务面 resume：插队事件显式 recovery（build 通过）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_resume_recovers_duplicate_tool_results():
    """OUT-000246：服务面 resume 对重复 tool_result 去重后可 build。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            sid = "dup-poisoned"
            store = make_session_store(sessions_dir(work))
            ctx = ContextManager("SYS")
            journal = store.open_journal(sid)
            ctx.attach_event_journal(journal)
            ctx.ensure_epoch("SYS", [])
            ctx.reset_with_turns([
                Turn(role="user", parts=[Part(type="text", text="u")]),
                Turn(role="assistant", parts=[Part(
                    type="tool_call", tool_call_id="c1", tool_name="t",
                    tool_arguments={})]),
                Turn(role="tool", parts=[Part(
                    type="tool_result", tool_call_id="c1", tool_name="t",
                    tool_result="first")]),
                Turn(role="tool", parts=[Part(
                    type="tool_result", tool_call_id="c1", tool_name="t",
                    tool_result="duplicate")]),
                Turn(role="user", parts=[Part(type="text", text="next")]),
            ])
            journal.close()
            store.save_index(sid, name="dup", system_prompt="SYS",
                             system_spec=prompt_spec_dict("SYS"),
                             cost_data={}, checkpoint={}, message_count=5, count_is_estimate=False)

            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), session_id=sid,
                                sandbox_mode="passthrough", load_env=False)
            try:
                assert rt.session_id == sid
                assert [t.role for t in rt.context.turns] == [
                    "user", "assistant", "tool", "user"]
                results = [p for t in rt.context.turns for p in t.parts
                           if p.type == "tool_result"]
                assert len(results) == 1 and results[0].tool_result == "first"
                assert any(r["action"] == "dropped_duplicate_result"
                           for r in rt.context.last_recovery), \
                    rt.context.last_recovery
                rt.context.build_request()
            finally:
                rt.close()
        print("✅ 服务面 resume：重复 tool_result 去重（build 通过）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_resume_recovers_late_after_new_assistant():
    """OUT-000249：服务面 resume 修复新 assistant 后迟到的旧 batch 结果。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            sid = "late-poisoned"
            store = make_session_store(sessions_dir(work))
            ctx = ContextManager("SYS")
            journal = store.open_journal(sid)
            ctx.attach_event_journal(journal)
            ctx.ensure_epoch("SYS", [])
            ctx.reset_with_turns([
                Turn(role="user", parts=[Part(type="text", text="u")]),
                Turn(role="assistant", parts=[Part(
                    type="tool_call", tool_call_id="c1", tool_name="t",
                    tool_arguments={})]),
                Turn(role="tool", parts=[Part(
                    type="tool_result", tool_call_id="c1", tool_name="t",
                    tool_result="r1")]),
                Turn(role="assistant", parts=[Part(
                    type="tool_call", tool_call_id="c2", tool_name="t",
                    tool_arguments={})]),
                Turn(role="tool", parts=[Part(
                    type="tool_result", tool_call_id="c1", tool_name="t",
                    tool_result="late")]),
                Turn(role="tool", parts=[Part(
                    type="tool_result", tool_call_id="c2", tool_name="t",
                    tool_result="r2")]),
                Turn(role="user", parts=[Part(type="text", text="next")]),
            ])
            journal.close()
            store.save_index(sid, name="late", system_prompt="SYS",
                             system_spec=prompt_spec_dict("SYS"),
                             cost_data={}, checkpoint={}, message_count=7, count_is_estimate=False)

            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), session_id=sid,
                                sandbox_mode="passthrough", load_env=False)
            try:
                assert rt.session_id == sid
                assert [t.role for t in rt.context.turns] == [
                    "user", "assistant", "tool", "assistant", "tool", "user"]
                assert any(r["action"] == "dropped_duplicate_result"
                           for r in rt.context.last_recovery), \
                    rt.context.last_recovery
                rt.context.build_request()
            finally:
                rt.close()
        print("✅ 服务面 resume：late-after-new-assistant 修正（build 通过）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_config_wiring():
    """0.6.1：ProductRuntime 接线 [hooks] paths 与 Skills（开发者模拟暴露）。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    (work / "hooks").mkdir()
    (work / "hooks" / "h.py").write_text(
        "from deeparche.core.hooks import AgentHook\n"
        "class H(AgentHook):\n    pass\n", encoding="utf-8")
    (work / ".deeparche" / "skills" / "s1").mkdir(parents=True)
    (work / ".deeparche" / "skills" / "s1" / "SKILL.md").write_text(
        "---\nname: s1\ndescription: d\n---\nbody\n", encoding="utf-8")
    write_config(work, "deeparche.toml",
        _TOML + '\n[hooks]\npaths = ["hooks/h.py:H"]\n'
        '\n[tools]\nresult_truncate_limit = 4321\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            assert any(type(h).__name__ == "H" for h in rt.hooks), rt.hooks
            assert rt.loop.result_truncate_limit == 4321, \
                "[tools] result_truncate_limit 应接线到 loop（0.8.0 B7）"
            names = [t.name for t in rt.tools.list_all()]
            assert "skill_list" in names and "skill_get" in names, names[:8]
            assert any(s.name == "s1" for s in rt.skill_manager.list_skills())
            rt.close()
        print("✅ ProductRuntime 配置接线（[hooks] paths + Skills + 技能工具面）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_subagent_mcp_wiring():
    """0.7：ProductRuntime 接线 子代理/MCP/预设（开发者模拟 s7 暴露）。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    # 用户预设（mode=all → 可作子代理类型；唯一来源 = 预设目录）
    (work / ".deeparche" / "agents" / "dev").mkdir(parents=True)
    (work / ".deeparche" / "agents" / "dev" / "agent.toml").write_text(
        '[agent]\nname = "dev"\nmode = "all"\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            view = [t.name for t in rt.tools.list_all()]
            master = [t.name for t in rt.master_tools.list_all()]
            assert "subagent" in view, f"subagent 工具应在模型视图: {view[:12]}"
            assert rt.components.mcp_manager is not None, "MCP 管理器未创建"
            # 0.50.0 Phase 3：MCP 工具随 scoped registry（master 只是
            # 静态定义池，不再承载运行期 MCP 注册）。
            assert "mcp_list" in view, f"MCP 管理工具未注册: {view[:12]}"
            cfgs = rt.assembly.subagent_configs
            assert "dev" in cfgs, cfgs
            assert "research" not in cfgs, \
                "内联 [agents.<name>] 已删除——不得再产生类型"
            assert "dev" in rt.presets, sorted(rt.presets)
            rt.close()
        print("✅ ProductRuntime 接线（子代理工具 + MCP 管理器 + 预设参与）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_subagent_root_follows_session_switch():
    """服务面装配根 root_session_id_getter 注入 + /new & resume 后子代理
    parent/root/lineage 跟随当前主会话（持久与非持久）。"""
    import re

    from deeparche.product.api import ProductRuntime
    from deeparche.tests.support.context_fixture import write_event_session

    class _TextAdapter(FakeAdapter):
        def __init__(self):
            self.calls = 0

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            self.calls += 1
            yield {"type": "text", "delta": "子代理完成"}
            yield {"type": "done",
                   "usage": Usage(input_tokens=1, output_tokens=1)}

    work = _make_workdir()
    (work / ".deeparche" / "agents" / "dev").mkdir(parents=True)
    (work / ".deeparche" / "agents" / "dev" / "agent.toml").write_text(
        '[agent]\nname = "dev"\nmode = "all"\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: _TextAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                mgr = rt.assembly.subagent_mgr
                assert mgr is not None
                assert callable(mgr._deps.root_session_id_getter), \
                    "装配根 deps 必须注入 root_session_id_getter=cfg.session_id_getter"
                assert callable(mgr._deps.session_id_getter)
                assert mgr._deps.root_session_id == rt.session_id
                assert mgr._root_session_id() == rt.session_id
                assert mgr._parent_session_id() == rt.session_id

                # /new 切换主会话（materialize pending 后执行子代理）
                old_sid = rt.session_id
                assert rt._execute_command_internal("/new") is True
                assert rt._execute_command_internal("/help") is True
                new_sid = rt.session_id
                assert new_sid != old_sid
                assert mgr._root_session_id() == new_sid
                assert mgr._parent_session_id() == new_sid

                r1 = mgr.run_subagent("切主后任务", "dev")
                assert r1.status == "ok", r1.output
                assert re.fullmatch(r"sub-[0-9a-f]{12}", r1.subagent_id), \
                    r1.subagent_id
                loaded = rt.session_mgr.load_window(r1.subagent_id)
                try:
                    cp = loaded["checkpoint"]
                    assert cp["parent"] == new_sid, cp
                    assert cp["root"] == new_sid, cp
                    assert list(cp["lineage"]) == [new_sid], cp
                finally:
                    arch = loaded.get("event_archive")
                    if arch is not None:
                        arch.close()

                # resume 切换到既有主会话：getter 继续跟随新当前会话
                write_event_session(
                    rt.session_mgr, "ses-prod-resume-root", "父 system",
                    [{"role": "user", "content": "历史"}], name="resume",
                    checkpoint={"agent_type": "primary", "agent": "code",
                                "revert_stack": []})
                rt.resume("ses-prod-resume-root")
                assert rt.session_id == "ses-prod-resume-root"
                assert mgr._root_session_id() == "ses-prod-resume-root"
                assert mgr._parent_session_id() == "ses-prod-resume-root"
                r2 = mgr.run_subagent("resume 后任务", "dev")
                assert r2.status == "ok", r2.output
                loaded2 = rt.session_mgr.load_window(r2.subagent_id)
                try:
                    cp2 = loaded2["checkpoint"]
                    assert cp2["parent"] == "ses-prod-resume-root", cp2
                    assert cp2["root"] == "ses-prod-resume-root", cp2
                    assert list(cp2["lineage"]) == ["ses-prod-resume-root"], cp2
                finally:
                    arch2 = loaded2.get("event_archive")
                    if arch2 is not None:
                        arch2.close()

                # 非持久子代理：同生成器 id、不返回 session
                r_np = mgr.run_subagent("非持久", "dev", persistent=False)
                assert r_np.status == "ok", r_np.output
                assert re.fullmatch(r"sub-[0-9a-f]{12}", r_np.subagent_id)
                assert not getattr(r_np, "session_id", "")
            finally:
                rt.close()
        print("✅ 服务面 root getter：/new & resume 后子代理 parent/root/lineage 跟随当前主会话")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_child_scoped_commands():
    """P1-2/S2：子 scoped registry 命令面完整（/tools /notices + 业务/包命令）。

    invocation only_tools=[] 只清工具，不清命令；管理工具族是普通包
    （builtin:subagent 准入 ⇒ 管理族 + 包命令随包出现）。
    """
    from deeparche.core.context import ContextManager
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    (work / ".deeparche" / "agents" / "dev").mkdir(parents=True)
    (work / ".deeparche" / "agents" / "dev" / "agent.toml").write_text(
        '[agent]\nname = "dev"\nmode = "all"\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            mgr = rt.assembly.subagent_mgr
            assert mgr is not None, "子代理 manager 未装配"
            cfg = mgr.resolve("dev")
            assert cfg is not None, sorted(mgr._policy.configs)
            child = mgr._build_child_tools(
                cfg, session_id="sub-cmd",
                context=ContextManager("child"))
            cmds = set(child.command_names())
            for expected in ("/tools", "/notices", "/help", "/cost", "/agent",
                             "/todo", "/skills"):
                assert expected in cmds, (expected, sorted(cmds))
            assert "/subagent" in cmds, cmds
            assert "subagent" in child.names, child.names
            assert "subagent_list" in child.names, child.names
            empty = mgr._build_child_tools(
                cfg, only_tools=(), session_id="sub-empty",
                context=ContextManager("child"))
            assert empty.names == [], empty.names
            for expected in ("/tools", "/notices", "/help", "/cost"):
                assert expected in empty.command_names(), (
                    expected, empty.command_names())
            rt.close()
        print("✅ ProductRuntime 子 scoped 命令面（invocation 只清工具）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_mcp_lazy_config_wiring():
    """0.15.0 发行验证修复：服务面透传 [mcp] lazy_threshold。

    现场冒烟暴露：runtime.py 的 mcp_manager_factory 未传 mcp_config——
    与 CLI（main.py）接线漂移——[mcp] lazy_threshold 在 ProductRuntime
    路径静默失效（同 0.7 "服务面永不生效" 类）。
    """
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    write_config(work, "deeparche.toml",
        _TOML + '\n[tools.mcp]\nlazy_threshold = 7\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            mgr = rt.components.mcp_manager
            assert mgr is not None, "MCP 管理器未创建"
            assert int(mgr._lim.mcp_lazy_threshold) == 7, \
                "[tools.mcp] lazy_threshold 应透传到 MCPManager（服务面）"
            rt.close()
        print("✅ ProductRuntime 接线（[tools.mcp] lazy_threshold → ToolLimits）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_view_rebuild_from_master():
    """0.50.0 Phase 3：MCP lazy 激活直接写当前 scoped registry。

    历史缺陷（0.15.0）：视图是 master 的过滤克隆，MCP lazy 激活写 master
    后必须重建视图。Phase 3 后 scoped registry 是唯一消费源——MCP 工具
    直接进当前 scoped（同一对象），视图/执行天然同源；master 只作定义池。
    """
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            # 模拟 lazy 激活：工具注册进当前 scoped registry（不写 master）
            rt.tools.add(
                name="late_tool", description="后注册工具",
                parameters={"type": "object", "properties": {}},
                fn=lambda: "ok", scope="mcp")
            cb = rt.components.mcp_manager._on_tools_changed
            assert cb is not None, "MCP 管理器未接线视图回调"
            cb()
            view = [t.name for t in rt.loop.tools.list_all()]
            assert "late_tool" in view, \
                f"lazy 激活工具必须在当前 scoped 视图: {view[-8:]}"
            assert rt.loop.tools is rt.tools, "视图必须与 scoped registry 同源"
            assert "late_tool" not in rt.master_tools.names, \
                "运行时激活不得写 master（定义池）"
            rt.close()
        print("✅ ProductRuntime 视图同源（lazy 激活写 scoped；master 零旁路）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_sandbox_resolution():
    """0.8.0 审计 B3：服务面沙箱与 CLI 同源（toml 解析 / 参数覆盖 / fail fast）。"""
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    write_config(work, "deeparche.toml",
        _TOML + '\n[sandbox]\nmode = "passthrough"\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), load_env=False)
            assert rt.sandbox_mode == "passthrough", rt.sandbox_mode
            assert getattr(rt.sandbox, "name", "") == "passthrough"
            rt.close()
            # 参数覆盖 toml
            rt2 = ProductRuntime(provider="fake", api_key="k",
                                 work_dir=str(work), sandbox_mode="subprocess",
                                 load_env=False)
            assert rt2.sandbox_mode == "subprocess"
            rt2.close()
            # 非法模式 → fail fast（不静默直连）
            try:
                ProductRuntime(provider="fake", api_key="k",
                               work_dir=str(work), sandbox_mode="bogus",
                               load_env=False)
                raise AssertionError("非法沙箱模式应报错")
            except ValueError:
                pass
        print("✅ ProductRuntime 沙箱同源（toml / 参数覆盖 / fail fast）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_make_decider_approval_info_identity_and_display_fields():
    """DEC-000126 D2：`on_approval(ApprovalInfo)` 的身份与展示字段单参透传。

    - 身份：`request_id`/`args_hash`/`session_id`/`call_id` 来自事件
      （与 loop ticket 同一值），直接进入信息对象；**不读展示字符串**；
    - 展示：`risk_line` 由工具定义单源 `tool_risk.risk_line` 计算（旧 CLI
      面板同源）；`model_reason` 从 `tool_arguments["reason"]` 截断提取；
    - source：tick 挂起的来源标签并入信息对象（子代理审批来源可见）；
    - `status == "requested"`；缺身份的事件不编造（空串）。
    """
    from types import SimpleNamespace
    from deeparche.product.api import ApprovalInfo, ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), load_env=False,
                                sandbox_mode="passthrough")
            try:
                from deeparche.product.orch import approval_identity
                ev = SimpleNamespace(
                    tool_name="shell_execute",
                    tool_arguments={"command": "echo a",
                                    "reason": "查看目录内容"},
                    reason="策略判定需要审批",
                    request_id="req-r5", args_hash="hash-r5",
                    tool_call_id="call-r5", session_id="")
                captured = {}

                def _cb(info):
                    captured["info"] = info
                    return "approve"

                approval_identity.set_source("第 1 个 agent")
                decider = rt._make_decider(_cb)
                assert decider(ev) == "approve"
                info = captured["info"]
                assert isinstance(info, ApprovalInfo), info
                assert info.request_id == "req-r5", info
                assert info.args_hash == "hash-r5", info
                assert info.call_id == "call-r5", info
                assert info.session_id == rt.session_id, info
                assert info.source == "第 1 个 agent", info
                assert info.tool_name == "shell_execute", info
                assert info.system_reason == "策略判定需要审批", info
                assert info.model_reason == "查看目录内容", info
                assert info.status == "requested", info
                # risk 行单源：与 tool_risk.risk_line 一致（非空即为真值）
                from deeparche.product.orch.tool_risk import risk_line
                assert info.risk_line == risk_line(
                    rt.tools.get("shell_execute")), info
                # 来源只消费一次（不泄漏到下一条确认）
                assert approval_identity.take_source() == ""
                # 无事件身份的事件 ⇒ 空身份（不编造）
                captured.clear()
                decider2 = rt._make_decider(_cb)
                decider2(SimpleNamespace(tool_name="x", tool_arguments={},
                                         reason="", request_id="",
                                         args_hash="", tool_call_id=""))
                blank = captured["info"]
                assert blank.request_id == "" and blank.args_hash == ""
            finally:
                rt.close()
        print("✅ ApprovalInfo：事件身份单参透传 + risk/model_reason/"
              "source/status 恢复")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_subagent_approval_tick():
    """服务面子代理审批 tick（与 CLI 同源接线——s7 场景 E 死等暴露修复）。

    R5（2026-12-09）语义升级（A3）：
    - **会话级 decider**（`_session_decider`）是 tick 的唯一真源——回合结束
      `_active_decider` 清空后仍须推进（旧缺陷：tick 依赖回合内 decider ⇒
      回合间子代理待批永久挂起）；
    - **无 decider 显式拒绝**（deny + 内部事件可见），不静默挂起。
    """
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            runner = rt.assembly.background_runner
            assert runner is not None and runner.tick is not None, \
                "子代理审批 tick 应接线（服务面）"

            class FakeApprovalMgr:
                def __init__(self):
                    self.resolved = []

                def resolve_approval(self, aid, decision):
                    self.resolved.append((aid, decision))
                    return True

            class FakeSubMgr:
                def __init__(self, inner):
                    self.inner = inner

                def collect_pending_approvals(self):
                    return [(self.inner, "a1", object(), "第 1 个 agent")]

            inner = FakeApprovalMgr()
            rt._subagent_mgr = FakeSubMgr(inner)
            from deeparche.product.orch import internal_events
            internal_events.drain()

            # 无任何 decider → 显式拒绝（不静默挂起）+ 内部事件可见
            rt._tick_subagent_approvals()
            assert inner.resolved == [("a1", "deny")], inner.resolved
            events = internal_events.drain()
            assert any(e.get("kind") == "approval"
                       and "无决策方" in str(e.get("text"))
                       for e in events), events

            # 回合内 decider（兼容既有路径）
            inner.resolved.clear()
            rt._active_decider = lambda ev: "approve"
            rt._tick_subagent_approvals()
            assert inner.resolved == [("a1", "approve")], inner.resolved

            # 回合结束：`_active_decider` 清空，会话级 decider 仍推进
            inner.resolved.clear()
            rt._active_decider = None
            rt._session_decider = lambda ev: "remember"
            rt._tick_subagent_approvals()
            assert inner.resolved == [("a1", "remember")], inner.resolved

            def _boom(ev):
                raise RuntimeError("boom")

            rt._session_decider = _boom       # 回调异常 → 拒绝（不抛出）
            rt._tick_subagent_approvals()
            assert inner.resolved[-1] == ("a1", "deny"), inner.resolved
            rt.close()
        print("✅ 服务面子代理审批 tick（会话级 decider / 回合间断点 / 无 decider 显式拒绝）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_resume_goal_guard_without_product_restore():
    """F1/G-02：restore_product_state=False 也必须执行 goal 重启保护。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import goal as G
    from deeparche.product.orch.goal_lifecycle import GoalLifecycle

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            sid = rt.session_id
            # 2026-12-05：启动 pending 不落盘；本测试要 resume 既有会话，
            # 先用一条命令物化它（命令输入语义）。
            assert rt._execute_command_internal("/help") is True
            rt.close()
            store = GoalLifecycle.for_session(
                work_dir=str(work), session_id=sid,
                tools_config=None, context=None).store
            old = G.current_run_mark
            G.current_run_mark = lambda: "run-old-api"
            try:
                G.set_goal(store, "API 重启保护", by="user")
            finally:
                G.current_run_mark = old
            assert store.load().state == G.ACTIVE
            rt2 = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                session_id=sid, sandbox_mode="passthrough", load_env=False,
                restore_product_state=False)
            try:
                g = store.load()
                assert rt2.session_id == sid
                assert g.state == G.PAUSED and g.pause_reason == G.PAUSE_RESTART, g
            finally:
                rt2.close()
        print("✅ API resume goal guard（restore_product_state=False + 正确 sid）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_default_tool_registrars_do_not_hold_unobservable_policy():
    """F19：工具边界不读取 unobservable；策略只在审批层。"""
    from types import SimpleNamespace
    from unittest.mock import patch
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.runtime import default_tool_registrars
    from deeparche.tests._config_fixture import write_config

    fake_result = SimpleNamespace(
        cancelled=False, output_exceeded=False, timed_out=False,
        exit_code=0, stdout="ok", stderr="", encoding_fallback=False,
        descendants_terminated=0, ownership=None)

    def _run_shell(reg):
        with patch("deeparche.builtin.shell_tool.shell_command_args",
                   return_value=["fake-shell"]), \
             patch("deeparche.core.process.ProcessSupervisor.run_foreground",
                   return_value=fake_result):
            return str(reg.execute("shell_execute",
                                   {"command": "echo 'unterminated"}))

    with tempfile.TemporaryDirectory(prefix="api_unobservable_") as d:
        write_config(d, "permissions.toml",
                     "[approval]\ntool_confirmation = false\n"
                     "[permissions]\nunobservable = \"deny\"\n")
        register, child_register = default_tool_registrars(
            d, {}, None, None, context_getter=None)
        main = ToolRegistry()
        register(main)
        assert "命令无法安全确认" not in _run_shell(main)
        child = ToolRegistry()
        child_register(child, session_id="child-unobservable", context=None)
        assert "命令无法安全确认" not in _run_shell(child)
    print("✅ API runtime 主注册/child 工具边界不持 unobservable 策略")


def test_service_restore_product_state_flag():
    """2026-09-14：服务面产品语义恢复开关（restore_product_state）。

    True → 经恢复计划应用产品语义（LLM 设置/身份视图/倾向重放——与 CLI
    /sessions resume 同一 build_restore_plan 入口）；默认 False → 保持"调用方
    显式控制运行时"语义（不注入倾向；provider/model 由构造参数决定）。
    """
    import deeparche.orch.bootstrap as bs
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            store = make_session_store(sessions_dir(work))
            from deeparche.tests.support.context_fixture import write_event_session
            _hist = [{"role": "user", "content": "hi"},
                     {"role": "assistant", "content": "yo"}]
            # Phase 2：产品默认 SQLite（meta cache + session.db）
            write_event_session(
                store, "sess_flag", "SYS（无倾向标记）", _hist,
                checkpoint={"agent": "code"})
            # 默认 False：不注入倾向（服务面"调用方控制"语义）
            rt_off = ProductRuntime(provider="fake", api_key="k",
                                    work_dir=str(work), load_env=False,
                                    sandbox_mode="passthrough",
                                    session_id="sess_flag")
            _persist_off = rt_off.components.context.list_persistent()
            assert not any("<!-- agent-prompt" in p["text"]
                           for p in _persist_off), \
                "默认不应注入倾向（保持调用方控制语义）"
            rt_off.close()
            # True：应用恢复计划——倾向重放（saved system 无标记段）
            rt_on = ProductRuntime(provider="fake", api_key="k",
                                   work_dir=str(work), load_env=False,
                                   sandbox_mode="passthrough",
                                   session_id="sess_flag",
                                   restore_product_state=True)
            assert "<!-- agent-prompt" in rt_on.session.system_message, \
                "restore_product_state=True 应恢复 system 身份（与 CLI /sessions resume 同源）"
            assert not any("<!-- agent-prompt" in p["text"]
                           for p in rt_on.components.context.list_persistent())
            assert rt_on._pending_restore_plan is None, "计划应已消费"
            rt_on.close()
        print("✅ 服务面产品语义恢复开关（默认关 / True 与 /sessions resume 同源重放）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_approval_audit_single_source():
    """2026-09-14：服务面审批审计（与 CLI 同一 log_audit 单源）。

    三路径：正常决策（approver=api）/ 无回调自动拒绝（policy）/
    回调异常或非法值拒绝（error）。
    """
    import deeparche.orch.bootstrap as bs
    from types import SimpleNamespace
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.approval import audit_path

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), load_env=False,
                                sandbox_mode="passthrough")
            # 临时拆掉 ApprovalPort，专测 callback-only 的 API 审计路径
            rt.loop.approval = None
            rt.context.approval_port = None
            ev = SimpleNamespace(tool_name="shell_execute",
                                 tool_arguments={"command": "echo a"},
                                 risk="exec", reason="r", model_reason="")

            def _boom(*_a):
                raise RuntimeError("boom")

            assert rt._make_decider(lambda *a: "approve")(ev) == "approve"
            assert rt._make_decider(lambda *a: "bogus")(ev) == "deny"
            assert rt._make_decider(_boom)(ev) == "deny"
            assert rt._make_decider(None)(ev) == "deny"
            rt.close()
            text = audit_path(str(work)).read_text(encoding="utf-8")
            assert "shell_execute" in text and "approve" in text, text[-400:]
            assert "deny" in text and "policy" in text and "error" in text, \
                text[-400:]
        print("✅ 服务面审批审计（log_audit 单源：api/policy/error 三路径）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_api_and_pending_audit_combo_single_write():
    """C1：真实 ProductRuntime ask + pending port，业务 audit 只写一次。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.approval import audit_path

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            rt.loop.safety_checker = lambda name, resources: ("ask", "需审批")
            rt.run("执行一个命令", on_approval=lambda info: "approve")
            events = [e for e in rt.context.events
                      if getattr(e, "kind", "") == "sys_approval"]
            assert events, "真实 ask 应产生 sys_approval"
            rid = events[0].payload.get("request_id", "")
            statuses = [e.payload.get("status") for e in events
                        if e.payload.get("request_id") == rid]
            assert statuses == ["requested", "approved"], statuses
            text = audit_path(str(work)).read_text(encoding="utf-8")
            lines = [ln for ln in text.splitlines() if "shell_execute" in ln]
            assert len(lines) == 1, \
                f"同一 ask 的业务 audit 应恰好 1 条，实际 {len(lines)}：{text}"
            assert rid in lines[0], "业务 audit 应可 join request_id"
            rt.close()
        print("✅ C1 真实 API+pending：sys_approval=requested+terminal；audit=1")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_session_state_lands_on_disk():
    """服务面**会话级工具状态**接线（2026-10-13——真实 CLI 抓出的同类缺陷）。

    背景：`default_register_tools` 此前**完全没传** `session_id_getter` ⇒ 服务面
    todo/goal 静默退回内存（工具调用成功、状态从不落盘）。本断言把"接线生效"
    钉在**服务面真实运行时**上（FakeAdapter——无需网络/密钥/HTTP）：
    经服务面注册的工具执行后，状态必须落到 **`rt.session_id`** 那个会话的 `.state/`。
    """
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            sid = rt.session_id
            assert sid, "服务面应有会话 id"
            state = work / ".deeparche" / "sessions" / sid / ".state"
            # todo（builtin——经注册函数参数注入）
            out = rt.master_tools.execute(
                "todo", {"action": "add", "description": "服务面落盘验证"})
            assert "已添加" in out, out
            assert (state / "todo.json").is_file(), f"服务面 todo 未落盘：{state}"
            # goal（pack——经工具状态注册表按名取）⇒ 与 todo **同源生效**
            out2 = rt.master_tools.execute("goal_set", {"text": "服务面目标验证"})
            assert "已建立本会话目标" in out2, out2
            assert (state / "goal.json").is_file(), "服务面 goal 未落盘"
            rt.close()
        print("✅ 服务面会话级工具状态落盘（todo + goal——接线生效，落 rt.session_id 会话）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_flushes_turn_boundary():
    """服务面**回合边界刷新**接线（2026-10-13——A2/A3 同类缺陷的回归锁）。

    背景（真实缺口）：平台在 `wait_policy="detach"` 下**不注入**后台结果
    （`core/loop.py` 只在 `wait_all` 分支 `wait_all()+inject`）⇒ detach 面必须
    自己取回；而 `drain_results` 此前**只有 CLI 交互 REPL** 调用
    （`repl.py::_drain_background_events`）⇒ 服务面的后台（子代理/background 工具）
    结果**永久丢失**（既不进上下文也不落盘）、能力变更**永不通知**、
    能力快照**从不写**（`startup_sync` 只在 `cli/main.py`）。

    两条断言（都钉在**服务面真实运行时**上——FakeAdapter，零网络/密钥/HTTP）：
    1. **A3 装配单源**：构造后能力快照已落盘（`assemble_session` 统一做）；
    2. **A2 回合边界取回**：在**真实 `BackgroundRunner` 对象**上替换
       `drain_results`（与既有 `sandbox_mod.create_sandbox = fake` 同款测试替身）
       ⇒ 跑一轮真实回合后，该行必须①进入 `messages_log`（**落盘**——
       resume 后可感知）②经 `emit` 推给客户端。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import capabilities_snapshot_path

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            # ① A3：装配即写能力快照（此前只有 CLI 写）
            assert capabilities_snapshot_path(str(work)).is_file(), \
                "服务面装配未写能力快照（startup_sync 未接进 assemble_session）"
            # ② A2：回合边界取回后台结果
            runner = getattr(rt.assembly, "background_runner", None)
            assert runner is not None, "服务面应有后台容器"
            runner.drain_results = lambda: ["后台子代理完成：结论 PROBE"]
            emitted: list[str] = []
            rt.run("一轮探针", emit=lambda text, level="info": emitted.append(text))
            assert any("PROBE" in t for t in emitted), \
                f"后台结果未经 emit 推给客户端：{emitted[-5:]}"
            contents = [str(m.get("content") or "") for m in rt.messages_log]
            assert any("PROBE" in c and 'kind="background"' in c
                       for c in contents), \
                f"后台结果未落盘 messages_log（resume 后丢失）：{contents[-3:]}"
            rt.close()
        print("✅ 服务面回合边界刷新（快照落盘 + 后台结果取回/落盘/emit）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_face_records_unregistered_workdir_grant():
    """A1（2026-10-13）：服务面构造**未登记**工作目录 ⇒ 写一条与 CLI **同源**的
    `workspace-trust/allow-flag` 审计行（**放行语义不变**——构造即显式授权）。

    为什么需要这条锁：CLI 启动走 `require_trusted`（未登记 + 非交互 ⇒ **显式拒绝**
    且 `--allow-workdir` 会写审计）；服务面此前**零门禁**（`rg require_trusted` 在
    `product/api/**` 零命中）⇒ "谁授权了哪个目录"在服务面无迹可循（嵌入方/外部
    渠道场景尤需可追溯）。本断言把"**可见化**已接线"钉住；拒绝档不在本轮范围
    （见 `.tasks/DONE/单面接线四项-修复方案-20261013.md` §一）。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.approval import audit_path

    work = Path(tempfile.mkdtemp(prefix="startup_journal_"))
    write_config(
        work, "deeparche.toml",
        _TOML.replace('models = ["fake-model"]',
                      'models = ["fake-model", "other-model"]'),
        encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            rt.close()
            text = audit_path(str(work)).read_text(encoding="utf-8")
            assert "workspace-trust" in text and "allow-flag" in text, \
                f"服务面未记录工作目录显式授权：{text[-300:]}"
        print("✅ 服务面未登记工作目录 ⇒ 显式授权审计行（与 CLI 同源）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_face_enqueues_continuation():
    """A4（2026-10-13）：服务面**回合间续跑**接线。

    语义（文档定稿 `.tasks/DONE/认知修正-goal续跑与supervisor边界-20261011.md`）：
    goal 的 user 投影块由装配层 `after_turn` 写入；续跑来源只**入队**下一回合输入。
    **是否真的起下一回合**由构造档 `auto_continue` 决定（默认 False ⇒ 条目留在
    队列等下一次显式驱动；True ⇒ 队空才停 ⇒ 真正执行——见
    `test_service_face_auto_continue_runs_continuation_round`）。

    为什么需要这条锁：服务面有 `/goal` 与 goal 工具族、长驻进程，却**没有任何
    续跑驱动点**（驱动件此前只在 CLI REPL 的 `_maybe_continue`）⇒ 永不续跑。
    本断言钉住"服务面回合边界确实问了来源 + 按契约入队 + 注入生效"。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import continuation as _cont

    class _ProbeProvider:
        """探针来源（**遵守契约**——不依赖 goal）：总是请求一次续跑。

        D2（2026-10-16）：契约新增 `inject_messages`（注入文案生效表——中性透传）
        ⇒ 替身必须收下它（否则真实调用点一传就 `TypeError`，缺陷被静默吞掉）。
        顺带钉住**面侧真的把装配产物上的表传下来了**（`seen` 与
        `rt.components.inject_messages` 同值）。
        """

        def __init__(self) -> None:
            self.seen: dict | None = None

        def next_continuation(self, *, work_dir, context, session_id="",
                              cost_total=None, inject_messages=None):
            self.seen = inject_messages
            return _cont.Continuation(
                source="probe", text="[探针续跑段]", reason="探针",
                interval_s=0, user_input="继续推进探针目标")

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    probe = _ProbeProvider()
    _cont.register_provider("probe", probe)
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            rt.run("一轮探针")
            pending = list(rt.input_queue.list_pending())
            assert any(p.get("source") == "continuation" for p in pending), \
                f"服务面未把续跑输入入队：{pending}"
            texts = [str(p.get("text") or "") for p in pending]
            assert any("继续推进探针目标" in t for t in texts), texts
            injected = [str(e.get("text") or "")
                        for e in rt.components.context.list_persistent()]
            assert any("探针续跑段" in t for t in injected), \
                f"续跑内容未注入（通用 inject=True 路径）：{injected}"
            # D2：面侧把装配产物上的注入文案表**传到了来源**（同一张表）
            assert probe.seen == rt.components.inject_messages, probe.seen
            rt.close()
        print("✅ 服务面回合间续跑（问来源 + 注入 + 入队 source=continuation）")
    finally:
        _cont.unregister_provider("probe")
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_face_auto_continue_runs_continuation_round():
    """A4 收尾（2026-10-13）：`auto_continue=True` ⇒ 续跑回合**真正执行**。

    缺口：`_queue_user_text` 在回合边界"注入 + 入队"续跑条目，但队列消费语义是
    `process_until(item_id)`（**目标条目完成即返回**）⇒ 新条目留在 pending，服务面
    长驻进程里**没人消费** ⇒ 续跑永不发生。修法：`process_until(drain=True)`
    （与 CLI REPL `process_all()` **同语义**——队空才停），由构造档
    `auto_continue` 选择，**默认 False**（零回归；`[tools.goal].auto_continue` 默认 true
    ⇒ 默认开等于"部署即自燃"）。

    断言（零成本——FakeAdapter + 探针来源**只请求一次**以免无限续跑）：
    ① 默认档 ⇒ 续跑条目**留在队列**（既有语义）；② `auto_continue=True` ⇒
    队列被消费到队空、续跑回合的输入进 `messages_log`、来源被再次询问（有界停止）。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import continuation as _cont

    class _OnceProvider:
        """探针来源：**只请求一次**（否则 drain 会无限续跑）。

        D2（2026-10-16）：契约新增 `inject_messages`（中性透传）——替身收下即可
        （本用例只验"续跑真正执行"，表值由 `test_service_face_enqueues_continuation`
        钉住）。
        """

        def __init__(self) -> None:
            self.calls = 0

        def next_continuation(self, *, work_dir, context, session_id="",
                              cost_total=None, inject_messages=None):
            self.calls += 1
            if self.calls > 1:
                return None
            return _cont.Continuation(
                source="probe", text="[探针续跑段]", reason="探针",
                interval_s=0, user_input="继续推进探针目标")

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            # ① 默认档：续跑条目**留在队列**（既有语义——零意外成本）
            _cont.register_provider("probe", _OnceProvider())
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            rt.run("第一轮")
            pending = list(rt.input_queue.list_pending())
            assert any(p.get("source") == "continuation" for p in pending), \
                f"默认档不应自动消费续跑（条目应留在队列）：{pending}"
            rt.close()
            _cont.unregister_provider("probe")

            # ② auto_continue=True：队空才停 ⇒ 续跑回合**真正执行**
            prov2 = _OnceProvider()
            _cont.register_provider("probe", prov2)
            rt2 = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                 sandbox_mode="passthrough", load_env=False,
                                 auto_continue=True)
            rt2.run("第一轮")
            assert not list(rt2.input_queue.list_pending()), \
                "auto_continue=True 应把续跑条目消费掉（队空才停）"
            contents = [str(m.get("content") or "") for m in rt2.messages_log]
            assert any("继续推进探针目标" in c for c in contents), \
                f"续跑回合未真正执行（messages_log 无第二轮输入）：{contents[-4:]}"
            assert prov2.calls >= 2, "续跑回合应再次询问来源（预算闸门 ⇒ 有界停止）"
            rt2.close()
        print("✅ 服务面自动续跑（默认关=留在队列 / auto_continue=True=真正执行）")
    finally:
        _cont.unregister_provider("probe")
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_face_trust_policy_enforce():
    """A1 收尾（2026-10-13）：`trust_policy="enforce"` ⇒ 未登记目录**拒绝构造**。

    默认档 `"explicit"` 只做可见化（放行 + 审计）；`enforce` 给需强约束的部署
    （多租户/外部渠道驱动）一个与 CLI 非交互档**同语义**的显式档。
    断言：① 未登记 + enforce ⇒ 抛 `RuntimeError`（消息含修复指引）；
    ② 拒绝**同样落审计**（`workspace-trust` / `deny`——可追溯"谁尝试了哪个目录"）；
    ③ 默认档仍放行（零回归）。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.approval import audit_path

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            try:
                ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                               sandbox_mode="passthrough", load_env=False,
                               trust_policy="enforce")
            except RuntimeError as exc:
                assert "信任" in str(exc), str(exc)
            else:
                raise AssertionError("enforce 档应拒绝未登记目录构造")
            text = audit_path(str(work)).read_text(encoding="utf-8")
            assert "workspace-trust" in text and "deny" in text, \
                f"enforce 拒绝未落审计：{text[-300:]}"
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            rt.close()
        print("✅ 服务面信任档（enforce 拒绝未登记 + 落审计；explicit 默认放行）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_face_reload_workspace_gate_and_trust():
    """A1-c 收尾（2026-10-13）+ 2026-10-15 语义升级：运行期切工作区走**序列门禁**。

    缺口（A1-c 原判）：`/cd`（命令面）有 `is_trusted_workspace` 门禁，但**直接调
    API** 的嵌入方没有 ⇒ 同一能力出现"有门禁 / 无门禁"两条路径（**违反路径单一**）。
    2026-10-15：`reload_workspace` 委托 `product/orch/reload.py` 的**序列单源**——
    归一化 / 门禁 / 幂等 / 结果契约一处定义 ⇒ 直接调 API 与 `/cd` **同门禁**：
    未登记目标 ⇒ `{ok: False, error: "untrusted"}`（不写审计、不改状态）；
    已登记目标 ⇒ 切换（**重装配 + 新会话**）+ 按构造期同源信任档记审计（可追溯）。
    """
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    target = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            # 未登记 ⇒ 序列门禁拒绝（与 /cd **同一判据**——路径单一）
            res = rt.reload_workspace(str(target))
            assert res.get("ok") is False and res.get("error") == "untrusted", res
            assert rt.work_dir == str(work), "拒绝后不得改 work_dir"
            # 登记后 ⇒ 切换成功（重装配 + 新会话）
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(str(target))
            res2 = rt.reload_workspace(str(target))
            assert res2.get("ok") is True and not res2.get("noop"), res2
            assert rt.work_dir == str(target), rt.work_dir
            assert res2.get("session_id"), "重装配应产出新会话（assemble_session 建会话）"
            rt.close()
        print("✅ 运行期切工作区 ⇒ 序列门禁（未登记拒绝 / 已登记切换 + 新会话）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_assemble_workspace_transaction_and_real_hot_reload():
    """P1-1 / P2-2 / P1-2（REFACTOR-001）：装配事务 + 真实热重载线程生命周期。

    断言：
    ① build 阶段异常（`assemble_session` 抛错）⇒ 旧 runtime 全部活引用/
       work_dir/session/generation/on_approval/attachment 不变，旧 hot_reload
       线程仍在跑；
    ② 新装配已建成、提交前失败（`register_commands` 抛错）⇒ 新 hot_reload
       被停止，旧 runtime 仍不变；
    ③ 成功切换 ⇒ 旧线程停止、新 manager 线程存活；报告 rebuilt/not_rebuilt/
       preserved/queue 与实际执行一致；旧 attachment 失效；
    ④ close ⇒ 新线程停止。
    """
    from deeparche.product.api import ProductRuntime, StaleGeneration
    from deeparche.product.orch import assembly as _assembly
    from deeparche.product.orch.input_queue import KIND_USER_TEXT
    from deeparche.product.orch.workspaces import add_workspace

    hot_toml = _TOML + (
        "\n[tools]\nhot_reload_trigger = \"auto\"\n"
        "hot_reload_interval = 1\n")
    work1 = Path(tempfile.mkdtemp(prefix="prodapi_tx1_"))
    work2 = Path(tempfile.mkdtemp(prefix="prodapi_tx2_"))
    write_config(work1, "deeparche.toml", hot_toml, encoding="utf-8")
    write_config(work2, "deeparche.toml", hot_toml, encoding="utf-8")
    orig_adapter = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            add_workspace(str(work1))
            add_workspace(str(work2))

            def _confirm(*args):
                return "deny"

            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work1),
                                sandbox_mode="passthrough", load_env=False,
                                on_approval=_confirm)
            try:
                old_mgr = rt.assembly.components.hot_reload_manager
                assert old_mgr is not None, "开启 hot_reload 应有管理器"
                old_thread = old_mgr._thread
                assert old_thread is not None and old_thread.is_alive(), \
                    "auto 档应启动真实轮询线程"
                old_sid = rt.session_id
                old_generation = rt.generation
                old_loop = rt.loop
                old_context = rt.context
                old_session = rt.session
                old_tools = rt.tools
                old_master = rt.master_tools
                old_components = rt.components
                old_assembly = rt.assembly
                old_session_mgr = rt.session_mgr
                old_args = rt.args
                old_messages = rt._messages
                old_toml = rt._toml_config
                old_command_names = tuple(sorted(rt.master_tools.command_names()))
                old_tool_names = tuple(sorted(rt.master_tools.names))
                old_attachment = rt.attach("controller")

                def _assert_old_runtime_intact() -> None:
                    assert rt.work_dir == str(work1), rt.work_dir
                    assert rt.session_id == old_sid, rt.session_id
                    assert rt.generation == old_generation, rt.generation
                    assert rt.loop is old_loop
                    assert rt.context is old_context
                    assert rt.session is old_session
                    assert rt.tools is old_tools
                    assert rt.master_tools is old_master
                    assert rt.components is old_components
                    assert rt.assembly is old_assembly
                    assert rt.session_mgr is old_session_mgr
                    assert rt.args is old_args
                    assert rt._messages is old_messages
                    assert rt._toml_config is old_toml
                    assert rt.on_approval is _confirm
                    assert tuple(sorted(rt.master_tools.command_names())) == \
                        old_command_names
                    assert tuple(sorted(rt.master_tools.names)) == old_tool_names
                    assert old_mgr._thread is old_thread, "旧热重载线程不得被换掉"
                    assert old_thread.is_alive(), "build 失败不得停止旧热重载"
                    # 旧 attachment 仍属于当前 generation。
                    assert rt.queue_page(
                        old_attachment.attachment_id)["items"] == []

                # ① build 阶段异常：旧 runtime 完全不变。
                real_assemble = _assembly.assemble_session

                def _boom_build(cfg):
                    raise RuntimeError("probe build failure")

                _assembly.assemble_session = _boom_build
                try:
                    try:
                        rt.reload_workspace(str(work2))
                    except RuntimeError as exc:
                        assert "probe build failure" in str(exc), exc
                    else:
                        raise AssertionError("build 阶段异常应向上抛出")
                finally:
                    _assembly.assemble_session = real_assemble
                _assert_old_runtime_intact()

                # ② 新装配已建成、提交前失败：新 manager 必须被停止。
                from deeparche.product.api import commands as _commands_mod
                captured: list = []

                def _capture_assemble(cfg):
                    built = real_assemble(cfg)
                    captured.append(built)
                    return built

                real_register = _commands_mod.register_commands
                # 0.50.0 Phase 4 closeout：always-on 命令层已随 scoped
                # registry 在装配内注入（首次调用成功），提交前同步是同一
                # 函数的第二次调用——第二次注入失败仍必须走事务回滚。
                _register_calls = {"n": 0}

                def _boom_register(registry):
                    _register_calls["n"] += 1
                    if _register_calls["n"] >= 2:
                        raise RuntimeError("probe register failure")
                    return real_register(registry)

                _assembly.assemble_session = _capture_assemble
                _commands_mod.register_commands = _boom_register
                try:
                    try:
                        rt.reload_workspace(str(work2))
                    except RuntimeError as exc:
                        assert "probe register failure" in str(exc), exc
                    else:
                        raise AssertionError("提交前异常应向上抛出")
                finally:
                    _commands_mod.register_commands = real_register
                    _assembly.assemble_session = real_assemble
                assert captured, "新装配应已建成（用于验证回收）"
                assert _register_calls["n"] >= 2, (
                    "always-on 命令层应已在装配内注入（首次调用）并在提交前"
                    f"再次同步（第二次调用）：{_register_calls['n']} 次")
                failed_mgr = captured[0].components.hot_reload_manager
                assert failed_mgr is not None
                assert failed_mgr._thread is None or \
                    not failed_mgr._thread.is_alive(), \
                    "失败路径必须停止新 hot_reload 管理器"
                _assert_old_runtime_intact()

                # ③ 成功切换：报告 + 真实线程交接。
                queued = rt.input_queue.enqueue(
                    KIND_USER_TEXT, {"task": "pending-probe"}, source="api")
                assert queued.accepted, queued
                res = rt.reload_workspace(str(work2))
                assert res["ok"] is True and not res["noop"], res
                assert rt.work_dir == str(work2)
                assert res["session_id"] and res["session_id"] != old_sid, res
                rebuilt = set(res["rebuilt"])
                assert {"workspace", "session", "commands", "tool_view",
                        "hot_reload"} <= rebuilt, res
                assert "channel_tools" not in rebuilt, res
                reasons = {item["item"]: item["reason"]
                           for item in res["not_rebuilt"]}
                assert reasons.get("channel_tools"), res
                assert all(item.get("reason") for item in res["not_rebuilt"]), res
                assert res["preserved"] == [
                    {"item": "on_approval", "state": "live"}], res
                assert res["queue"] == "cleared", res
                assert not list(rt.input_queue.list_pending()), \
                    "切工作区应清空旧会话 pending 输入"
                assert rt.on_approval is _confirm, (
                    "on_approval 是活绑定，不得被装配重置")
                assert old_mgr._thread is None, "旧 manager 提交时应已停止"
                assert not old_thread.is_alive(), "旧 hot_reload 线程必须退出"
                new_mgr = rt.assembly.components.hot_reload_manager
                assert new_mgr is not None and new_mgr is not old_mgr
                new_thread = new_mgr._thread
                assert new_thread is not None and new_thread.is_alive(), \
                    "新 manager 应启动真实轮询线程"
                try:
                    rt.queue_page(old_attachment.attachment_id)
                except StaleGeneration:
                    pass
                else:
                    raise AssertionError("切换成功后旧 attachment 必须失效")

                # ④ close：新 manager 线程停止。
                rt.close()
                assert new_mgr._thread is None, "close 后 new manager 必须停止"
                assert not new_thread.is_alive(), "close 后新线程必须退出"
            finally:
                rt.close()
        print("✅ 装配事务（build/提交前失败旧运行时不变 + 成功交接 + 真实热重载）")
    finally:
        _providers_mod.build_adapter = orig_adapter
        os.environ.pop("FAKE_KEY", None)


def test_turn_boundary_notices_line():
    """A2-d 收尾（2026-10-13）：`flush_turn_boundary` 的**能力变更通知**路径有锁。

    此前锁只覆盖"后台结果行 + 快照落盘"；`take_notices`（技能/MCP 变更 ⇒ 通知
    用户与模型）**无锁** ⇒ 该路径坏了不会被发现。本断言直接对机制函数打桩
    （替换 `capabilities.take_notices`——`flush_turn_boundary` 内是运行时取模块
    属性 ⇒ 打桩生效），零装配成本：待推送通知 ⇒ ① 返回行含它 ② 注入 context
    ③ 落盘 `messages_log`。
    """
    from deeparche.product.orch import capabilities as _caps
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    from deeparche.core.context import ContextManager

    class _Ctx(ContextManager):
        def __init__(self) -> None:
            super().__init__("SYS")
            self.injected: list[str] = []

        def inject(self, text: str, *, kind: str = "injected") -> str:
            self.injected.append(text)
            return super().inject(text, kind=kind)

    orig_take = _caps.take_notices
    # 结构化返回（2026-10-14）：`[(kind, text)]`——来源前缀由 `system_notice` 标记承载
    # D2（2026-10-16）：第三参 `inject_messages` 是**新签名**（文案配置面）——桩必须
    # 收下并断言**转发到位**（否则"传参没传下去"这类漏接线不会被发现）
    seen: list[object] = []

    def _stub(sk, mcp, inject_messages=None):
        seen.append(inject_messages)
        return [("skills", "新增技能：probe-skill")]

    _caps.take_notices = _stub
    try:
        ctx = _Ctx()
        log: list[dict] = []
        # 2026-10-17（存储 role 体系）：边界行现也含**内部记录**
        # （`internal:<kind>`——审批结果 / 标题等，由更早用例的决策入队）⇒
        # 先清队列（模块级队列的**测试隔离**），本用例才只看自己的 notice 行。
        from deeparche.product.orch.internal_events import drain
        drain()
        lines = flush_turn_boundary(components=object(), context=ctx,
                                    messages_log=log, work_dir=None,
                                    inject_messages={"skills_updated": "X {summary}"})
        assert seen == [{"skills_updated": "X {summary}"}], \
            f"inject_messages 未转发到 take_notices：{seen}"
        # 返回**结构化行** `(kind, text)`（2026-10-13 真实终端验证后修正：
        # 区分"机制提示"与"用户可见消息"）
        assert [k for k, _ in lines] == ["notice"], lines
        assert any("probe-skill" in t for _, t in lines), lines
        assert any("probe-skill" in t for t in ctx.injected), ctx.injected
        from deeparche.product.orch.transcript_view import refresh_messages_log
        refresh_messages_log(ctx, log)
        assert any("probe-skill" in str(m.get("content") or "") for m in log), log
        print("✅ 回合边界刷新：能力变更通知行（返回 + 注入 + 落盘 + 文案表转发）")
    finally:
        _caps.take_notices = orig_take


def test_service_face_auto_continue_with_real_goal_provider():
    """A4 收尾（2026-10-13）：**真实 goal 来源** + `auto_continue=True` ⇒ 端到端闭环。

    上一条锁用探针来源验证"机制"（队列消费到队空）；本条用**真实来源**
    （goal pack 的 `GoalContinuationProvider`——读本会话 `goal.json`、受 `[tools.goal]`
    预算闸门与 `auto_continue` 配置约束、**续跑即记账**）验证"能力面自持的判断"
    确实被驱动 ⇒ 服务面 ↔ goal pack 端到端。

    零成本（FakeAdapter——goal 判定/渲染是纯本地逻辑）且**有界**：goal 预算
    （`max_rounds=10` / `max_no_progress=3`）越界 ⇒ `gate_reason` 非空 ⇒ 来源返回
    `None` ⇒ 自动停止（这正是"不失控"的闸门——防无限烧钱）。
    """
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    # 2026-10-19（用户裁定）：`[tools.goal].auto_continue` 默认已改 **false**（改手动唤醒）
    # ⇒ 本测试要验证"自动续跑"链路，必须**显式开启**；同时**显式给有界预算**
    # （默认 max_rounds=0 = 不限 ⇒ 自动续跑不收敛，正是本测试要验证的"闸门有界"）
    write_config(work, "deeparche.toml",
                 _TOML + "\n[tools.goal]\nauto_continue = true\nmax_rounds = 3\n",
                 encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False,
                                auto_continue=True)
            out = rt.master_tools.execute("goal_set", {"text": "自动续跑端到端探针"})
            assert "已建立本会话目标" in out, out
            rt.run("第一轮")
            assert not list(rt.input_queue.list_pending()), \
                "auto_continue=True 应消费到队空（续跑回合真正执行）"
            users = [str(m.get("content") or "") for m in rt.messages_log
                     if m.get("role") == "user"]
            assert any("继续推进该目标" in c for c in users), \
                f"真实 goal 来源未驱动续跑回合（goal 的 user_input 未进消息）：{users[-4:]}"
            rt.close()
        print("✅ 服务面自动续跑（真实 goal 来源：注入 + 自动起回合 + 预算闸门有界）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_service_face_hot_reload_always_on():
    """P2b：**服务面 always-on**——默认即有管理器与 tools/mcp 源。

    旧语义（`[tools] hot_reload=true` 才创建）已删除；默认档必须有管理器，
    `replace + []`（显式无源）仍必须**存在**管理器（可查询、返回 no sources）。
    """
    from deeparche.product.api import ProductRuntime

    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(_make_workdir()),
                                sandbox_mode="passthrough", load_env=False)
            try:
                mgr = getattr(rt.assembly.components, "hot_reload_manager", None)
                assert mgr is not None, "always-on：服务面必须创建热重载管理器"
                assert set(mgr.allowed_sources()) == {"tools", "mcp"}, \
                    mgr.allowed_sources()
                out = rt.master_tools.execute("hot_reload", {})
                assert "热重载" in out, out
            finally:
                rt.close()

            # replace + [] = 显式无源：管理器仍存在，明确 no sources
            from deeparche.product.orch import config as _cfg_mod

            _orig_load = _cfg_mod.load_config

            def _patched_load(work_dir, *a, **k):
                d = dict(_orig_load(work_dir, *a, **k) or {})
                t = dict(d.get("tools") or {})
                t["hot_reload_sources_mode"] = "replace"
                t["hot_reload_sources"] = []
                d["tools"] = t
                return d

            _cfg_mod.load_config = _patched_load
            try:
                rt2 = ProductRuntime(provider="fake", api_key="k",
                                     work_dir=str(_make_workdir()),
                                     sandbox_mode="passthrough", load_env=False)
                try:
                    mgr2 = getattr(rt2.assembly.components,
                                   "hot_reload_manager", None)
                    assert mgr2 is not None, "replace+[] 也必须存在管理器"
                    assert mgr2.allowed_sources() == [], mgr2.allowed_sources()
                    out2 = rt2.master_tools.execute("hot_reload", {})
                    assert "no sources" in out2, out2
                finally:
                    rt2.close()
            finally:
                _cfg_mod.load_config = _orig_load
        print("✅ 服务面 always-on（默认 tools/mcp；replace+[] 仍存在 + no sources）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_hot_reload_tool_always_registered_and_no_sources():
    """P2b：`hot_reload` 工具与 `/reload` **总是注册**；无源 no sources 可见。

    - 默认档：工具/命令存在；调用走 `HotReloadManager.reload`（同一底层）；
    - 失败可见：manager 抛错 ⇒ 工具返回**含原因的文本**（模型可见）；
    - 无源档（replace+[]）：工具/命令仍存在，工具返回 no sources。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import config as _cfg_mod
    from deeparche.product.tools import hot_reload_tool as _hrt

    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    _orig_load = _cfg_mod.load_config

    def _patched_load(work_dir, *a, **k):
        d = dict(_orig_load(work_dir, *a, **k) or {})
        t = dict(d.get("tools") or {})
        t["hot_reload_sources_mode"] = "replace"
        t["hot_reload_sources"] = []
        d["tools"] = t
        return d

    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            # ① 默认档（always-on）⇒ 工具/命令存在 + 可调用
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(_make_workdir()),
                                sandbox_mode="passthrough", load_env=False)
            try:
                assert "hot_reload" in set(rt.master_tools.names), \
                    "always-on 应注册 hot_reload 工具"
                assert "/reload" in set(rt.tools.command_names()), \
                    f"always-on 应注册 /reload：{sorted(rt.tools.command_names())}"
                out = rt.master_tools.execute("hot_reload", {})
                assert "热重载" in out, out
                # ② 失败可见（工具返回错误 + 原因——模型据此决策）
                class _Boom:
                    def reload(self, names=None):
                        raise RuntimeError("探针失败")

                _hrt.attach(rt.master_tools, _Boom())
                out2 = rt.master_tools.execute("hot_reload", {})
                assert "探针失败" in out2, f"失败原因未返回给调用方：{out2}"
            finally:
                rt.close()
            # ③ 无源档（replace+[]）⇒ 工具/命令仍注册；no sources 明确
            _cfg_mod.load_config = _patched_load
            try:
                rt2 = ProductRuntime(provider="fake", api_key="k",
                                     work_dir=str(_make_workdir()),
                                     sandbox_mode="passthrough", load_env=False)
                try:
                    assert "hot_reload" in set(rt2.master_tools.names)
                    assert "/reload" in set(rt2.tools.command_names())
                    out3 = rt2.master_tools.execute("hot_reload", {})
                    assert "no sources" in out3, out3
                    # 旧 source 名 fail-visible（不静默成功）
                    out4 = rt2.master_tools.execute(
                        "hot_reload", {"sources": ["skills"]})
                    assert "非法源" in out4, out4
                finally:
                    rt2.close()
            finally:
                _cfg_mod.load_config = _orig_load
        print("✅ hot_reload 工具（always-on/no sources/旧 source 名 fail-visible）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_agent_is_not_a_hot_reload_source():
    """P2b：`agent` 不再是源（并入 tools manager）；显式请求 fail-visible。

    agent 工具根由 `tools` 源聚合；`reload(["agent"])` 必须被跳过并说明
    原因（0 兼容——旧 source 名不静默成功）。
    """
    from deeparche.product.api import ProductRuntime

    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            work = _make_workdir()
            pdir = Path(work) / ".deeparche" / "agents" / "probe"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "agent.toml").write_text(
                '[agent]\ndescription = "探针"\nmode = "all"\n',
                encoding="utf-8")
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                mgr = rt.assembly.components.hot_reload_manager
                assert mgr is not None
                assert "agent" not in mgr.allowed_sources(), mgr.allowed_sources()
                assert set(mgr.allowed_sources()) == {"tools", "mcp"}, \
                    mgr.allowed_sources()
                rep = mgr.reload(["agent"])
                assert rep.ok == [], rep
                assert "agent" in rep.skipped, rep
                assert "非法源" in rep.skipped["agent"], rep.skipped
            finally:
                rt.close()
        print("✅ agent 不是热重载源（tools 源聚合；旧 source 名 fail-visible）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)

def test_system_notice_marker_single_source():
    """系统通知**来源标记**（2026-10-14——修复模型侧认知偏差）。

    为什么需要：工具面通知经 **user 通道**进入模型上下文（**必要**——模型必须知道
    工具面变了，否则可能继续用旧工具名），但此前是**裸文本** ⇒ 模型无法区分"系统
    通知"与用户真实发言（可能把"MCP 已更新"当成用户的要求去回应）。
    修法：统一 XML 标记 `<system_notice kind="…">`（与既有 `<subagent_result>` 信封同族）。

    断言（零成本）：① `wrap` 形态唯一（首尾标签 + kind 属性）；② `unwrap` 剥壳
    还原正文（展示用——非通知形态原样返回）；③ **注入给模型的文本确实带标记**
    （走真实 `flush_turn_boundary` 通知路径）。
    """
    from deeparche.product.orch import capabilities as _caps
    from deeparche.product.orch.system_notice import TAG, unwrap, wrap
    from deeparche.product.orch.turn_boundary import flush_turn_boundary

    m = wrap("mcp", "MCP 已更新：−2（browser）")
    assert m.startswith(f'<{TAG} kind="mcp">') and m.endswith(f"</{TAG}>"), m
    assert unwrap(m) == "MCP 已更新：−2（browser）", unwrap(m)
    assert unwrap("普通用户发言") == "普通用户发言", unwrap("普通用户发言")
    assert TAG == "system_notice", TAG

    from deeparche.core.context import ContextManager

    class _Ctx(ContextManager):
        def __init__(self) -> None:
            super().__init__("SYS")
            self.injected: list[str] = []

        def inject(self, text: str, *, kind: str = "injected") -> str:
            self.injected.append(text)
            return super().inject(text, kind=kind)

    orig_take = _caps.take_notices
    # D2（2026-10-16）：第三参 `inject_messages` 是新签名——桩收下即可（本条只验标记）
    _caps.take_notices = (lambda sk, mcp, inject_messages=None:
                          [("skills", "技能库已更新：+1（probe）")])
    try:
        ctx = _Ctx()
        log: list[dict] = []
        # 2026-10-17：同上——先清**内部记录**队列（测试隔离；边界行现也含
        # `internal:<kind>`），本用例才只看自己的通知行。
        from deeparche.product.orch.internal_events import drain
        drain()
        lines = flush_turn_boundary(components=object(), context=ctx,
                                    messages_log=log, work_dir=None)
        assert ctx.injected, "通知未注入上下文"
        assert all(f'<{TAG} kind="skills">' in t for t in ctx.injected), ctx.injected
        assert all(f'<{TAG} kind="skills">' in t for _, t in lines), lines
        from deeparche.product.orch.transcript_view import refresh_messages_log
        refresh_messages_log(ctx, log)
        assert any(f'<{TAG} kind="skills">' in str(x.get("content"))
                   for x in log), log
        print("✅ 系统通知来源标记（wrap 单源 + 注入/落盘/展示全带标记）")
    finally:
        _caps.take_notices = orig_take


def test_product_runtime_agent_startup():
    """OUT-000161：服务面通用启动面（agent）。

    - agent 只在**已发现 presets** 中选择；未知 preset fail-visible；
    - prompt_mode 已删除（0.46——身份固定 system）；
    - 不传 agent 时保持既有默认 code 行为。
    """
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    preset_dir = work / ".deeparche" / "agents" / "reviewer"
    preset_dir.mkdir(parents=True)
    (preset_dir / "agent.toml").write_text(
        '[agent]\nname = "reviewer"\ndescription = "审计"\n'
        'mode = "all"\n', encoding="utf-8")
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False,
                                agent="reviewer")
            assert rt.agent == "reviewer"
            assert rt.assembly.default_preset.name == "reviewer"
            assert rt.assembly.start_preset.name == "reviewer"
            assert rt.session.checkpoint.get("agent") == "reviewer"
            assert rt.assembly.agent_prompt_text
            rt.close()

            # 不传 agent：既有默认行为不变（code）
            rt2 = ProductRuntime(provider="fake", api_key="k",
                                 work_dir=str(work),
                                 sandbox_mode="passthrough", load_env=False)
            assert rt2.assembly.start_preset.name == "code"
            rt2.close()

            try:
                ProductRuntime(provider="fake", api_key="k",
                               work_dir=str(work),
                               sandbox_mode="passthrough", load_env=False,
                               agent="missing")
            except ValueError as exc:
                assert "未知 agent preset" in str(exc), exc
            else:
                raise AssertionError("未知 agent preset 应 fail-visible")
        print("✅ 服务面通用启动面（agent + 未知 preset 可见报错）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_extra_dirs_reaches_hot_reload_sources():
    """OUT-000161：extra_dirs 进入 AssemblyConfig 并交给热重载源工厂。"""
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import app as _app_mod
    from deeparche.product.orch import config as _cfg_mod

    work = _make_workdir()
    extra = work / "extra-tools"
    extra.mkdir()
    seen: list[list[str]] = []
    orig_load = _cfg_mod.load_config
    orig_sources = _app_mod._hot_reload_sources

    def _capture(tool_sources, mcp_ref, tools_cfg, work_dir, extra_dirs,
                 **kwargs):
        seen.append(list(extra_dirs))
        return {}

    def _patched_load(work_dir, *a, **k):
        return dict(orig_load(work_dir, *a, **k) or {})

    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            _cfg_mod.load_config = _patched_load
            _app_mod._hot_reload_sources = _capture
            try:
                rt = ProductRuntime(provider="fake", api_key="k",
                                    work_dir=str(work),
                                    sandbox_mode="passthrough",
                                    load_env=False,
                                    extra_dirs=[str(extra)])
                assert rt.extra_dirs == [str(extra)]
                assert seen and seen[-1] == [str(extra)], seen
                assert rt.assembly.components.hot_reload_manager is not None
                rt.close()
            finally:
                _cfg_mod.load_config = orig_load
                _app_mod._hot_reload_sources = orig_sources
        print("✅ extra_dirs 进入装配热重载源工厂")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_display_runtime_owner_lifecycle():
    """RuntimeOwner：open/close/get/list/rebind/同键 existing/generation。"""
    from deeparche.product.api import (
        RuntimeOwner, SessionNotOpen, SessionRef, StaleGeneration,
    )

    work = _make_workdir()
    ref = SessionRef(str(work), "sess-owner", 1)
    target_ref = SessionRef(str(work), "sess-target", 1)

    class _FakeRT:
        def __init__(self, r):
            self.work_dir = r.work_dir
            self.session_id = r.session_id
            self.generation = r.generation or 1
            self.detached = 0
            self.closed = False
            self._atts = {}

        def detach_all(self):
            self.detached += 1
            self._atts.clear()

        def close(self):
            self.closed = True

        def get_attachment(self, aid):
            return self._atts.get(aid)

        def attach(self, role="controller", after_seq=0):
            from deeparche.product.api import Attachment
            aid = f"att-{len(self._atts)}"
            a = Attachment(aid, ref if self.session_id == ref.session_id
                           else target_ref, role,
                           f"lease-{aid}" if role == "controller" else None,
                           after_seq)
            self._atts[aid] = a
            return a

        def detach(self, aid):
            self._atts.pop(aid, None)

    owner = RuntimeOwner(runtime_factory=lambda r: _FakeRT(r))
    first = owner.open(ref)
    assert first.created is True
    same = owner.open(SessionRef(str(work), "sess-owner", 1))
    assert same.created is False and same.runtime is first.runtime
    try:
        owner.open(SessionRef(str(work), "sess-owner", 2))
        assert False, "generation 不匹配应拒绝"
    except StaleGeneration:
        pass
    assert owner.get(SessionRef(str(work), "sess-owner", 1)) is first.runtime
    try:
        owner.get(SessionRef(str(work), "sess-missing", 1))
        assert False, "未 open 的 session 应抛 SessionNotOpen"
    except SessionNotOpen:
        pass
    assert owner.list_sessions(str(work))[0]["session_id"] == "sess-owner"
    try:
        owner.close(SessionRef(str(work), "sess-owner", 99))
        assert False, "stale generation close 应拒绝"
    except StaleGeneration:
        pass
    second = owner.open(target_ref)
    a = first.runtime.attach("controller")
    b = owner.rebind(a.attachment_id, target_ref)
    assert b.session_ref.session_id == "sess-target"
    assert second.runtime.get_attachment(b.attachment_id) is b
    assert first.runtime.get_attachment(a.attachment_id) is None
    owner.close(ref)
    assert first.runtime.detached == 1
    assert first.runtime.closed is True
    # 进程重启/新 owner：旧 attachment 不复活
    owner2 = RuntimeOwner(runtime_factory=lambda r: _FakeRT(r))
    fresh = owner2.open(ref)
    assert fresh.runtime.get_attachment(a.attachment_id) is None
    owner2.close(ref)
    # CLI 不 import 展示面 owner/attach
    cli_src = (code_dir / "deeparche" / "product" / "cli" / "main.py").read_text(
        encoding="utf-8")
    assert "RuntimeOwner" not in cli_src
    print("✅ RuntimeOwner（existing/generation/rebind/close/CLI 隔离）")


def test_display_attachment_events_and_permissions():
    """ProductRuntime attach/lease/events_since/snapshot/observer 写拒绝。"""
    from deeparche.product.api import (
        AttachmentError, AttachConflict, PermissionDenied, ProductRuntime,
    )

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            try:
                ctrl = rt.attach("controller", after_seq=0)
                assert ctrl.role == "controller" and ctrl.lease_id
                try:
                    rt.attach("controller")
                    assert False, "第二 controller 应冲突"
                except AttachConflict:
                    pass
                obs = rt.attach("observer", after_seq=0)
                assert obs.role == "observer" and obs.lease_id is None
                try:
                    rt.submit(obs.attachment_id, "user_text", {"task": "x"})
                    assert False, "observer 写应拒绝"
                except PermissionDenied:
                    pass
                try:
                    rt.execute_command(obs.attachment_id, "/sessions")
                    assert False, "observer 命令应拒绝"
                except PermissionDenied:
                    pass
                for call in (
                    lambda: rt.events_since("missing-att", 0),
                    lambda: rt.session_snapshot("missing-att"),
                    lambda: rt.queue_page("missing-att"),
                ):
                    try:
                        call()
                        assert False, "无效 attachment 读取应拒绝"
                    except AttachmentError:
                        pass
                assert rt.execute_command(ctrl.attachment_id, "/max-turns 7")

                rt.run("执行一个命令", on_approval=lambda info: "approve")
                # 2026-12-14（公网 CI cursor 竞态）：`run` 返回后，回合边界
                # drain 与 auto-title 后台线程仍会异步追加 notice/
                # sys_request/sys_model_result 等事件。先排空后台再读取，
                # 保证 snapshot 与 events_since 处于同一读取点；不再拿
                # snapshot 之前预读取的旧 tail 做跨时刻相等比较。
                rt.flush_boundary()
                from deeparche.product.orch import auto_title as _auto_title
                _auto_title._flush_pending_titles()
                rt.components.context.flush_event_journal()
                batch = rt.events_since(ctrl.attachment_id, 0, limit=1)
                assert batch.items, "run 后应有 EventEnvelope"
                assert batch.items[0].session_ref.session_id == rt.session_id
                assert batch.items[0].seq >= 1
                assert batch.page.next_cursor.value == batch.items[-1].seq
                assert batch.page.truncated is False
                from deeparche.orch.transcript import DisplayProjector
                # Phase 5a：snapshot.transcript 是尾页；旧页走 history_page。
                import deeparche.orch.event_journal as journal_mod
                original = journal_mod.load_events

                def _no_load_events(*args, **kwargs):
                    raise AssertionError(
                        "session_snapshot/events_since 调用了 load_events")

                journal_mod.load_events = _no_load_events
                try:
                    snap = rt.session_snapshot(ctrl.attachment_id)
                    # 同一读取点：snapshot 后立刻 fresh 全量读，cursor 与
                    # transcript 期望均来自这一份 fresh 事件流。
                    window_batch = rt.events_since(
                        ctrl.attachment_id, 0, limit=2000)
                    assert window_batch.page.has_more is False
                    assert not hasattr(snap, "version")
                    # cursor 是页内最新选中 unit 的 end_seq；latest_seq 是
                    # journal 最新事件 seq（尾部可有非展示事件）。
                    assert snap.latest_seq == window_batch.items[-1].seq, (
                        snap.latest_seq)
                    seq_by_id = {ev.event_id: ev.seq
                                 for ev in window_batch.items}
                    last_record = (
                        snap.state["transcript"].units[-1].records[-1])
                    assert snap.cursor == seq_by_id[last_record.event_id], (
                        snap.cursor, last_record.event_id)
                    assert isinstance(snap.state, dict)
                    assert snap.has_more is (snap.before_cursor is not None)
                    expected = [r.to_dict()
                                for r in DisplayProjector.project(
                                    window_batch.items)]
                    collected = list(snap.state["transcript"].records)
                    cursor = snap.before_cursor
                    while cursor is not None:
                        page = rt.history_page(
                            ctrl.attachment_id, cursor=cursor, limit=50)
                        collected = page.records + collected
                        cursor = page.before_cursor
                    assert [
                        record.to_dict() for record in collected
                    ] == expected, "尾页+历史页拼接与全量不一致"
                finally:
                    journal_mod.load_events = original
                moved = rt.transfer_controller(
                    ctrl.attachment_id, obs.attachment_id,
                    keep_as_observer=True)
                assert moved.role == "controller"
                assert rt.get_attachment(ctrl.attachment_id).role == "observer"
                rt.detach(moved.attachment_id)
                rt.detach(ctrl.attachment_id)
            finally:
                rt.close()
        print("✅ display attach/lease/events_since/snapshot/observer 权限")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_approval_api_local_bus_contract():
    """API 只读 pending/decide：local + deferred（同一 ScopedApprovalPending）。"""
    from deeparche.product.api import PermissionDenied, ProductRuntime
    from deeparche.product.orch.approval import audit_path
    from deeparche.product.orch.approval_api import (
        FileApprovalBus, KIND_COMMAND, TIMEOUT,
    )

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), load_env=False,
                                sandbox_mode="passthrough")
            try:
                ctrl = rt.attach("controller")
                obs = rt.attach("observer")
                service = rt.loop.approval
                # local pending 由 loop/ApprovalPort 创建，API 不造单。
                ticket = service.request(
                    session_id=rt.session_id, call_id="local-1",
                    tool_name="/x", args={}, requester="main",
                    reason="确认？", kind=KIND_COMMAND)
                rows = rt.approvals(ctrl.attachment_id)["items"]
                assert len(rows) == 1, rows
                row = rows[0]
                assert row["request_id"] == ticket.request_id
                assert row["presenter"] == "local"
                assert row["effective_presenter"] == "local"
                assert row["approval_source"] == "local"
                assert row["can_decide"] is True
                assert row["timeout_s"] is None
                assert rt.approvals(
                    obs.attachment_id)["items"][0]["can_decide"] is False
                try:
                    rt.decide_approval(obs.attachment_id, ticket.request_id,
                                       "allow")
                    assert False, "observer 不可 decide"
                except PermissionDenied:
                    pass
                rejected = rt.decide_approval(
                    ctrl.attachment_id, ticket.request_id, "remember")
                assert rejected["accepted"] is False and "remember" in rejected["reason"]
                ok = rt.decide_approval(
                    ctrl.attachment_id, ticket.request_id, "allow")
                assert ok["accepted"] is True and ok["decision"] == "approve"
                assert ok["presenter"] == "local"
                assert rt.approvals(ctrl.attachment_id)["items"] == []

                # timeout_s 生效：同一 service terminal 写 timeout。
                import time
                timeout_ticket = service.request(
                    session_id=rt.session_id, call_id="timeout-1",
                    tool_name="/timeout", args={}, requester="main",
                    reason="超时", kind=KIND_COMMAND, timeout_s=0.05)
                for _ in range(100):
                    if not rt.approvals(ctrl.attachment_id)["items"]:
                        break
                    time.sleep(0.02)
                timeout_events = [
                    e for e in rt.context.events
                    if getattr(e, "kind", "") == "sys_approval"
                    and e.payload.get("request_id") == timeout_ticket.request_id
                ]
                assert [e.payload.get("status") for e in timeout_events] == [
                    "requested", "timeout"], timeout_events
                assert rt.approvals(ctrl.attachment_id)["items"] == []
                # timeout 终态在定时器线程写入 audit（pending 先移除、audit
                # 后落盘）——并行全量调度下需有界等待投影就绪，不降低断言。
                audit_lines: list[str] = []
                for _ in range(200):
                    try:
                        audit_lines = audit_path(str(work)).read_text(
                            encoding="utf-8").splitlines()
                    except FileNotFoundError:
                        audit_lines = []
                    if any(timeout_ticket.request_id in ln
                           for ln in audit_lines):
                        break
                    time.sleep(0.01)
                assert any(timeout_ticket.request_id in ln for ln in audit_lines), \
                    audit_lines

                # deferred：service.request 建 canonical request；bus 只 publish。
                deferred_ticket = service.request(
                    session_id=rt.session_id, call_id="deferred-1",
                    tool_name="/y", args={}, requester="main",
                    reason="外部确认", kind=KIND_COMMAND)
                deferred = service.get_pending(deferred_ticket.request_id)
                assert deferred is not None
                FileApprovalBus(str(work)).publish(deferred)
                rows = rt.approvals(ctrl.attachment_id)["items"]
                assert len(rows) == 1, rows
                assert rows[0]["request_id"] == deferred.request_id
                assert rows[0]["presenter"] == "bus"
                assert rows[0]["effective_presenter"] == "bus"
                assert rows[0]["approval_source"] == "bus"
                dec = rt.decide_approval(
                    ctrl.attachment_id, deferred.request_id, "deny")
                assert dec["accepted"] is True and dec["presenter"] == "bus"
                assert FileApprovalBus(str(work)).get_decision(
                    deferred.request_id).decision == "deny"
                # 同一 owner 写 requested + terminal；bus 不是终态来源。
                events = [
                    e for e in rt.context.events
                    if getattr(e, "kind", "") == "sys_approval"
                    and e.payload.get("request_id") == deferred.request_id
                ]
                assert [e.payload.get("status") for e in events] == [
                    "requested", "denied"], events
                audit_text = audit_path(str(work)).read_text(encoding="utf-8")
                audit_lines = [ln for ln in audit_text.splitlines()
                               if deferred.request_id in ln]
                assert len(audit_lines) == 1, audit_text
                # 重复 decide 不产生第二个 terminal/audit。
                again = rt.decide_approval(
                    ctrl.attachment_id, deferred.request_id, "allow")
                assert again["accepted"] is False
                assert len([e for e in rt.context.events
                            if getattr(e, "kind", "") == "sys_approval"
                            and e.payload.get("request_id")
                            == deferred.request_id]) == 2
                assert len([ln for ln in audit_path(str(work)).read_text(
                    encoding="utf-8").splitlines()
                    if deferred.request_id in ln]) == 1
                assert rt.approvals(ctrl.attachment_id)["items"] == []

                # deferred + timeout_s：transport 落 timeout，service 写终态。
                deferred_timeout_ticket = service.request(
                    session_id=rt.session_id, call_id="deferred-timeout",
                    tool_name="/yt", args={}, requester="main",
                    reason="外部超时", kind=KIND_COMMAND, timeout_s=0.05)
                deferred_timeout = service.get_pending(
                    deferred_timeout_ticket.request_id)
                assert deferred_timeout is not None
                FileApprovalBus(str(work)).publish(deferred_timeout)
                for _ in range(100):
                    if not rt.approvals(ctrl.attachment_id)["items"]:
                        break
                    time.sleep(0.02)
                assert FileApprovalBus(str(work)).get_decision(
                    deferred_timeout.request_id).decision == TIMEOUT
                timeout_term = [
                    e for e in rt.context.events
                    if getattr(e, "kind", "") == "sys_approval"
                    and e.payload.get("request_id")
                    == deferred_timeout.request_id
                ]
                assert [e.payload.get("status") for e in timeout_term] == [
                    "requested", "timeout"], timeout_term
            finally:
                rt.close()
        print("✅ API approval：local/deferred 同 owner；EventLog/audit 单线")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_attachment_generation_lifecycle():
    """resume/reload 递增 generation，旧 attachment 不可读写新 session。"""
    from deeparche.product.api import (
        ProductRuntime, StaleGeneration,
    )

    work = _make_workdir()
    next_work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work), load_env=False,
                                sandbox_mode="passthrough")
            try:
                rt.run("建立会话事件", on_approval=lambda info: "approve")
                sid = rt.session_id
                old = rt.attach("controller")
                old_gen = rt.generation
                assert old.session_ref.generation == old_gen

                rt.resume(sid)
                assert rt.generation == old_gen + 1
                for call in (
                    lambda: rt.events_since(old.attachment_id, 0),
                    lambda: rt.session_snapshot(old.attachment_id),
                    lambda: rt.queue_page(old.attachment_id),
                    lambda: rt.submit(old.attachment_id, "user_text",
                                      {"task": "stale"}),
                    lambda: rt.execute_command(old.attachment_id, "/sessions"),
                ):
                    try:
                        call()
                        assert False, "旧 attachment 跨 generation 应拒绝"
                    except StaleGeneration:
                        pass
                fresh = rt.attach("controller")
                assert fresh.session_ref.generation == rt.generation
                batch = rt.events_since(fresh.attachment_id, 0, limit=1)
                assert all(e.session_ref == fresh.session_ref
                           for e in batch.items)

                old_fresh = fresh
                old_reload_gen = rt.generation
                from deeparche.product.orch.workspaces import add_workspace
                add_workspace(str(next_work))
                rt.reload_workspace(str(next_work))
                assert rt.generation == old_reload_gen + 1
                try:
                    rt.events_since(old_fresh.attachment_id, 0)
                    assert False, "reload 后旧 attachment 应拒绝"
                except StaleGeneration:
                    pass
                assert rt.attach("controller").session_ref.session_id == rt.session_id
            finally:
                rt.close()
        print("✅ attachment generation：resume/reload 失效旧 ref，events 用当前 session_ref")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_resume_windowed_messages_tail_and_history_page():
    """Phase 3b：窗口化 resume 的 messages_log 只装尾页；旧页走 history_page。"""
    import json

    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn, Usage
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    def _canon(messages):
        return json.dumps(messages, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))

    def _contents(page):
        out = []
        for rec in page.records:
            payload = rec.to_dict().get("payload") or {}
            turn = payload.get("turn") or {}
            for part in turn.get("parts") or []:
                if part.get("type") == "text":
                    out.append(str(part.get("text") or ""))
        return out

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            sid = "win-resume"
            store = make_session_store(sessions_dir(work))
            ctx = ContextManager("SYS")
            journal = store.open_journal(sid)
            ctx.attach_event_journal(journal)
            ctx.ensure_epoch("SYS", [])
            user_ids: dict[str, str] = {}
            for i in range(70):
                ctx.add_user(f"u{i}")
                user_ids[f"u{i}"] = str(ctx.turns[-1].event_id)
                ctx.add_assistant(
                    Turn(role="assistant",
                         parts=[Part(type="text", text=f"a{i}")]),
                    usage=Usage(input_tokens=100 + i, output_tokens=1))
            ctx.build_request(mark_sent=True)
            ctx.mark_delivered()
            ctx.apply_compaction({
                "summary": "SUM", "source": "model", "index": 1,
                "tail_start_id": user_ids["u60"],
                "pinned_ids": [user_ids["u0"]], "prefix_ids": [],
            })
            before = _canon(ctx.build_messages(mark_sent=False))
            ledger = ctx.export_usage()
            ctx.flush_event_journal()
            journal.close()
            store.save_index(
                sid, system_prompt="SYS",
                system_spec=prompt_spec_dict("SYS"),
                cost_data={}, checkpoint={"usage_ledger": ledger},
                message_count=141, count_is_estimate=False)

            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                session_id=sid, sandbox_mode="passthrough", load_env=False)
            try:
                assert rt.session_id == sid
                assert rt.context.context_window is not None
                # A7：load_window.transcript 是 orch 内部中性窗口/尾页，
                # 不是公共完整历史；完整历史只走 history_page。
                loaded = store.load_window(sid)
                assert loaded is not None and loaded["windowed"] is True
                assert loaded.get("branch") is None
                assert 0 < len(loaded["transcript"]) < 141, \
                    len(loaded["transcript"])
                loaded["event_archive"].close()
                contents = [str(m.get("content") or "")
                            for m in rt.messages_log]
                assert "u69" in contents and "u0" not in contents, contents[:5]
                assert len(rt.messages_log) < 141, len(rt.messages_log)
                assert (_canon(rt.context.build_messages(mark_sent=False))
                        == before)

                att = rt.attach("controller")
                page = rt.history_page(att.attachment_id, limit=20)
                seen: list[str] = []
                while page.records:
                    seen.extend(_contents(page))
                    if page.before_cursor is None:
                        break
                    page = rt.history_page(
                        att.attachment_id, cursor=page.before_cursor,
                        limit=20)
                assert "u0" in seen, "历史页应可读取折叠前事件"
                assert "u69" in seen, "历史页应包含尾页事件"
            finally:
                rt.close()
        print("✅ 窗口化 resume：messages_log 尾页 + history_page 读旧页")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_session_snapshot_tail_and_events_since_cursor():
    """Phase 5a：snapshot 尾页 + history_page 拼接 == 全量；events_since 页游标。"""
    import deeparche.orch.event_journal as journal_mod
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            sid = "win-snapshot"
            store = make_session_store(sessions_dir(work))
            ctx = ContextManager("SYS")
            journal = store.open_journal(sid)
            ctx.attach_event_journal(journal)
            ctx.ensure_epoch("SYS", [])
            for i in range(120):
                ctx.add_user(f"u{i}")
                ctx.add_assistant(
                    Turn(role="assistant",
                         parts=[Part(type="text", text=f"a{i}")]))
            ctx.flush_event_journal()
            journal.close()
            store.save_index(
                sid, system_prompt="SYS",
                system_spec=prompt_spec_dict("SYS"),
                cost_data={}, checkpoint={"usage_ledger": ctx.export_usage()},
                message_count=240, count_is_estimate=False)
            _ro = store.open_journal(sid, read_only=True)
            try:
                events = list(_ro.iter_events())
            finally:
                _ro.close()
            expected = [r.to_dict()
                        for r in DisplayProjector.project(events)]
            expected_seqs = [int(e["seq"]) for e in events]

            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                session_id=sid, sandbox_mode="passthrough", load_env=False)
            try:
                att = rt.attach("controller")
                original = journal_mod.load_events

                def _no_load_events(*args, **kwargs):
                    raise AssertionError(
                        "session_snapshot/events_since/history_page "
                        "调用了 load_events")

                journal_mod.load_events = _no_load_events
                try:
                    snap = rt.session_snapshot(att.attachment_id)
                    snap_page = snap.state["transcript"]
                    tail = list(snap_page.records)
                    assert snap.cursor == expected_seqs[-1], snap.cursor
                    # 默认尾页最多 20 个完整 unit；更多旧页经 cursor 续读。
                    assert snap.has_more is True
                    assert snap.before_cursor is not None
                    assert len(snap_page.units) == 20, len(snap_page.units)
                    collected = list(tail)
                    cursor = snap.before_cursor
                    while cursor is not None:
                        page = rt.history_page(
                            att.attachment_id, cursor=cursor, limit=25)
                        collected = page.records + collected
                        cursor = page.before_cursor
                    assert [
                        record.to_dict() for record in collected
                    ] == expected, "尾页+历史页拼接与全量不一致"

                    got: list[int] = []
                    cursor = 0
                    truncated_any = False
                    while True:
                        batch = rt.events_since(
                            att.attachment_id, cursor, limit=37)
                        got.extend(e.seq for e in batch.items)
                        truncated_any = truncated_any or batch.page.truncated
                        if not batch.page.has_more:
                            assert batch.page.next_cursor is None
                            break
                        assert batch.page.next_cursor is not None
                        cursor = batch.page.next_cursor.value
                    assert got == expected_seqs
                    assert truncated_any is False
                    beyond = rt.events_since(
                        att.attachment_id, expected_seqs[-1], limit=10)
                    assert beyond.items == ()
                    assert beyond.page.next_cursor is None
                    assert beyond.page.has_more is False
                finally:
                    journal_mod.load_events = original
            finally:
                rt.close()
        print("✅ snapshot 尾页+history 拼接；events_since 游标/无 load_events")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_display_page_config_wiring():
    """[display] 页大小/缓存页数 → TranscriptWindow / history_page / Snapshot。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import Part, Turn
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch.config import load_config, resolve_session_config
    from deeparche.product.orch.paths import sessions_dir
    from deeparche.product.orch.session_store import make_session_store

    work = _make_workdir()
    write_config(work, "deeparche.toml",
                 _TOML + "\n[display]\n"
                 "event_page_size = 37\n"
                 "event_page_cache_pages = 2\n",
                 encoding="utf-8")
    next_work = _make_workdir()
    write_config(next_work, "deeparche.toml",
                 _TOML + "\n[display]\n"
                 "event_page_size = 11\n"
                 "event_page_cache_pages = 4\n",
                 encoding="utf-8")

    sid = "page-config"
    store = make_session_store(sessions_dir(work))
    ctx = ContextManager("SYS")
    journal = store.open_journal(sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    for i in range(64):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(
            Turn(role="assistant",
                 parts=[Part(type="text", text=f"a{i}")]))
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint={"usage_ledger": ctx.export_usage()},
        message_count=128, count_is_estimate=False)

    # A4：display.event_page_size=37 只影响 ProductRuntime 展示页；
    # SessionStore.load_window 的模型窗口返回完整当前事件投影（128），
    # 不得被 display 页预算截断。
    loaded = store.load_window(sid)
    assert loaded is not None
    assert loaded["windowed"] is False
    assert len(loaded["transcript"]) == 128, len(loaded["transcript"])
    loaded["event_archive"].close()

    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                session_id=sid, sandbox_mode="passthrough", load_env=False)
            try:
                assert rt._display_page_size == 37
                assert rt._display_page_cache_pages == 2
                window = rt._display_window()
                assert window._page_events == 37
                assert window._max_cached_pages == 2

                att = rt.attach("controller")
                tail = rt.history_page(att.attachment_id, limit=100)
                # 64 个完整 unit 全部返回（limit=100）；event_page_size
                # 只是内部扫描页大小。
                assert len(tail.units) == 64, len(tail.units)
                assert len(tail.records) == 128, len(tail.records)
                assert tail.has_more is False and tail.before_cursor is None
                snap = rt.session_snapshot(att.attachment_id)
                snap_page = snap.state["transcript"]
                default_page = rt.history_page(att.attachment_id)
                assert snap_page.records == default_page.records
                assert snap.has_more is True
                assert len(snap_page.units) == 20

                small = rt.history_page(att.attachment_id, limit=7)
                assert len(small.units) == 7
                assert small.records == tail.records[-14:]
                assert small.has_more is True

                # 配置写回/读取：写入后由会话解析器读回（运行期不自动重装配）。
                res = rt.config_set("display.event_page_size", 55)
                assert res["verified"] is True, res
                assert rt.config_get("display.event_page_size")["value"] == 55
                s = resolve_session_config(load_config(str(work)))
                assert s.display_event_page_size == 55
                assert s.display_event_page_cache_pages == 2

                # 工作区重装配：配置值随新工作区更新。
                from deeparche.product.orch.workspaces import add_workspace
                add_workspace(str(next_work))
                rt.reload_workspace(str(next_work))
                assert rt._display_page_size == 11
                assert rt._display_page_cache_pages == 4
                new_window = rt._display_window()
                assert new_window._page_events == 11
                assert new_window._max_cached_pages == 4
            finally:
                rt.close()
        print("✅ [display] 页大小/缓存 → history_page/Snapshot/重装配")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_continuation_notice_visible_before_sleep():
    """R4b（2026-12-08）：续跑 `⏱` 提示必须在 interval 睡眠**之前**可见。

    缺陷（REVIEW-000656 FAIL）：`turn.stream` 只有 `emit`（回合边界行——CLI
    收尾才打印）；运行时的 on_notice 也写进同一通道 ⇒ 提示在睡眠结束后才
    出现，用户看到"卡住 N 秒后突然出提示"。修法：运行时优先用 payload
    `notice` 即时回调（`emit` 仅兜底），时序保证 = on_notice 先于 sleep。

    断言：交错序列 `["notice", "slept"]`——只有先回调后睡眠才成立；来源用
    探针 provider（interval_s>0，只请求一次），回合输入 source="cli"（交互
    来源 ⇒ interval_wait=True）。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import continuation as _cont

    class _IntervalProvider:
        def __init__(self) -> None:
            self.calls = 0

        def next_continuation(self, *, work_dir, context, session_id="",
                              cost_total=None, inject_messages=None):
            self.calls += 1
            if self.calls > 1:
                return None
            return _cont.Continuation(
                source="probe", text="[探针续跑段]", reason="探针节奏",
                interval_s=1.0, user_input="继续推进")

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    order: list[str] = []
    import time as _time
    orig_sleep = _time.sleep

    def _sleep_probe(seconds: float) -> None:
        """只记录 continuation 的 interval sleep；其余调用保持真实等待。"""
        caller = sys._getframe(1)
        if caller.f_globals.get("__name__") == "deeparche.product.orch.continuation":
            order.append("slept")
        else:
            orig_sleep(seconds)

    _cont.register_provider("probe", _IntervalProvider())
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            emitted: list[str] = []
            _time.sleep = _sleep_probe
            try:
                accepted = rt.input_queue.enqueue(
                    "user_text",
                    {"task": "一轮", "source": "cli",
                     "emit": lambda t, lv="info": emitted.append(t),
                     "notice": lambda t, lv="info": (
                         order.append("notice"), emitted.append(t))},
                    source="cli")
                assert accepted.accepted, accepted
                rt.input_queue.process_until(accepted.item_id)
            finally:
                _time.sleep = orig_sleep
            assert "slept" in order, order
            assert order.index("notice") < order.index("slept"), order
            assert any("⏱" in t and "1s 后继续" in t for t in emitted), emitted
            rt.close()
        print("✅ 续跑 ⏱ 提示在 interval 睡眠之前可见（notice 即时通道）")
    finally:
        _cont.unregister_provider("probe")
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_continuation_boundary_flush_before_prompt_visible():
    """R4b（2026-12-08）：空闲期 `flush_boundary()` 在下一提示前可取走边界行。

    旧 CLI 在每个输入提示前 `_drain_background_events`（后台结果/能力变更
    立即展示）；R4 只剩回合内收口 ⇒ 空闲期后台结果要等下一次回合结束才
    出现。修法：运行时暴露**幂等** `flush_boundary()`（复用
    `flush_turn_boundary` 单源），交互面提示前调用。

    断言：① 首次调用返回后台行并注入上下文；② 第二次为空（幂等——
    不重复通知/注入）。
    """
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            runner = getattr(rt.assembly, "background_runner", None)
            assert runner is not None, "服务面应有后台容器"
            # 与真实 runner 一致：drain 取走即清空（第二次为空 ⇒ 幂等可验）
            drained: list[str] = ["空闲期后台完成：PROBE-BG"]

            def _drain_once() -> list[str]:
                taken = list(drained)
                drained.clear()
                return taken

            runner.drain_results = _drain_once
            rows = rt.flush_boundary()
            assert any("PROBE-BG" in text for _kind, text in rows), rows
            contents = [str(m.get("content") or "") for m in rt.messages_log]
            assert any("PROBE-BG" in c and 'kind="background"' in c
                       for c in contents), \
                f"空闲期边界行未落盘/注入（resume 后丢失）：{contents[-3:]}"
            assert rt.flush_boundary() == [], "flush_boundary 必须幂等"
            rt.close()
        print("✅ 空闲期 flush_boundary 可取走边界行且幂等（提示前 drain 单源）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_task_source_no_continuation_no_interval_no_pending():
    """P0-2（R4c）：`source="task"` 回合不得续跑/间隔睡眠/入队 continuation。

    旧 CLI `tasks.py::_run_task` 直接 `run_turn` 后退出：不问来源、不睡眠、
    不入队续跑条目。新 `--task` 曾用 `source="cli"` ⇒ 运行时无条件
    `next_turn_input(interval_wait=True)` + `enqueue(source="continuation")`
    ⇒ task 睡眠并留下 pending（可能被后续 REPL `_maybe_continue` 消费成
    非预期回合）。修法：task 来源在运行时提前返回（同一 loop，无第二
    executor）；即时 notice 不受影响。
    """
    import time as _time

    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import continuation as _cont

    class _AlwaysProvider:
        def __init__(self) -> None:
            self.calls = 0

        def next_continuation(self, *, work_dir, context, session_id="",
                              cost_total=None, inject_messages=None):
            self.calls += 1
            return _cont.Continuation(
                source="probe", text="[探针续跑段]", reason="探针节奏",
                interval_s=5.0, user_input="继续推进")

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    provider = _AlwaysProvider()
    _cont.register_provider("probe", provider)
    notices: list[str] = []
    orig_sleep = _time.sleep

    def _fake_sleep(seconds: float) -> None:
        raise AssertionError(f"task 回合不得 interval 睡眠：{seconds}")

    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            _time.sleep = _fake_sleep
            try:
                accepted = rt.input_queue.enqueue(
                    "user_text",
                    {"task": "一次任务", "source": "task",
                     "emit": lambda t, lv="info": notices.append(t),
                     "notice": lambda t, lv="info": notices.append(t)},
                    source="task")
                assert accepted.accepted, accepted
                rt.input_queue.process_until(accepted.item_id)
            finally:
                _time.sleep = orig_sleep
            assert provider.calls == 0, \
                f"task 回合不得询问续跑来源：{provider.calls}"
            pending = list(rt.input_queue.list_pending())
            assert not any(p.get("source") == "continuation"
                           for p in pending), \
                f"task 回合不得入队 continuation：{pending}"
            assert not any("⏱" in t for t in notices), notices
            rt.close()
        print("✅ task 回合不续跑/不睡眠/不留 pending continuation")
    finally:
        _cont.unregister_provider("probe")
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_cli_source_does_not_double_notify_user_activity():
    """P0-1（R4c）：运行时**不再**按 `source="cli"` 通知用户活动。

    B7 单次来源在 CLI 输入后统一通知（`repl._notify_user_activity`）；
    运行时若同时通知 ⇒ 来源两次暂停/两行提示。用探针来源锁住
    `notify_user_activity` 的调用次数（cli 回合 = 0）。
    """
    from deeparche.product.api import ProductRuntime
    from deeparche.product.orch import continuation as _cont

    class _ActivityProvider:
        def __init__(self) -> None:
            self.activity = 0

        def on_user_activity(self, *, work_dir, context, session_id="",
                             cost_total=None, reason=""):
            self.activity += 1
            return "CAPTURE-ACTIVITY"

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    provider = _ActivityProvider()
    _cont.register_provider("probe", provider)
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            accepted = rt.input_queue.enqueue(
                "user_text", {"task": "一轮", "source": "cli"}, source="cli")
            assert accepted.accepted, accepted
            rt.input_queue.process_until(accepted.item_id)
            assert provider.activity == 0, \
                f"运行时不得重复通知 cli 回合（CLI 已通知一次）：" \
                f"{provider.activity}"
            rt.close()
        print("✅ cli 回合仅由 CLI 侧通知一次（运行时零重复）")
    finally:
        _cont.unregister_provider("probe")
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


# ---------------------------------------------------------------------------
# StepCostView（产品层只读投影；2026-12-13 自 test_pricing 迁入）
# ---------------------------------------------------------------------------

def _step_ev(eid, seq, role, *, usage=None, steps=None, pricing=None,
             reported=None):
    payload = {"turn": {"role": role, "parts": []}}
    if usage is not None:
        payload["usage"] = usage
    if steps is not None:
        payload["step_usages"] = steps
    if pricing is not None:
        payload["step_pricing"] = pricing
    if reported is not None:
        payload["step_reported_cost"] = reported
    return {"event_id": eid, "seq": seq, "kind": "turn",
            "payload": payload, "ts": ""}


def _step_meta(eid, seq, target, *, stopped=None):
    payload = {"target_event_id": target}
    if stopped is None:
        payload["ui_ts"] = "2026-12-13T00:00:00Z"
    else:
        payload.update({"stopped": bool(stopped), "duration_ms": 1})
    return {"event_id": eid, "seq": seq, "kind": "sys_turn_meta",
            "payload": payload, "ts": ""}


def test_step_cost_view_multi_step_multi_turn_completed():
    """P1：单轮多 step / 多轮；累计 step_usages 不跨事件重复。

    assistant 事件的 step_usages 是累计列表——中间事件 a1 的 [u1] 与终态
    a2 的 [u1,u2] 不得各算一次；每轮只取最后一个带 usage 的事件。
    """
    pricing = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    u1 = Usage(input_tokens=1_000_000, output_tokens=0, calls=1)
    u2 = Usage(input_tokens=0, output_tokens=1_000_000, calls=1)
    u3 = Usage(input_tokens=3_000_000, output_tokens=0, calls=1)
    total = Usage()
    total.add(u1)
    total.add(u2)
    s1 = PricingSnapshot.capture(pricing, u1, at=1.0, provider="p", model="m")
    s2 = PricingSnapshot.capture(pricing, u2, at=2.0, provider="p", model="m")
    s3 = PricingSnapshot.capture(pricing, u3, at=3.0, provider="p", model="m")

    events = [
        _step_ev("u1", 1, "user"),
        _step_meta("m1", 2, "u1"),
        _step_ev("a1", 3, "assistant", usage=u1.to_dict(),
                 steps=[u1.to_dict()], pricing=[s1.to_dict()]),
        _step_ev("a2", 4, "assistant", usage=total.to_dict(),
                 steps=[u1.to_dict(), u2.to_dict()],
                 pricing=[s1.to_dict(), s2.to_dict()]),
        _step_meta("m2", 5, "a2", stopped=False),
        _step_ev("u2", 6, "user"),
        _step_ev("a3", 7, "assistant", usage=u3.to_dict(),
                 steps=[u3.to_dict()], pricing=[s3.to_dict()]),
        _step_meta("m3", 8, "a3", stopped=False),
    ]
    view = build_step_cost_view(events, session_id="ses-p1", limit=50)
    data = view.to_dict()
    assert data["schema"] == 1 and data["session_id"] == "ses-p1", data
    assert data["owner"] == "main" and data["partial"] is None, data
    steps = data["steps"]
    assert [s["step_id"] for s in steps] == ["a2:0", "a2:1", "a3:0"], steps
    assert [s["turn_id"] for s in steps] == ["a2", "a2", "a3"], steps
    assert [s["step_index"] for s in steps] == [0, 1, 0], steps
    assert [s["usage"]["input_tokens"] for s in steps] == [
        1_000_000, 0, 3_000_000], steps
    assert [s["total"]["amount"] for s in steps] == ["1.0", "2.0", "3.0"], steps
    assert all(s["state"] == "completed" for s in steps), steps
    assert all(s["priced"] and not s["unpriced"] for s in steps), steps
    assert all(s["pricing_snapshot"] is not None for s in steps), steps
    print("✅ P1：单轮多 step 不跨 assistant 事件重复；多轮独立")


def test_step_cost_view_partial_cancelled_no_step_old_events():
    """P1：completed/cancelled/partial/no_step；旧事件缺 pricing/step 显式。"""
    pricing = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    u = Usage(input_tokens=1_000_000, output_tokens=0, calls=1)
    snap = PricingSnapshot.capture(pricing, u, at=1.0, provider="p", model="m")
    events = [
        _step_ev("u1", 1, "user"),
        _step_ev("a1", 2, "assistant", usage=u.to_dict(),
                 steps=[u.to_dict()], pricing=[snap.to_dict()]),
        _step_meta("m1", 3, "a1", stopped=False),
        _step_ev("u2", 4, "user"),
        _step_ev("a2", 5, "assistant", usage=u.to_dict(),
                 steps=[u.to_dict()], pricing=[snap.to_dict()]),
        _step_meta("m2", 6, "a2", stopped=True),
        _step_ev("u3", 7, "user"),
        _step_ev("a3", 8, "assistant", usage=u.to_dict(),
                 steps=[u.to_dict()], pricing=[snap.to_dict()]),
    ]
    view = build_step_cost_view(events, session_id="ses-state", limit=50)
    data = view.to_dict()
    assert [s["state"] for s in data["steps"]] == [
        "completed", "cancelled", "partial"], data["steps"]
    assert [s["turn_id"] for s in data["steps"]] == ["a1", "a2", None], \
        data["steps"]
    assert data["partial"] == {
        "turn_id": None, "user_event_id": "u3",
        "assistant_event_id": "a3", "step_count": 1, "state": "partial",
    }, data["partial"]

    # no usage = no_step：仅 user 的当前轮只给 partial 元数据，不伪造 step。
    no_step = build_step_cost_view(
        events + [_step_ev("u4", 9, "user")], limit=50).to_dict()
    assert len(no_step["steps"]) == 3, no_step["steps"]
    assert no_step["partial"]["user_event_id"] == "u4", no_step["partial"]
    assert no_step["partial"]["assistant_event_id"] is None
    assert no_step["partial"]["step_count"] == 0

    # 旧事件：无 step_usages / 空列表 → 诊断且不生成 step。
    old_events = [
        _step_ev("u5", 1, "user"),
        _step_ev("a5", 2, "assistant", usage=u.to_dict()),
        _step_meta("m5", 3, "a5", stopped=False),
        _step_ev("u6", 4, "user"),
        _step_ev("a6", 5, "assistant", usage=u.to_dict(), steps=[]),
        _step_meta("m6", 6, "a6", stopped=False),
    ]
    old = build_step_cost_view(old_events, limit=50).to_dict()
    assert old["steps"] == [], old["steps"]
    kinds = [d["kind"] for d in old["diagnostics"]]
    assert kinds.count("step_usages_missing") == 1, kinds
    assert kinds.count("step_usages_empty") == 1, kinds

    # 旧事件有 step_usages 但缺 pricing：step 可见、金额 UNVERIFIED。
    no_pricing = build_step_cost_view([
        _step_ev("u7", 1, "user"),
        _step_ev("a7", 2, "assistant", usage=u.to_dict(),
                 steps=[u.to_dict()]),
        _step_meta("m7", 3, "a7", stopped=False),
    ], limit=50).to_dict()
    assert len(no_pricing["steps"]) == 1, no_pricing
    step = no_pricing["steps"][0]
    assert step["pricing_snapshot"] is None and step["total"] is None, step
    assert step["priced"] is False and step["unpriced"] is True, step
    assert step["state"] == "completed", step
    assert [d["kind"] for d in no_pricing["diagnostics"]] == [
        "pricing_missing"], no_pricing["diagnostics"]
    print("✅ P1：partial/cancelled/no_step/旧事件 UNVERIFIED（不伪造）")


def test_step_cost_view_pagination_turn_filter_owner():
    """P1：limit/before_step_id/turn_id/owner 与 event seq+step_index 排序。"""
    pricing = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    u = Usage(input_tokens=1_000_000, output_tokens=0, calls=1)
    snap = PricingSnapshot.capture(pricing, u, at=1.0, provider="p", model="m")
    events = []
    seq = 1
    for t in range(6):
        events.append(_step_ev(f"u{t}", seq, "user"))
        seq += 1
        events.append(_step_ev(
            f"a{t}", seq, "assistant", usage=u.to_dict(),
            steps=[u.to_dict()] * 10,
            pricing=[snap.to_dict()] * 10))
        seq += 1
        events.append(_step_meta(f"m{t}", seq, f"a{t}", stopped=False))
        seq += 1
    events.append(_step_ev("u-partial", seq, "user"))
    seq += 1
    events.append(_step_ev(
        "a-partial", seq, "assistant", usage=u.to_dict(),
        steps=[u.to_dict()] * 2, pricing=[snap.to_dict()] * 2))

    data = build_step_cost_view(events, limit=50).to_dict()
    assert len(data["steps"]) == 52, len(data["steps"])
    assert data["steps"][0]["step_id"] == "a1:0", data["steps"][0]
    assert data["steps"][-1]["state"] == "partial"
    assert data["next_before_step_id"] == "a0:9", data
    assert data["has_more"] is True

    older = build_step_cost_view(
        events, limit=50, before_step_id="a1:0").to_dict()
    assert len(older["steps"]) == 10, len(older["steps"])
    assert older["steps"][0]["step_id"] == "a0:0", older["steps"][0]
    assert older["steps"][-1]["step_id"] == "a0:9"
    assert older["partial"]["turn_id"] is None, older["partial"]
    assert older["next_before_step_id"] is None and older["has_more"] is False

    older_limit = build_step_cost_view(
        events, limit=3, before_step_id="a0:5").to_dict()
    assert [s["step_id"] for s in older_limit["steps"]] == [
        "a0:2", "a0:3", "a0:4"], older_limit["steps"]
    assert older_limit["next_before_step_id"] == "a0:1", older_limit

    per_turn = build_step_cost_view(events, limit=50, turn_id="a3").to_dict()
    assert len(per_turn["steps"]) == 12, len(per_turn["steps"])
    assert {s["turn_id"] for s in per_turn["steps"]} == {"a3", None}, per_turn
    assert all(s["turn_id"] != "a4" for s in per_turn["steps"])

    missing = build_step_cost_view(
        events, limit=50, turn_id="nope").to_dict()
    assert len(missing["steps"]) == 2, missing["steps"]
    assert [d["kind"] for d in missing["diagnostics"]] == [
        "turn_id_not_found"], missing["diagnostics"]

    tiny = build_step_cost_view(events, limit=5).to_dict()
    assert len(tiny["steps"]) == 7, tiny["steps"]
    assert tiny["steps"][0]["step_id"] == "a5:5", tiny["steps"][0]
    assert tiny["next_before_step_id"] == "a5:4", tiny

    unknown = build_step_cost_view(
        events, limit=50, before_step_id="missing:0").to_dict()
    assert unknown["steps"] == [], unknown["steps"]
    assert [d["kind"] for d in unknown["diagnostics"]] == [
        "before_step_id_unknown"], unknown["diagnostics"]

    owned = build_step_cost_view(
        events, limit=3, owner="subagent:sa-1").to_dict()
    assert owned["owner"] == "subagent:sa-1"
    assert all(s["owner"] == "subagent:sa-1" for s in owned["steps"])

    try:
        build_step_cost_view(events, limit=0)
    except ValueError:
        pass
    else:
        raise AssertionError("limit=0 必须 ValueError")
    print("✅ P1：limit/before/turn_id/owner 分页与排序")


def test_step_cost_view_hot_event_lookup():
    """P1：热窗口单事件投影；未命中显式诊断；不扫描历史；无效 ID 可见。"""
    import json

    from deeparche.product.orch.cost_view import build_hot_step_cost_view

    pricing = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    u1 = Usage(input_tokens=1_000_000, output_tokens=0, calls=1)
    u2 = Usage(input_tokens=0, output_tokens=1_000_000, calls=1)
    u3 = Usage(input_tokens=3_000_000, output_tokens=0, calls=1)
    u4 = Usage(input_tokens=4_000_000, output_tokens=0, calls=1)
    total = Usage()
    total.add(u1)
    total.add(u2)
    s1 = PricingSnapshot.capture(pricing, u1, at=1.0, provider="p", model="m")
    s2 = PricingSnapshot.capture(pricing, u2, at=2.0, provider="p", model="m")
    s3 = PricingSnapshot.capture(pricing, u3, at=3.0, provider="p", model="m")
    events = [
        _step_ev("u1", 1, "user"),
        _step_ev("a1", 2, "assistant", usage=u1.to_dict(),
                 steps=[u1.to_dict()], pricing=[s1.to_dict()]),
        _step_ev("a2", 3, "assistant", usage=total.to_dict(),
                 steps=[u1.to_dict(), u2.to_dict()],
                 pricing=[s1.to_dict(), s2.to_dict()]),
        _step_meta("m2", 4, "a2", stopped=False),
        _step_ev("u2", 5, "user"),
        _step_ev("a3", 6, "assistant", usage=u3.to_dict(),
                 steps=[u3.to_dict()], pricing=[s3.to_dict()]),
        _step_meta("m3", 7, "a3", stopped=True),
        _step_ev("u3", 8, "user"),
        _step_ev("a4", 9, "assistant", usage=u4.to_dict(),
                 steps=[u4.to_dict()]),
    ]

    # 命中：只投影该事件；completed state 由热窗口 meta 决定。
    hot = build_hot_step_cost_view(events, event_id="a2",
                                   session_id="ses-hot").to_dict()
    assert hot["source"] == "hot_context", hot
    assert [s["step_id"] for s in hot["steps"]] == ["a2:0", "a2:1"], hot
    assert [s["turn_id"] for s in hot["steps"]] == ["a2", "a2"], hot
    assert all(s["state"] == "completed" for s in hot["steps"]), hot
    assert hot["partial"] is None and hot["has_more"] is False, hot

    # step_index 精确过滤（单 step）。
    one = build_hot_step_cost_view(
        events, event_id="a2", step_index=1).to_dict()
    assert [s["step_id"] for s in one["steps"]] == ["a2:1"], one
    assert one["steps"][0]["usage"]["output_tokens"] == 1_000_000, one

    # 中间 assistant（无 meta）⇒ partial + 当前轮元数据。
    mid = build_hot_step_cost_view(events, event_id="a1").to_dict()
    assert [s["state"] for s in mid["steps"]] == ["partial"], mid
    assert mid["steps"][0]["turn_id"] is None, mid
    assert mid["partial"] == {
        "turn_id": None, "user_event_id": "u1",
        "assistant_event_id": "a1", "step_count": 1, "state": "partial",
    }, mid["partial"]

    # stopped meta ⇒ cancelled（不伪造 completed）。
    cancelled = build_hot_step_cost_view(events, event_id="a3").to_dict()
    assert [s["state"] for s in cancelled["steps"]] == ["cancelled"], cancelled
    assert cancelled["steps"][0]["turn_id"] == "a3", cancelled

    # 缺 pricing ⇒ UNVERIFIED（可见但不伪造金额）。
    unpriced = build_hot_step_cost_view(events, event_id="a4").to_dict()
    step = unpriced["steps"][0]
    assert step["pricing_snapshot"] is None and step["total"] is None, step
    assert step["unpriced"] is True and step["state"] == "partial", step
    assert [d["kind"] for d in unpriced["diagnostics"]] == [
        "pricing_missing"], unpriced

    # 不在热窗口：显式诊断 + 空 steps；即使事件在别的历史页存在也不回退扫描。
    miss = build_hot_step_cost_view(
        events[4:], event_id="a2").to_dict()
    assert miss["steps"] == [] and miss["source"] == "hot_context", miss
    assert [d["kind"] for d in miss["diagnostics"]] == [
        "not_in_hot_context"], miss

    # 命中热窗口但不是 assistant turn 事件。
    not_assistant = build_hot_step_cost_view(events, event_id="u1").to_dict()
    assert not_assistant["steps"] == [], not_assistant
    assert [d["kind"] for d in not_assistant["diagnostics"]] == [
        "not_assistant_event"], not_assistant

    # step_index 不在事件内：显式诊断，不伪造。
    missing_step = build_hot_step_cost_view(
        events, event_id="a2", step_index=9).to_dict()
    assert missing_step["steps"] == [], missing_step
    assert [d["kind"] for d in missing_step["diagnostics"]] == [
        "step_index_not_found"], missing_step

    # 只读/JSON：输入事件不被改写，结果可序列化。
    before = [dict(ev) for ev in events]
    json.dumps(hot)
    assert events == before

    for bad_event in ("", None):
        try:
            build_hot_step_cost_view(events, event_id=bad_event)
        except (ValueError, TypeError):
            pass
        else:
            raise AssertionError("非法 event_id 必须失败")
    for bad_index in (-1, True):
        try:
            build_hot_step_cost_view(events, event_id="a2",
                                     step_index=bad_index)
        except (ValueError, TypeError):
            pass
        else:
            raise AssertionError("非法 step_index 必须失败")
    print("✅ P1：hot 单事件投影 + 未命中诊断 + partial/cancelled/UNVERIFIED")


def test_product_runtime_root_owner_stable_and_owner_bound_leases():
    """OUT-000875 C1：ProductRuntime root owner 单实例稳定、命令上下文注入同一
    token；首轮 ensure 用 root owner 取得；异 owner busy/错 owner release 可见；
    新 root 实例独立新 owner。"""
    from deeparche.orch.session_lock import SessionBusy, WriterOwnerMismatch
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    owner1 = ""
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                sandbox_mode="passthrough", load_env=False)
            try:
                owner1 = rt._writer_owner()
                assert owner1.startswith("root-"), owner1
                ctx_a = rt.command_context()
                ctx_b = rt.command_context()
                assert ctx_a.writer_owner == ctx_b.writer_owner == owner1, (
                    ctx_a.writer_owner, ctx_b.writer_owner, owner1)
                assert rt.assembly.writer_owner == owner1
                assert rt.assembly.scope.get("writer_owner") == owner1
                rt.run("执行一个命令", on_approval=lambda info: "approve")
                sid = rt.session_id
                store = rt.session_mgr
                lease = store.writer_lease(sid)
                assert lease is not None, "首轮 ensure 必须取得写租约"
                assert store.acquire_writer(sid, owner1) is lease, (
                    "同 root owner 重入应返回同一 lease 对象")
                try:
                    store.acquire_writer(sid, "other-root-owner")
                except SessionBusy:
                    pass
                else:
                    raise AssertionError("异 owner acquire 必须 busy")
                try:
                    store.release_writer(sid, "other-root-owner")
                except WriterOwnerMismatch:
                    pass
                else:
                    raise AssertionError("错 owner release 必须可见报错")
                assert store.writer_lease(sid) is lease
                assert rt.command_context().writer_owner == owner1
            finally:
                rt.close()
            store_after = rt.session_mgr
            assert store_after.writer_lease(sid) is None
            # owner token 仅内存：不得写进会话/名单/事件等持久数据（close 后读）
            sdir = Path(store_after.sessions_dir)
            for sdir_file in (sdir / sid).rglob("*"):
                if sdir_file.is_file():
                    try:
                        raw = sdir_file.read_bytes()
                    except PermissionError:
                        continue
                    assert owner1.encode("utf-8") not in raw, (
                        f"owner token 不得写入持久文件: {sdir_file}")

            rt2 = ProductRuntime(
                provider="fake", api_key="k", work_dir=str(work),
                session_id=sid, sandbox_mode="passthrough",
                load_env=False, restore_product_state=True)
            try:
                owner2 = rt2._writer_owner()
                assert owner2.startswith("root-") and owner2 != owner1
                store2 = rt2.session_mgr
                lease2 = store2.writer_lease(sid)
                assert lease2 is not None
                assert store2.acquire_writer(sid, owner2) is lease2
                try:
                    store2.acquire_writer(sid, owner1)
                except SessionBusy:
                    pass
                else:
                    raise AssertionError("新 root owner 不同：旧 owner 必须 busy")
                try:
                    store2.release_writer(sid, owner1)
                except WriterOwnerMismatch:
                    pass
                else:
                    raise AssertionError("旧 owner 释放不得成功")
                assert store2.writer_lease(sid) is lease2
                assert rt2.command_context().writer_owner == owner2
                assert rt2.assembly.writer_owner == owner2
                assert rt2.assembly.scope.get("writer_owner") == owner2
            finally:
                rt2.close()
        print("✅ ProductRuntime root owner：命令上下文同 token/首轮租约/"
              "异 owner busy/新根独立")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_step_ready_cancel_partial_and_no_fake_step():
    """G1-G6：step_ready 只发新 step；取消由 done/cost.steps 表达。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent, Usage
    from deeparche.product.orch.cost_view import build_step_cost_view

    class CancelLLM:
        """第一调用完成工具轮；第二调用产出部分文本后取消（无 done 记账）。"""

        def __init__(self):
            self.calls = 0
            self.loop = None

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="tool_call", tool_call={
                    "name": "noop", "arguments": {}, "id": "c1"})
                yield StreamEvent(
                    type="done", content="",
                    usage=Usage(input_tokens=10, output_tokens=2, calls=1))
            else:
                yield StreamEvent(type="text", delta="部分答复")
                self.loop.cancel()
                # 取消后本调用 done 不被消费：99/9 不得进入任何 step。
                yield StreamEvent(
                    type="done", content="部分答复",
                    usage=Usage(input_tokens=99, output_tokens=9, calls=1))

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop(**kwargs):
        return "ok"

    ctx = ContextManager(system_message="s")
    llm = CancelLLM()
    loop = AgentLoop(llm=llm, context=ctx, tools=tools)
    llm.loop = loop
    events = list(loop.run_stream("任务"))
    assert events[-1].type == "done"
    assert events[-1].content == CANCELLED_MARKER

    steps = [e for e in events if e.type == "step_ready"]
    assistants = [
        e for e in ctx.events
        if e.kind == "turn"
        and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert len(assistants) == 2, assistants
    # 只有第一次调用产生新 step；取消 partial 事件无新 step ⇒ 不重复通知。
    assert len(steps) == 1, [e.extra for e in steps]
    first = steps[0]
    assert first.extra["assistant_event_id"] == assistants[0].event_id
    assert first.extra["turn_id"] is None, first.extra
    assert first.extra["step_index"] == 0
    assert first.usage.input_tokens == 10 and first.usage.output_tokens == 2
    assert not [s for s in steps
                if s.extra["turn_id"] == assistants[-1].event_id], \
        "取消 partial 无新 step 不得重发 step_ready"
    assert all(s.usage.input_tokens != 99 for s in steps), "未完成 step 不得生成"

    # 取消仍可见：done 已发出；cost.steps 返回 cancelled 的已完成 step。
    ctx.append_control("sys_turn_meta", {
        "target_event_id": assistants[-1].event_id, "stopped": True,
        "duration_ms": 1}, critical=True)
    view = build_step_cost_view(ctx.events, session_id=ctx.session_id)
    assert [(s.step_id, s.state) for s in view.steps] == [
        (f"{assistants[-1].event_id}:0", "cancelled")], view.to_dict()
    assert view.steps[0].usage.input_tokens == 10
    assert view.steps[0].usage.output_tokens == 2
    # 热窗口单事件查询同一取消 step（state 由热窗口 meta 决定）。
    from deeparche.product.orch.cost_view import build_hot_step_cost_view
    hot = build_hot_step_cost_view(
        ctx.events, event_id=assistants[-1].event_id)
    assert hot.source == "hot_context", hot.to_dict()
    assert [(s.step_id, s.state) for s in hot.steps] == [
        (f"{assistants[-1].event_id}:0", "cancelled")], hot.to_dict()
    assert hot.steps[0].usage.input_tokens == 10
    assert hot.steps[0].usage.output_tokens == 2
    one = build_hot_step_cost_view(
        ctx.events, event_id=assistants[-1].event_id, step_index=0)
    assert [s.step_id for s in one.steps] == [
        f"{assistants[-1].event_id}:0"], one.to_dict()

    # 无 usage 的调用不生成 step_ready（不伪造 pending）。
    class NoUsageLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="hi")
            yield StreamEvent(type="done")

    no_ctx = ContextManager(system_message="s")
    no_events = list(AgentLoop(
        llm=NoUsageLLM(), context=no_ctx,
        tools=ToolRegistry()).run_stream("hi"))
    assert not [e for e in no_events if e.type == "step_ready"], no_events
    print("✅ 取消 partial：无新 step 不发 step_ready；cost.steps 仍可查")


def test_product_runtime_cancel_pending_and_close_waits_settle():
    """T3：stream 弃流立即返回；根审批 pending 被取消唤醒；close 等 settle。"""
    from deeparche.product.api import ProductRuntime

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    rt = None
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            rt.loop.safety_checker = lambda name, resources: ("ask", "需审批")
            entered = threading.Event()
            release = threading.Event()

            def _blocking_approval(info):
                entered.set()
                release.wait(5.0)
                return "deny"

            svc = rt._local_approval_service()
            assert svc is not None
            gen = rt.stream("执行一个命令", on_approval=_blocking_approval)
            first = next(gen)
            assert first is not None
            assert entered.wait(2.0), "审批回调未进入（假 adapter 工具确认）"
            assert svc.list_pending(), "审批 pending 应存在"
            t0 = time.perf_counter()
            gen.close()
            close_ms = (time.perf_counter() - t0) * 1000.0
            assert close_ms < 500.0, f"stream.close {close_ms:.1f}ms"
            assert rt.turn_retiring is True
            assert svc.list_pending() == [], "取消必须清空根审批 pending"
            statuses = [e.payload.get("status")
                        for e in rt.context.events if e.kind == "sys_approval"]
            assert "cancelled" in statuses, statuses

            done = threading.Event()

            def _close():
                rt.close()
                done.set()

            closer = threading.Thread(target=_close, daemon=True)
            closer.start()
            closer.join(timeout=0.2)
            assert closer.is_alive(), "close() 必须等待 active/retiring settle"
            release.set()
            closer.join(timeout=5.0)
            assert not closer.is_alive(), "settle 后 close() 必须完成"
            assert done.is_set()
            assert rt.turn_retiring is False
        print("✅ T3 ProductRuntime stream 弃流快速返回 + 根审批取消唤醒 + close 等 settle")
    finally:
        if rt is not None and not getattr(rt, "_closed", False):
            try:
                rt.close()
            except Exception:                                  # noqa: BLE001
                pass
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_product_runtime_hanging_llm_fast_cancel():
    """T3：挂起伪 LLM（非协作取消）→ stream.close/close ack<500ms、后台取消收口。"""
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.product.api import ProductRuntime

    class _HangLLM:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages, tools=None, capabilities=None):
            self.started.set()
            yield _SE(type="text", delta="partial")
            self.release.wait(10.0)
            yield _SE(type="done", content="late")

    work = _make_workdir()
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **k: FakeAdapter()
    rt = None
    llm = _HangLLM()
    try:
        with _isolated_user_config():
            os.environ["FAKE_KEY"] = "k"
            rt = ProductRuntime(provider="fake", api_key="k",
                                work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False,
                                llm=llm)
            gen = rt.stream("hang")
            first = next(gen)
            assert first is not None
            assert llm.started.wait(2.0)
            t0 = time.perf_counter()
            gen.close()
            close_ms = (time.perf_counter() - t0) * 1000.0
            assert close_ms < 500.0, f"stream.close {close_ms:.1f}ms"
            t1 = time.perf_counter()
            rt.close()
            close_rt_ms = (time.perf_counter() - t1) * 1000.0
            assert close_rt_ms < 500.0, f"rt.close {close_rt_ms:.1f}ms"
            assert rt._closed is True
            assert rt.turn_retiring is False
            ends = [ev for ev in rt.context.events
                    if ev.kind == "sys_turn_end"]
            assert ends and ends[-1].payload.get("status") == "cancelled", ends
            llm.release.set()
        print("✅ T3 ProductRuntime 挂起 LLM 快速取消（close/teardown ack<500ms；"
              "终态 cancelled 非伪 completed）")
    finally:
        llm.release.set()
        if rt is not None and not getattr(rt, "_closed", False):
            try:
                rt.close()
            except Exception:                                  # noqa: BLE001
                pass
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


if __name__ == "__main__":
    setup_stdout()
    test_startup_pending_materializes_on_first_command()
    test_pending_first_turn_materializes_through_run_turn()
    test_session_config_snapshot_first_save()
    test_pending_first_command_snapshots_active_config()
    test_pending_cd_drops_empty_session_without_disk()
    test_command_audit_context_rebind_and_lease_failure()
    test_title_lease_lost_is_best_effort()
    test_session_journal_helper_contract()
    test_product_runtime_roundtrip()
    test_resume_recovers_interleaved_tool_batch()
    test_resume_recovers_duplicate_tool_results()
    test_resume_recovers_late_after_new_assistant()
    test_product_runtime_persistent_tools_present()
    test_product_runtime_session_state_lands_on_disk()
    test_product_runtime_flushes_turn_boundary()
    test_service_face_records_unregistered_workdir_grant()
    test_service_face_enqueues_continuation()
    test_service_face_auto_continue_runs_continuation_round()
    test_service_face_auto_continue_with_real_goal_provider()
    test_service_face_trust_policy_enforce()
    test_service_face_reload_workspace_gate_and_trust()
    test_assemble_workspace_transaction_and_real_hot_reload()
    test_turn_boundary_notices_line()
    test_service_face_hot_reload_always_on()
    test_hot_reload_tool_always_registered_and_no_sources()
    test_product_runtime_agent_startup()
    test_product_runtime_extra_dirs_reaches_hot_reload_sources()
    test_display_runtime_owner_lifecycle()
    test_display_attachment_events_and_permissions()
    test_display_page_config_wiring()
    test_attachment_generation_lifecycle()
    test_agent_is_not_a_hot_reload_source()
    test_resume_windowed_messages_tail_and_history_page()
    test_session_snapshot_tail_and_events_since_cursor()
    test_resume_attaches_journal_save_and_full_fork()
    test_system_notice_marker_single_source()
    test_product_runtime_config_wiring()
    test_product_runtime_subagent_mcp_wiring()
    test_product_runtime_subagent_root_follows_session_switch()
    test_product_runtime_child_scoped_commands()
    test_product_runtime_mcp_lazy_config_wiring()
    test_product_runtime_view_rebuild_from_master()
    test_product_runtime_sandbox_resolution()
    test_product_runtime_subagent_approval_tick()
    test_make_decider_approval_info_identity_and_display_fields()
    test_resume_goal_guard_without_product_restore()
    test_service_restore_product_state_flag()
    test_service_approval_audit_single_source()
    test_api_and_pending_audit_combo_single_write()
    test_approval_api_local_bus_contract()
    test_approval_audit_callpoint_single_source()
    test_private_coupling_guard()
    test_continuation_notice_visible_before_sleep()
    test_continuation_boundary_flush_before_prompt_visible()
    test_task_source_no_continuation_no_interval_no_pending()
    test_cli_source_does_not_double_notify_user_activity()
    test_step_cost_view_multi_step_multi_turn_completed()
    test_step_cost_view_partial_cancelled_no_step_old_events()
    test_step_cost_view_pagination_turn_filter_owner()
    test_step_cost_view_hot_event_lookup()
    test_step_ready_cancel_partial_and_no_fake_step()
    test_product_runtime_root_owner_stable_and_owner_bound_leases()
    test_product_runtime_cancel_pending_and_close_waits_settle()
    test_product_runtime_hanging_llm_fast_cancel()
    print("产品服务面测试全部通过 ✅")
