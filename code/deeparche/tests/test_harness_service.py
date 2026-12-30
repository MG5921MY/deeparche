#!/usr/bin/env python3
"""HarnessService / CommandService 公共面测试（T4 PLAN-000406 §15.6）。

覆盖：
- 公开 `deeparche.product.harness` 导出可解析；不暴露 ProductRuntime/CommandContext；
- workspace/session 结构操作走 T1/T2（真实临时存储）；
- open/resume/close 走 T3 Host + writer lease/generation；
- workspace.use 复用 reload 生命周期；session.create pending 内部 ID；
  session.fork 复用 fork_session；event.stream 复用 events_since；
- turn/event/attachment/approval/queue/command/config/cost/input_history
  包装现有 ProductRuntime 单源（fake + 一次真实装配）；
- T4.1：`turn.stream` 增量/审批/媒体/取消/错误；`command.execute` 保留
  request_run/结果并在会话变化时 rekey 返回新句柄；`startup/capabilities`
  只读投影不暴露内部对象；
- T1-T5（PLAN-000416）：queue.create/get + TurnStream.accepted + 单 driver
  lease（turn_busy）+ turn.drive FIFO 队首/queue_not_ready + turn.run(on_event)；
- 附件管理 / idempotency 仍以 `unsupported_capability` 显式拒绝。

运行：python code/deeparche/tests/test_harness_service.py
"""

import ast
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
import warnings
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config  # noqa: E402
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config, scratch_path, setup_stdout,
)
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402

import deeparche.orch.providers as _providers_mod  # noqa: E402
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.core.types import Usage  # noqa: E402
from deeparche.product.harness import (  # noqa: E402
    UNSUPPORTED_CAPABILITIES,
    AgentInfo,
    Attachment,
    CapabilitiesInfo,
    CommandOutcome,
    ConfigPathInfo,
    CostPageMeta,
    EntityPageMeta,
    EventEnvelope,
    EventPageMeta,
    HarnessError,
    HarnessService,
    InteractionPageMeta,
    InteractionUnit,
    PageCursor,
    PageResult,
    QueueItemInfo,
    QueuePageMeta,
    SessionDetail,
    SessionHandle,
    SessionInfo,
    SessionPageMeta,
    SessionReadHandle,
    SessionRef,
    SessionRuntimeState,
    SessionState,
    Snapshot,
    StartupInfo,
    TargetRow,
    TurnStatus,
)
from deeparche.orch.service import (  # noqa: E402
    TYPE_DONE,
    TYPE_STEP_READY,
    TYPE_TEXT,
    DisplayEvent,
)
from deeparche.product.api.display import (  # noqa: E402
    AttachConflict, AttachmentError, PermissionDenied,
)
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402


def _work(prefix: str = "harness_") -> str:
    return scratch_path(prefix)


def _seed(work: str, sid: str, messages=None, *, checkpoint=None) -> str:
    store = make_session_store(sessions_dir(work))
    write_event_session(
        store, sid, "SYS", messages or [{"role": "user", "content": "hi"}],
        checkpoint=checkpoint or {})
    return sid


def _assert_error(fn, code: str) -> HarnessError:
    try:
        fn()
    except HarnessError as exc:
        assert exc.code == code, f"期望 {code}，实际 {exc.code}: {exc}"
        return exc
    raise AssertionError(f"期望 HarnessError({code})，但未抛出")


def _seed_session_ids(work: str) -> set[str]:
    return {str(m.session_id) for m in
            make_session_store(sessions_dir(work)).list_sessions()}


# ============================================================
# Fake runtime / queue（只用于 facade 映射；真实路径见 roundtrip）
# ============================================================

class _FakeQueue:
    def __init__(self, runtime=None) -> None:
        self.in_flight_item = None
        self.processed: list[tuple] = []
        self.runtime = runtime

    def process_until(self, item_id, *, timeout=None, drain=False):
        self.processed.append((item_id, timeout, drain))
        runtime = self.runtime
        if runtime is not None and runtime.last_payload is not None:
            payload = runtime.last_payload
            callback = payload.get("on_event")
            for event in runtime.stream_events:
                if callback is not None:
                    callback(event)
            if runtime.stream_block:
                runtime.cancel_event.wait(5.0)
            if runtime.stream_error is not None:
                raise runtime.stream_error
        return SimpleNamespace(
            final_content="fake-ok", reasoning_text="r",
            cancelled=False, abort_reason=None, dropped=0)


class _FakeRuntime:
    def __init__(self, ref: SessionRef, generation: int = 2) -> None:
        self.work_dir = ref.work_dir
        self.session_id = ref.session_id
        self.generation = generation
        self.auto_continue = False
        self.input_queue = _FakeQueue(self)
        self.closed = 0
        self.cancelled = 0
        self.cancel_event = threading.Event()
        self.last_payload: dict | None = None
        self.stream_events: list[DisplayEvent] = []
        self.stream_block = False
        self.stream_error: BaseException | None = None
        self.command_kwargs: dict = {}
        self.last_command_ctx = None
        self._attachments: dict[str, Attachment] = {}
        self._att_seq = 0
        self.recorded = ""
        self.cleared = False
        self.config_writes: list[tuple] = []
        self._events: list[dict] = []
        self.forked: list[tuple] = []
        self.reloaded: list[str] = []
        self.activity_reasons: list[str] = []
        self.boundary_calls = 0
        # ---- 启动/能力投影字段（fake 稳定形状） ----
        self.args = SimpleNamespace(thinking=True, thinking_effort="high")
        self._providers = {"fake": SimpleNamespace(
            id="fake", protocol="compatible", base_url="https://fake.local",
            name="Fake Provider", models=("fake-model",),
            default_model="fake-model",
            model_map={"wire-x": "profile-x"})}
        self._toml_config = {}
        self._active_provider = "fake"
        self._provider = "fake"
        self._active_model = "fake-model"
        self._model = "fake-model"
        self.loop = SimpleNamespace(capabilities={"modalities": ["text", "image"]})
        self._active_agent = "code"
        self._pricing_source = "精确（fake）"
        self.trust_policy = "explicit"
        self.sandbox_mode = "passthrough"
        self.sandbox = SimpleNamespace()
        self._sandbox_source = "test"
        self.agent_presets = {
            "code": SimpleNamespace(description="主代理", mode="primary")}
        self.assembly = SimpleNamespace(
            default_preset=SimpleNamespace(name="code"),
            start_preset=SimpleNamespace(name="code"),
            subagent_configs={"builder": SimpleNamespace(),
                              "code": SimpleNamespace()},
            subagent_policy={"enabled": True, "max_concurrent": 0,
                             "max_total": 0, "max_depth": 3})
        self.tools = SimpleNamespace(
            names=["t1", "t2"],
            list_commands=lambda: [SimpleNamespace(
                name="/cost", help="显示成本")])
        self.components = SimpleNamespace(
            discovered_skills=[SimpleNamespace(
                name="skill-a", description="技能 A")],
            mcp_results=[("mcp-a", True, "")],
            user_tools=["user-tool"],
            snapshot_unavailable_reason="",
            compaction=SimpleNamespace(
                soft_ratio=0.5, hard_ratio=0.8, force_ratio=0.9,
                tail_tokens=1024, tail_turns=3, max_tokens=128000),
            llm=None,
            loop=self.loop)

    @property
    def session_ref(self) -> SessionRef:
        return SessionRef(self.work_dir, self.session_id, self.generation)

    def attach(self, role: str = "controller", after_seq: int = 0) -> Attachment:
        if role == "controller" and any(
                a.role == "controller" for a in self._attachments.values()):
            raise AttachConflict("controller 已存在")
        if role not in ("controller", "observer"):
            raise ValueError(f"未知 role: {role!r}")
        self._att_seq += 1
        att = Attachment(
            attachment_id=f"att-{self._att_seq}",
            session_ref=self.session_ref, role=role, cursor=int(after_seq))
        self._attachments[att.attachment_id] = att
        return att

    def get_attachment(self, attachment_id: str):
        return self._attachments.get(str(attachment_id))

    def detach(self, attachment_id: str) -> None:
        if str(attachment_id) not in self._attachments:
            raise AttachmentError("attachment 不存在")
        del self._attachments[str(attachment_id)]

    def detach_all(self) -> None:
        self._attachments.clear()

    def transfer_controller(self, from_attachment_id: str,
                            to_attachment_id: str,
                            *, keep_as_observer: bool = False) -> Attachment:
        src = self._attachments[str(from_attachment_id)]
        dst = self._attachments[str(to_attachment_id)]
        if src.role != "controller":
            raise PermissionDenied("源不是 controller")
        if keep_as_observer:
            self._attachments[src.attachment_id] = replace(
                src, role="observer")
        else:
            del self._attachments[src.attachment_id]
        updated = replace(dst, role="controller")
        self._attachments[updated.attachment_id] = updated
        return updated

    def close(self) -> None:
        self.closed += 1

    # ---- wrapper 目标（仅返回稳定形状） ----
    def submit(self, attachment_id, kind, payload, *, source):
        self.cancel_event.clear()
        self.last_payload = dict(payload or {})
        return SimpleNamespace(
            accepted=True, item_id="in-1", queued=True,
            ts="2026-12-07T00:00:00Z", error=None)

    def queue_page(self, attachment_id, *, limit=50, cursor=None):
        return {"items": [{"item_id": "in-1", "kind": "user_text",
                           "text": "q", "source": "api"}],
                "next_cursor": None, "has_more": False, "depth": 1}

    def notify_user_activity(self, *, reason: str = ""):
        self.activity_reasons.append(str(reason))
        return ["来源已暂停（%s）" % reason]

    def flush_boundary(self):
        self.boundary_calls += 1
        return [] if self.boundary_calls > 1 else [
            ("background", "[后台任务 bg-1 完成] 结果 X")]

    def queue_update(self, attachment_id, item_id, text):
        return item_id == "in-1" and bool(text)

    def queue_remove(self, attachment_id, item_id):
        return item_id == "in-1"

    def queue_clear(self, attachment_id):
        return 1

    def approvals(self, attachment_id, *, limit=50, cursor=None):
        return {"items": [{"request_id": "r1", "kind": "tool"}],
                "next_cursor": None, "has_more": False}

    def approval_get(self, attachment_id, request_id):
        if str(request_id) == "r1":
            return {"request_id": "r1", "kind": "tool"}
        return None

    def decide_approval(self, attachment_id, request_id, word, *,
                        agent_id=""):
        return {"request_id": request_id, "decision": word,
                "agent_id": agent_id}

    def session_snapshot(self, attachment_id):
        return Snapshot(self.session_ref, 3, {"transcript": []}, "ts")

    def events_since(self, attachment_id, after_seq, limit=None):
        cap = int(limit) if limit is not None else 500
        rows = [e for e in self._events
                if int(e["seq"]) > int(after_seq)][:cap]
        envelopes = tuple(EventEnvelope(
            session_ref=self.session_ref, seq=int(e["seq"]),
            event_id=str(e.get("event_id") or f"evt-{e['seq']}"),
            kind=str(e.get("kind") or "turn"),
            payload=dict(e.get("payload") or {}),
            ts=str(e.get("ts") or "")) for e in rows)
        has_more = bool(getattr(self, "events_has_more", False))
        next_cursor = (
            PageCursor(kind="seq", value=envelopes[-1].seq,
                       direction="forward")
            if has_more and envelopes else None)
        truncated = bool(getattr(self, "events_truncated", False))
        return PageResult(
            items=envelopes,
            page=EventPageMeta(
                kind="event", has_more=has_more, next_cursor=next_cursor,
                truncated=truncated, snapshot_required=truncated))

    def event_targets(self, limit=100, before_seq=None):
        self.target_args = (limit, before_seq)
        return {"rows": [("evt-1", "evt-1 user: hi", "seq 1 · user")],
                "has_more": False, "next_before_seq": None}

    def history_page(self, attachment_id, *, cursor=None, direction="before",
                     limit=None):
        from deeparche.product.orch.transcript_view import (
            InteractionWindowPage)
        return InteractionWindowPage(
            units=(), start_seq=0, end_seq=3, has_more=False,
            before_cursor=None, after_cursor=None, view_epoch=0)

    def command_context(self, *, emit=None, confirm=None, select=None,
                        render_history=None, **_kwargs):
        self.command_kwargs = {
            "emit": emit, "confirm": confirm, "select": select,
            "render_history": render_history}
        ctx = SimpleNamespace(
            emit=emit or (lambda text, level="info": None),
            request_run=None,
            last_command_result=None,
            confirm=confirm,
            select=select,
            render_history=render_history,
        )
        self.last_command_ctx = ctx
        return ctx

    def execute_command(self, attachment_id, text, *, ctx=None, emit=None):
        ctx = ctx if ctx is not None else self.command_context(emit=emit)
        ctx.emit("line-1", "info")
        ctx.emit("line-2", "warn")
        value = str(text)
        if value.startswith("/run"):
            ctx.request_run = "next-turn"
            ctx.last_command_result = SimpleNamespace(
                status="ok", code="", message="")
            return True
        if value.startswith("/resume"):
            self.session_id = "ses-resumed"
            self.detach_all()
            ctx.last_command_result = SimpleNamespace(
                status="ok", code="", message="")
            return True
        if value.startswith("/ok"):
            ctx.last_command_result = SimpleNamespace(
                status="ok", code="", message="")
            return True
        return False

    def command_candidates(self, attachment_id, text, cursor=None):
        return {"mode": "command", "command": "/ok",
                "candidates": [{"value": "/ok", "label": "/ok",
                                "detail": ""}]}

    def config_source(self):
        return {"layer": "local", "directory": "x"}

    def config_get(self, key, *, target="deeparche"):
        return {"target": target, "key": key, "value": None}

    def config_list(self, section="", *, target="deeparche"):
        return {"target": target, "section": section, "keys": ["a"]}

    def config_sections(self, *, target="deeparche"):
        return ["providers"]

    def config_keys(self, *, target="deeparche"):
        return ["providers.fake"]

    def config_set(self, key, value, *, target="deeparche"):
        self.config_writes.append((key, value))
        return {"target": target, "key": key, "value": value}

    def config_unset(self, key, *, target="deeparche"):
        return {"target": target, "key": key, "removed": True}

    def config_backups(self, *, target="deeparche", limit=50, cursor=None):
        self.config_backups_args = (target, limit, cursor)
        return {"items": [{"name": "b1", "mtime": 1.0, "size": 1}],
                "next_cursor": None, "has_more": False}

    def config_restore(self, name, *, target="deeparche"):
        return {"target": target, "name": name, "restored": True}

    def cost_summary(self, *, context_window=None):
        return "sum"

    def cost_full(self, *, context_window=None):
        return "full"

    def cost_report(self, *, include_turn_rows=False, verify=False):
        from deeparche.product.harness import CostReportInfo
        self.cost_report_args = (include_turn_rows, verify)
        return CostReportInfo(schema=1, session_id=self.session_id)

    def cost_turns(self, limit=50, before_turn_id=None, owner="main"):
        self.cost_turns_args = (limit, before_turn_id, owner)
        return PageResult(
            items=(),
            page=CostPageMeta(
                kind="entity", has_more=False, next_cursor=None,
                session_id=self.session_id, owner=owner, source="derived"))

    def cost_steps(self, limit=50, turn_id=None, before_step_id=None,
                   owner="main", event_id=None, step_id=None):
        self.cost_steps_args = (limit, turn_id, before_step_id, owner,
                                event_id, step_id)
        return PageResult(
            items=(),
            page=CostPageMeta(
                kind="entity", has_more=False, next_cursor=None,
                schema=1, session_id=self.session_id, owner=owner,
                source=("hot_context" if event_id is not None
                        else "history")))

    def input_history(self, *, limit=None):
        return ["h1", "h2"][:limit] if limit else ["h1", "h2"]

    @property
    def input_history_bound(self):
        return 200

    def record_input_history(self, text):
        self.recorded = str(text)

    def clear_input_history(self):
        self.cleared = True

    def revert_plan(self, attachment_id, *, event_id=None, turn=None,
                    checkpoint=None, scope):
        return SimpleNamespace(to_dict=lambda: {"plan_id": "p1"})

    def revert_commit(self, attachment_id, plan_id):
        return SimpleNamespace(to_dict=lambda: {"plan_id": plan_id})

    def revert_undo(self, attachment_id, steps=1):
        return SimpleNamespace(to_dict=lambda: {"performed": True})

    def branch_info(self, attachment_id):
        return SimpleNamespace(to_dict=lambda: {"session_id": self.session_id})

    def cancel(self):
        self.cancelled += 1
        self.cancel_event.set()

    def fork_session(self, attachment_id, *, event_id=None):
        att = self._attachments.get(str(attachment_id))
        if att is None or att.role != "controller":
            raise PermissionDenied("observer attachment 只读")
        self.forked.append((attachment_id, event_id))
        self.session_id = f"{self.session_id}-fork"
        self.generation += 1
        self.detach_all()
        new_att = self.attach("controller")
        return SimpleNamespace(
            new_session_id=self.session_id,
            new_attachment_id=new_att.attachment_id,
            cursor=att.cursor, sidecars_copied=0)

    def reload_workspace(self, target):
        self.reloaded.append(str(target))
        self.work_dir = str(target)
        self.session_id = f"{self.session_id}-reload"
        self.generation += 1
        self.detach_all()
        return {"ok": True, "work_dir": self.work_dir, "noop": False,
                "session_id": self.session_id,
                "rebuilt": ["workspace", "session"],
                "not_rebuilt": [], "preserved": [], "queue": "cleared"}


def _fake_factory(counter: list[int]):
    def _make(ref: SessionRef, *, restore=False):
        counter[0] += 1
        if not str(ref.session_id or ""):
            ref = SessionRef(
                ref.work_dir, f"ses-pending-{counter[0]}", 0)
        return _FakeRuntime(ref, generation=counter[0] + 1)
    return _make


@contextlib.contextmanager
def _real_harness(prefix: str, sid: str, messages=None):
    """真实 ProductRuntime + 假 adapter（harness 公共面端到端）。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work(prefix)
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        if sid:
            _seed(work, sid, messages or [{"role": "user", "content": "hi"}])
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        runtimes: list = []
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                runtime = ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir, session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")
                runtimes.append(runtime)
                return runtime

            service = HarnessService(work, runtime_factory=_make)
            if sid:
                handle = service.session.open(
                    SessionRef(work, sid, 0), owner_id="real")
            else:
                handle = service.session.create(work)
            yield service, handle, runtimes[-1]
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)


# ============================================================
# 1. 公开面 / 分层守卫
# ============================================================

def test_public_surface_and_boundaries():
    """公开导出可解析；不暴露内部对象；不 import core/llm/builtin/parser。"""
    import deeparche.product.harness as hp
    missing = [n for n in hp.__all__ if not hasattr(hp, n)]
    assert not missing, f"公开面无法解析: {missing}"
    assert "ProductRuntime" not in hp.__all__
    assert "CommandContext" not in hp.__all__
    assert SessionHandle.__module__ == "deeparche.product.harness.contracts"
    assert not hasattr(HarnessService, "runtime")
    assert not hasattr(HarnessService, "host")

    forbidden = ("deeparche.core", "deeparche.llm", "deeparche.builtin",
                 "deeparche.orch.command_grammar",
                 "deeparche.product.orch.command_completion")
    package = Path(hp.__file__).parent
    for file in sorted(package.glob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert not name.startswith(forbidden), (
                    f"{file.name} 越过 facade 边界 import {name}")
    print("✅ 公开面/边界（导出可解析、无内部对象、无 parser/core 依赖）")


# ============================================================
# 2. Workspace API（T1 真实存储）
# ============================================================

def test_workspace_namespace():
    with scoped_user_config(prefix="harness_home_"):
        root = _work("harness_root_")
        other = _work("harness_other_")
        missing = os.path.join(other, "missing-child")
        service = HarnessService(root)

        created = service.workspace.create(root)
        assert created.created and created.workspace.trusted
        assert created.workspace.active is True
        assert service.workspace.create(other).created is True
        assert service.workspace.create(root).created is False

        page = service.workspace.list()
        paths = {info.root for info in page.items}
        assert {root, other} <= paths
        assert not hasattr(service.workspace, "tree"), "无界 tree 已移除"

        info = service.workspace.get(root)
        assert info.trusted is True and info.active is True
        assert info.session_count == 0
        assert info.session_count_state == "known"

        updated = service.workspace.update(root, "alpha")
        assert updated.alias == "alpha"
        assert updated.name and updated.source in ("user", "local")
        assert service.workspace.resolve("alpha").root == root
        _assert_error(
            lambda: service.workspace.update(other, "alpha"),
            "workspace_alias_conflict")

        _seed(root, "sess-ws", [{"role": "user", "content": "x"}])
        rows = service.workspace.sessions("alpha", view="all")
        assert [row.session_id for row in rows.items] == ["sess-ws"]
        assert rows.page.next_cursor is None and not rows.page.has_more
        counted = {
            info.root: info
            for info in service.workspace.list(
                include_session_count=True).items}
        assert counted[root].session_count == 1
        assert counted[root].session_count_state == "known"

        trust = service.workspace.trust(root)
        assert trust.trusted and trust.exact and trust.active
        assert service.workspace.trust(root).active is True

        _assert_error(
            lambda: service.workspace.create(missing),
            "workspace_path_missing")
        _assert_error(
            lambda: service.workspace.get(os.path.join(other, "nope")),
            "workspace_not_found")
        _assert_error(
            lambda: service.workspace.use("missing-ref"),
            "workspace_not_found")

        removed = service.workspace.delete(root)
        assert removed["removed"] is True
        assert root not in {i.root for i in service.workspace.list().items}
        assert os.path.isdir(root), "delete 只摘登记，不删目录"
    print("✅ Workspace API（登记/别名/会话/分页/信任/未登记路径/范围外）")


# ============================================================
# 3. Session 目录（T2 真实存储）
# ============================================================

def test_session_catalog():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_sessions_")
        target = _work("harness_target_")
        service = HarnessService(work)
        service.workspace.create(work)
        service.workspace.create(target)

        _seed(work, "ses_main1", [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ])
        _seed(work, "ses_sub111", [{"role": "user", "content": "sub"}],
              checkpoint={"agent_type": "subagent", "parent": "ses_main1",
                          "root": "ses_main1", "agent": "code",
                          "lineage": ["ses_main1"]})

        page = service.session.list(work, view="all")
        assert isinstance(page, PageResult)
        assert isinstance(page.page, SessionPageMeta)
        assert {row.session_id for row in page.items} == {
            "ses_main1", "ses_sub111"}
        assert page.page.total_known == 2
        assert page.page.total == 2
        assert [row.session_id for row in
                service.session.list(work, view="main").items] == [
                    "ses_main1"]
        assert [row.session_id for row in
                service.session.list(work, view="subagent").items] == [
                    "ses_sub111"]
        _assert_error(
            lambda: service.session.list(work, view="bogus"),
            "invalid_argument")

        ref = SessionRef(work, "ses_main1", 0)
        detail = service.session.get(ref)
        assert isinstance(detail, SessionDetail)
        assert detail.session_ref.session_id == "ses_main1"
        assert detail.info is not None and detail.info.message_count == 2
        assert detail.checkpoint == {}
        assert set(SessionDetail.__dataclass_fields__) == {
            "session_ref", "info", "checkpoint"}

        show = service.session.show(ref, limit=2)
        assert isinstance(show, PageResult)
        assert isinstance(show.page, InteractionPageMeta)
        assert show.items and isinstance(show.items[0], InteractionUnit)
        assert show.items[0].records
        assert "payload" in show.items[0].records[0]
        assert "role" in show.items[0].records[0]
        assert isinstance(show.page.view_epoch, int)
        _assert_error(lambda: service.session.show(ref, limit=0),
                      "invalid_argument")
        _assert_error(lambda: service.session.show(ref, limit=1001),
                      "invalid_argument")
        _assert_error(lambda: service.session.show(ref, cursor=-1),
                      "invalid_argument")
        _assert_error(lambda: service.session.show(ref, cursor="x"),
                      "invalid_argument")

        state = service.session.state(ref)
        assert isinstance(state, SessionState)
        assert state.session_ref.session_id == "ses_main1"
        assert isinstance(state.info, SessionInfo)
        assert state.latest_seq > 0
        assert state.latest_compaction_seq is None
        assert state.view_epoch == show.page.view_epoch
        assert state.count_state == "known"
        assert state.last_event_at
        assert state.updated_at is not None
        assert state.runtime is None
        assert service._host.list_sessions() == [], "state/get/show 不得打开 runtime"

        renamed = service.session.rename(
            SessionRef(work, "ses_main1", 0), "新名字")
        assert renamed.name == "新名字"

        copied = service.session.copy(
            SessionRef(work, "ses_main1", 0), target)
        assert copied.copied >= 1 and not copied.moved
        assert "ses_main1" in _seed_session_ids(target)
        assert "ses_main1" in _seed_session_ids(work), "copy 保留源会话"
        service.session.delete(SessionRef(work, "ses_main1", 0))

        moved = service.session.move(
            SessionRef(target, "ses_main1", 0), work)
        assert moved.moved is True and moved.copied >= 1
        assert "ses_main1" not in _seed_session_ids(target)
        assert "ses_main1" in _seed_session_ids(work)

        deleted = service.session.delete(SessionRef(work, "ses_sub111", 0))
        assert deleted.deleted is True
        assert "ses_sub111" not in _seed_session_ids(work)

        _assert_error(
            lambda: service.session.get(SessionRef(work, "ses_sub111", 0)),
            "session_not_found")
        _assert_error(
            lambda: service.session.delete(SessionRef(work, "ses_sub111", 0)),
            "session_not_found")
        _assert_error(
            lambda: service.session.get(SessionRef(work, "ses_ma", 0)),
            "invalid_argument")
    print("✅ Session 目录（list/view/get/show/rename/copy/move/delete/结构错误）")


def test_session_workspace_pagination_and_count_states():
    """session.list/workspace.list/workspace.sessions 分页、tie-break、三态与边界。"""
    from unittest import mock
    from deeparche.product.orch.paths import sessions_dir as _sessions_dir
    from deeparche.product.orch.session_store import (
        make_session_store as _make_store,
    )

    with scoped_user_config(prefix="harness_home_"):
        # ---- 会话分页 + workspace.sessions 同形同源 ----
        work = _work("harness_page_sessions_")
        service = HarnessService(work)
        store = _make_store(_sessions_dir(work))
        with mock.patch("time.time", return_value=2000.0):
            for sid, name in (("b-sess", ""), ("a-sess", ""),
                              ("c-sess", ""), ("z-named", "命名")):
                write_event_session(
                    store, sid, "SYS",
                    [{"role": "user", "content": "hi"}], name=name)
        page1 = service.session.list(work, view="all", limit=2)
        assert [row.session_id for row in page1.items] == [
            "z-named", "a-sess"]
        assert page1.page.total_known == 4 and page1.page.has_more
        assert page1.page.next_cursor
        page2 = service.session.list(
            work, view="all", limit=2,
            cursor=page1.page.next_cursor.value)
        assert [row.session_id for row in page2.items] == [
            "b-sess", "c-sess"]
        assert not page2.page.has_more and page2.page.next_cursor is None
        seen = [row.session_id for row in (*page1.items, *page2.items)]
        assert len(seen) == len(set(seen)) == 4

        ws1 = service.workspace.sessions(work, view="all", limit=2)
        assert [row.session_id for row in ws1.items] == [
            "z-named", "a-sess"]
        assert ws1.page.has_more and ws1.page.next_cursor
        ws2 = service.workspace.sessions(
            work, view="all", limit=2,
            cursor=ws1.page.next_cursor.value)
        assert [row.session_id for row in ws2.items] == [
            "b-sess", "c-sess"]
        assert not ws2.page.has_more

        with mock.patch("time.time", return_value=2000.0):
            write_event_session(
                store, "0-sess", "SYS",
                [{"role": "user", "content": "hi"}])
        after_append = service.session.list(
            work, view="all", limit=2,
            cursor=page1.page.next_cursor.value)
        assert [row.session_id for row in after_append.items] == [
            "b-sess", "c-sess"], "旧游标页不重复已翻页对象"
        assert after_append.page.total_known == 5

        for call in (
            lambda: service.session.list(work, view="all", limit=0),
            lambda: service.session.list(work, view="all", limit=-1),
            lambda: service.session.list(work, view="all", limit=501),
            lambda: service.session.list(work, view="all", limit=True),
            lambda: service.session.list(
                work, view="all", cursor="bad-cursor"),
            lambda: service.workspace.sessions(work, view="all", limit=0),
            lambda: service.workspace.sessions(
                work, view="all", cursor="bad-cursor"),
            lambda: service.session.list(
                work, view="main",
                cursor=page1.page.next_cursor.value),
        ):
            _assert_error(call, "invalid_argument")

        # ---- 工作区分页 + session_count 三态/open 回退 ----
        ws_root = _work("harness_page_workspaces_")
        ws_service = HarnessService(ws_root)
        ws_dirs = []
        for idx in range(5):
            path = Path(ws_root) / f"ws{idx}"
            path.mkdir()
            ws_service.workspace.create(str(path))
            ws_dirs.append(os.path.realpath(str(path)))
        bad = Path(ws_root) / "ws-bad"
        bad.mkdir()
        sessions_dir(str(bad)).parent.mkdir(parents=True, exist_ok=True)
        sessions_dir(str(bad)).write_text("not a dir", encoding="utf-8")
        ws_service.workspace.create(str(bad))
        ws_dirs.append(os.path.realpath(str(bad)))

        scanned: list[str] = []
        orig_count = ws_service._session_count

        def _probe(path):
            scanned.append(str(path))
            return orig_count(path)

        ws_service._session_count = _probe
        try:
            first = ws_service.workspace.list(limit=2)
            assert len(first.items) == 2 and first.page.has_more
            assert first.page.next_cursor
        finally:
            ws_service._session_count = orig_count
        assert scanned == [], "workspace.list 默认不得扫描会话目录"
        assert all(
            item.session_count is None
            and item.session_count_state == "not_requested"
            for item in first.items), first.items

        # 置顶优先在 WorkspaceService 测试覆盖；此处按路径 tie-break 翻完
        collected = []
        cursor = None
        pages = 0
        while True:
            page = ws_service.workspace.list(limit=2, cursor=cursor)
            pages += 1
            collected.extend((item.root, item.session_count_state)
                             for item in page.items)
            if not page.page.has_more:
                break
            cursor = page.page.next_cursor.value
            assert pages < 10, "工作区分页未收敛"
        assert [root_ for root_, _s in collected] == sorted(ws_dirs)
        assert len({root_ for root_, _s in collected}) == len(ws_dirs)
        assert all(state == "not_requested" for _r, state in collected)

        other = HarnessService(_work("harness_page_other_"))
        _assert_error(
            lambda: other.workspace.list(
                cursor=first.page.next_cursor.value),
            "invalid_argument")
        for call in (
            lambda: ws_service.workspace.list(limit=0),
            lambda: ws_service.workspace.list(limit=501),
            lambda: ws_service.workspace.list(cursor="bad-cursor"),
            lambda: ws_service.workspace.list(include_session_count="yes"),
        ):
            _assert_error(call, "invalid_argument")

        # 给一个工作区造 2 个会话；include_session_count=True 明确 known/unreadable
        target_ws = Path(ws_dirs[0])
        tstore = _make_store(_sessions_dir(target_ws))
        with mock.patch("time.time", return_value=2000.0):
            for sid in ("ct-1", "ct-2"):
                write_event_session(
                    tstore, sid, "SYS",
                    [{"role": "user", "content": "hi"}])
        counted = {
            item.root: item
            for item in ws_service.workspace.list(
                limit=50, include_session_count=True).items}
        assert counted[ws_dirs[0]].session_count == 2
        assert counted[ws_dirs[0]].session_count_state == "known"
        bad_norm = os.path.realpath(str(bad))
        assert counted[bad_norm].session_count is None
        assert counted[bad_norm].session_count_state == "unreadable"
        assert counted[bad_norm].readable is False
        assert all(
            counted[path].session_count == 0
            and counted[path].session_count_state == "known"
            for path in ws_dirs if path not in (ws_dirs[0], bad_norm))
        assert not hasattr(ws_service.workspace, "tree")
    print("✅ session/workspace 分页：tie-break/游标/append/三态/边界/无全量扫描")


# ============================================================
# 4. 生命周期（T3 Host / writer lease / generation）
# ============================================================

def test_open_resume_close_and_attachment():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_open_")
        _seed(work, "ses_live")
        counter = [0]
        service = HarnessService(
            work, runtime_factory=_fake_factory(counter))
        ref = SessionRef(work, "ses_live", 0)
        handle = service.session.open(ref, owner_id="u1")
        assert handle.created is True
        assert handle.attachment.role == "controller"
        assert handle.lease_id and handle.session_ref.generation == 2

        _assert_error(
            lambda: service.session.open(ref, owner_id="u2"),
            "writer_held")
        # 同 owner 重复 open 失败（controller 已存在）不得撤掉原 lease。
        _assert_error(
            lambda: service.session.open(ref, owner_id="u1"),
            "attachment_conflict")
        assert service.turn.status(handle).pending.page.depth == 1

        observer = service.attachment.attach(handle, "observer")
        assert observer.role == "observer"
        assert service.attachment.get(
            handle, observer.attachment_id).role == "observer"
        _assert_error(
            lambda: service.attachment.attach(handle, "controller"),
            "invalid_argument")
        _assert_error(
            lambda: service.attachment.list(handle),
            "unsupported_capability")

        updated = service.attachment.transfer_controller(
            handle, observer.attachment_id, keep_as_observer=True)
        assert updated.attachment.role == "controller"
        _assert_error(
            lambda: service.turn.submit(handle, "x"),
            "permission_denied")

        _assert_error(
            lambda: service.session.open(
                SessionRef(work, "ses_missing", 0)),
            "session_not_found")

        service.session.close(updated)
        service.session.close(updated)

        fresh = service.session.resume(ref, owner_id="u1")
        assert fresh.created is True
        assert fresh.session_ref.generation > updated.session_ref.generation
        _assert_error(
            lambda: service.session.close(updated),
            "stale_generation")
        service.session.close(fresh)
    print("✅ 生命周期（open/resume/close、writer 单持有、generation、attachment）")


# ============================================================
# 4b. B1/B2/B3/B4（fake：facade 映射 + Host rekey）
# ============================================================

def test_workspace_use_reload_and_rekey():
    with scoped_user_config(prefix="harness_home_"):
        base = _work("harness_use_base_")
        target = _work("harness_use_target_")
        untrusted = _work("harness_use_untrusted_")
        counter = [0]
        service = HarnessService(
            base, runtime_factory=_fake_factory(counter))
        service.workspace.create(base)
        service.workspace.create(target)

        handle = service.session.create(base)
        old_sid = handle.session_ref.session_id
        old_gen = handle.session_ref.generation
        binding = service.workspace.use(target, handle=handle)
        assert binding.noop is False
        assert binding.workspace.active is True
        assert binding.workspace.root == target
        assert "workspace" in binding.rebuilt
        assert binding.session_handle is not None
        new_handle = binding.session_handle
        assert new_handle.session_ref.session_id != old_sid
        assert new_handle.session_ref.work_dir == target
        assert new_handle.session_ref.generation > old_gen
        assert new_handle.attachment.role == "controller"
        assert service.turn.submit(new_handle, "after-use").accepted is True

        _assert_error(lambda: service.turn.status(handle),
                      "session_not_open")
        service.session.close(new_handle)

        noop = service.workspace.use(target)
        assert noop.noop is True and noop.session_handle is None
        assert noop.workspace.active is True
        switched = service.workspace.use(base)
        assert switched.noop is False
        assert switched.workspace.active is True
        assert service.workspace.get(base).active is True

        _assert_error(
            lambda: service.workspace.use(untrusted),
            "workspace_not_trusted")
        assert service.work_dir == base, "门禁拒绝不得改 facade 默认工作区"
    print("✅ workspace.use（reload 生命周期 + Host rekey + 门禁/幂等）")


def test_create_pending_fork_stream():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_create_")
        runtimes: list[_FakeRuntime] = []

        def _factory(ref: SessionRef, *, restore=False):
            if not str(ref.session_id or ""):
                ref = SessionRef(ref.work_dir, "ses-pending-x", 0)
            runtime = _FakeRuntime(ref, generation=3)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        handle = service.session.create(work)
        assert handle.session_ref.session_id == "ses-pending-x"
        assert handle.created is True
        assert handle.attachment.role == "controller"
        assert handle.lease_id
        assert [row["session_id"] for row in service._host.list_sessions()] == [
            "ses-pending-x"]

        try:
            service.session.create(work, session_id="client-id")
        except TypeError:
            pass
        else:
            raise AssertionError("session.create 不得接受客户端 session_id")

        runtimes[0]._events = [
            {"seq": 1}, {"seq": 2}, {"seq": 3},
        ]
        batches = list(service.event.stream(handle, 0, limit=2))
        assert all(isinstance(batch, PageResult) for batch in batches)
        assert all(isinstance(batch.page, EventPageMeta) for batch in batches)
        seqs = [ev.seq for page in batches for ev in page.items]
        assert seqs == [1, 2, 3]
        assert [page.items[-1].seq for page in batches] == [2, 3]
        assert all(page.page.kind == "event" for page in batches)
        assert len(list(service.event.stream(
            handle, 0, limit=2, max_batches=1))) == 1
        iterator = service.event.stream(handle, 0)
        assert next(iterator).items
        iterator.close()
        _assert_error(
            lambda: service.event.stream(handle, -1), "invalid_argument")
        _assert_error(
            lambda: service.event.stream(handle, 0, limit=0),
            "invalid_argument")

        forked = service.session.fork(handle)
        assert forked.session_ref.session_id == "ses-pending-x-fork"
        assert forked.session_ref.generation > handle.session_ref.generation
        assert forked.attachment.role == "controller"
        assert {row["session_id"]
                for row in service._host.list_sessions()} == {
                    "ses-pending-x-fork"}
        _assert_error(lambda: service.turn.status(handle),
                      "session_not_open")
        assert service.turn.submit(forked, "branch").accepted is True
        service.session.close(forked)
    print("✅ session.create/fork + event.stream（pending 内部 ID、rekey、可关闭迭代）")

# ============================================================
# 5. Runtime 包装（fake 口径 —— 真实路径见 roundtrip）
# ============================================================

def test_runtime_wrappers_delegate():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_wrap_")
        _seed(work, "ses_wrap")
        counter = [0]
        service = HarnessService(
            work, runtime_factory=_fake_factory(counter))
        handle = service.session.open(
            SessionRef(work, "ses_wrap", 0), owner_id="u1")

        accepted = service.turn.submit(handle, "hi")
        assert accepted.accepted and accepted.item_id == "in-1"
        status = service.turn.status(handle)
        assert status.pending.page.depth == 1
        assert isinstance(status.pending.items[0], QueueItemInfo)
        assert status.pending.items[0].item_id == "in-1"
        assert service.queue.update(handle, "in-1", "edited") is True
        assert service.queue.remove(handle, "in-1") is True
        assert service.queue.clear(handle) == 1
        result = service.turn.run(handle, "go")
        assert result.final_content == "fake-ok"
        service.turn.cancel(handle)

        snap = service.event.snapshot(handle)
        assert snap.cursor == 3
        empty_since = service.event.since(handle, 0)
        assert isinstance(empty_since, PageResult)
        assert isinstance(empty_since.page, EventPageMeta)
        assert empty_since.items == ()
        assert empty_since.page.has_more is False
        assert empty_since.page.next_cursor is None
        runtime = service._runtime(handle)
        runtime._events = [{
            "seq": 1, "event_id": "evt-page", "kind": "turn",
            "payload": {"turn": {"role": "user", "parts": []}},
            "ts": "t"}]
        runtime.events_has_more = True
        runtime.events_truncated = True
        truncated_page = service.event.since(handle, 0, limit=1)
        assert truncated_page.items[0].event_id == "evt-page"
        assert truncated_page.items[0].payload == {
            "turn": {"role": "user", "parts": []}}
        assert truncated_page.page.has_more is True
        assert truncated_page.page.next_cursor.kind == "seq"
        assert truncated_page.page.next_cursor.value == 1
        assert truncated_page.page.next_cursor.direction == "forward"
        assert truncated_page.page.truncated is True
        assert truncated_page.page.snapshot_required is True
        runtime.events_has_more = False
        runtime.events_truncated = False
        tail_page = service.event.since(handle, 1, limit=1)
        assert tail_page.items == ()
        assert tail_page.page.has_more is False
        assert tail_page.page.next_cursor is None
        assert tail_page.page.truncated is False
        history = service.event.history(handle)
        assert isinstance(history, PageResult)
        assert history.items == () and history.page.has_more is False
        targets = service.event.targets(handle, limit=50)
        assert isinstance(targets, PageResult)
        assert targets.items[0] == TargetRow(
            event_id="evt-1", label="evt-1 user: hi",
            footer="seq 1 · user")
        assert targets.page.has_more is False
        runtime = service._runtime(handle)
        assert runtime.target_args == (50, None)
        for bad_limit in ("x", 0, -1, 501, True):
            _assert_error(
                lambda bad=bad_limit: service.event.targets(
                    handle, limit=bad),
                "invalid_argument")
        _assert_error(
            lambda: service.event.targets(handle, before_seq=-1),
            "invalid_argument")

        page = service.approval.list(handle)
        assert page.items[0]["request_id"] == "r1"
        assert service.approval.get(handle, "r1")["kind"] == "tool"
        assert service.approval.decide(
            handle, "r1", "allow")["decision"] == "allow"
        _assert_error(
            lambda: service.approval.get(handle, "missing"),
            "approval_not_found")

        cmd = service.command.execute(handle, "/ok")
        assert cmd.ok is True
        assert [line.level for line in cmd.output] == ["info", "warn"]
        assert service.command.execute(handle, "/nope").ok is False
        assert service.command.candidates(
            handle, "/o")["mode"] == "command"

        assert service.config.source(handle)["layer"] == "local"
        assert service.config.sections(handle).items == ("providers",)
        assert service.config.keys(handle).items == ("providers.fake",)
        service.config.set(handle, "a.b", 1)
        assert service.config.unset(handle, "a.b")["removed"] is True
        backups_page = service.config.backups(handle)
        assert isinstance(backups_page, PageResult), backups_page
        assert backups_page.items[0]["name"] == "b1"
        assert backups_page.page.has_more is False
        assert backups_page.page.next_cursor is None
        service.config.backups(
            handle, limit=2, cursor="c1", target="permissions")
        assert runtime.config_backups_args == ("permissions", 2, "c1")
        assert service.config.restore(handle, "b1")["restored"] is True

        assert service.cost.summary(handle) == "sum"
        assert service.cost.full(handle) == "full"
        report = service.cost.report(handle)
        assert report.schema == 1 and report.session_id == "ses_wrap"
        assert runtime.cost_report_args == (False, False)
        service.cost.report(handle, include_turn_rows=True, verify=True)
        assert runtime.cost_report_args == (True, True)
        turns_page = service.cost.turns(
            handle, limit=9, before_turn_id="t9", owner="main")
        assert turns_page.page.owner == "main"
        assert runtime.cost_turns_args == (9, "t9", "main")
        steps = service.cost.steps(
            handle, turn_id="t1", before_step_id="x:0", limit=7,
            owner="subagent:sa-1")
        assert steps.page.schema == 1
        assert steps.page.owner == "subagent:sa-1"
        assert runtime.cost_steps_args == (
            7, "t1", "x:0", "subagent:sa-1", None, None), \
            runtime.cost_steps_args
        service.cost.steps(handle, event_id="a1")
        assert runtime.cost_steps_args == (
            50, None, None, "main", "a1", None), runtime.cost_steps_args
        service.cost.steps(handle, step_id="a1:2")
        assert runtime.cost_steps_args == (
            50, None, None, "main", None, "a1:2"), runtime.cost_steps_args

        service.input_history.record(handle, "hello")
        history_view = service.input_history.list(handle)
        assert history_view.items == ("h1", "h2")
        assert history_view.total == 2 and history_view.complete is True
        assert history_view.bound == 200
        service.input_history.clear(handle)

        assert service.session.revert_plan(
            handle, event_id="evt-1", scope="context")["plan_id"] == "p1"
        assert service.session.revert_commit(
            handle, "p1")["plan_id"] == "p1"
        assert service.session.revert_undo(handle)["performed"] is True
        assert service.session.branch_info(handle)["session_id"] == "ses_wrap"

        service.session.close(handle)
    print("✅ Runtime 包装（turn/queue/event/approval/command/config/cost/"
          "history/revert/branch 全量委托）")


def test_turn_stream_and_command_outcome():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_stream_")
        _seed(work, "ses_stream")
        runtimes: list[_FakeRuntime] = []

        def _factory(ref: SessionRef, *, restore=False):
            runtime = _FakeRuntime(ref, generation=2)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        handle = service.session.open(
            SessionRef(work, "ses_stream", 0), owner_id="u1")
        runtime = runtimes[0]
        runtime.stream_events = [
            DisplayEvent(type=TYPE_TEXT, delta="to"),
            DisplayEvent(type=TYPE_TEXT, delta="ken"),
            DisplayEvent(type=TYPE_DONE, content="token"),
        ]
        hooked: list[str] = []
        decisions: list[tuple] = []

        def _on_event(event):
            hooked.append(event.type)

        def _on_approval(info):
            decisions.append(info)
            return "approve"

        media = [{"type": "image", "data": "x"}]
        events = list(service.turn.stream(
            handle, "hi", media_parts=media, on_event=_on_event,
            on_approval=_on_approval, user_ts="2026-12-07T01:02:03Z"))
        assert [event.type for event in events] == [
            TYPE_TEXT, TYPE_TEXT, TYPE_DONE]
        assert "".join(
            event.delta for event in events if event.type == TYPE_TEXT) == (
                "token")
        assert hooked == [TYPE_TEXT, TYPE_TEXT, TYPE_DONE]
        assert runtime.last_payload["media_parts"] is media
        assert runtime.last_payload["ts"] == "2026-12-07T01:02:03Z"
        assert runtime.last_payload["on_approval"] is _on_approval
        assert callable(runtime.last_payload["on_event"])
        assert decisions == [], "审批回调由既有 run_turn 单源调用"

        # R4b：notice 即时通道透传到运行时（节奏提示 sleep 前可见）
        notices: list[tuple] = []
        runtime.last_payload = None
        list(service.turn.stream(
            handle, "with-notice",
            notice=lambda text, level="info": notices.append((text, level))))
        assert runtime.last_payload["notice"] is not None, runtime.last_payload
        runtime.last_payload["notice"]("⏱ 探针：1s 后继续", "info")
        assert notices == [("⏱ 探针：1s 后继续", "info")], notices

        # R4b：B7 pending 用户活动 → 来源通知（只读/幂等委托）
        lines = service.turn.user_activity(handle, reason="检测到待处理用户输入")
        assert lines and "已暂停" in lines[0], lines
        assert runtime.activity_reasons == ["检测到待处理用户输入"], \
            runtime.activity_reasons

        # R4b：提示前 boundary drain（幂等——第二次为空）
        rows = service.turn.boundary(handle)
        assert rows == (("background", "[后台任务 bg-1 完成] 结果 X"),), rows
        assert service.turn.boundary(handle) == ()
        assert runtime.boundary_calls == 2, runtime.boundary_calls

        runtime.stream_events = []
        runtime.stream_error = RuntimeError("boom")
        try:
            list(service.turn.stream(handle, "fail"))
        except HarnessError as exc:
            assert exc.code == "internal_error"
        else:
            raise AssertionError("turn.stream 必须把回合异常可见抛出")

        runtime.stream_error = None
        runtime.stream_block = True
        stream = service.turn.stream(handle, "blocked")
        stream.close()
        assert runtime.cancelled == 1, "未开始迭代时 close() 也必须取消"
        assert service.turn.status(handle).driver is not None
        assert service.turn.wait_settled(handle, timeout=5.0), \
            "retiring worker settle 后必须释放 driver lease"

        runtime.stream_block = False
        outcome = service.command.execute(
            handle, "/run", emit=lambda *_a: None,
            confirm=lambda *_a: True, select=lambda *_a: None,
            render_history=lambda *_a: None)
        assert isinstance(outcome, CommandOutcome)
        assert outcome.ok is True
        assert outcome.request_run == "next-turn"
        assert outcome.last_command_result is not None
        assert outcome.last_command_result.status == "ok"
        assert outcome.session_ref is None and outcome.new_handle is None
        assert [line.level for line in outcome.output] == ["info", "warn"]
        assert runtime.command_kwargs["confirm"] is not None
        assert runtime.command_kwargs["select"] is not None
        assert runtime.command_kwargs["render_history"] is not None

        old_ref = handle.session_ref
        switched = service.command.execute(handle, "/resume")
        assert switched.ok is True
        assert switched.session_ref is not None
        assert switched.session_ref.session_id == "ses-resumed"
        assert switched.new_handle is not None
        assert switched.new_handle.session_ref == switched.session_ref
        assert switched.new_handle.attachment.role == "controller"
        assert [row["session_id"]
                for row in service._host.list_sessions()] == ["ses-resumed"]
        _assert_error(lambda: service.turn.status(handle), "session_not_open")
        assert service.turn.submit(
            switched.new_handle, "after").accepted is True
        assert old_ref.session_id == "ses_stream"
        service.session.close(switched.new_handle)
    print("✅ turn.stream（token/display 增量、审批/媒体透传、取消/错误）"
          " + command.execute（request_run/结果/会话 rekey 新句柄）")


# ============================================================
# 6. Queue CRUD / Turn drive / driver lease（T1-T5）
# ============================================================

def test_queue_crud_and_in_flight():
    """queue.create/get + confirm/cancel 拒绝 + observer 写拒绝 +
    in_flight 不可改/删/清空 + max_depth/审计沿用。"""
    with _real_harness("harness_queue_", "ses_queue") as (service, handle,
                                                         runtime):
        audit: list[tuple] = []
        runtime.input_queue.set_event_sink(
            lambda event, data: audit.append((event, dict(data))))

        created = service.queue.create(
            handle, "user_text", "hello", source="webui")
        assert created.accepted and created.queued
        assert created.kind == "user_text" and created.item_id
        assert created.ts, created
        assert any(event == "enqueue"
                   and data.get("source") == "webui"
                   for event, data in audit), audit

        info = service.queue.get(handle, created.item_id)
        assert info is not None and info.in_flight is False
        assert info.text == "hello" and info.source == "webui"
        assert info.ts and info.ts == created.ts, (info, created)
        assert service.queue.get(handle, "in-missing") is None

        # R1/3B：list 与 list_items 收敛为同一 typed 分页 PageResult
        page = service.queue.list(handle)
        assert isinstance(page, PageResult), page
        assert isinstance(page.page, QueuePageMeta), page
        assert len(page.items) == 1, page
        assert page.items[0] == info
        assert page.page.depth == 1 and page.page.has_more is False
        assert page.page.next_cursor is None
        typed = service.queue.list_items(handle)
        assert isinstance(typed, PageResult), typed
        assert typed == page, (typed, page)
        assert isinstance(typed.items[0], QueueItemInfo), typed

        assert service.queue.update(
            handle, created.item_id, "edited") is True
        info = service.queue.get(handle, created.item_id)
        assert info is not None and info.text == "edited"
        assert service.queue.remove(handle, created.item_id) is True
        assert service.queue.get(handle, created.item_id) is None

        # command 创建（payload 支持 str / dict；source 默认 api）
        command = service.queue.create(handle, "command", "/cost")
        assert command.accepted and command.kind == "command"
        assert service.queue.get(handle, command.item_id).text == "/cost"
        assert service.queue.remove(handle, command.item_id) is True

        for kind in ("confirm", "cancel"):
            exc = _assert_error(
                lambda k=kind: service.queue.create(handle, k, {}),
                "queue_kind_forbidden")
            assert exc.details["kind"] == kind
        _assert_error(
            lambda: service.queue.create(handle, "user_text", "   "),
            "invalid_argument")
        _assert_error(
            lambda: service.queue.create(handle, "user_text", {"x": 1}),
            "invalid_argument")

        # observer 只读：create 写拒绝
        observer = service.attachment.attach(handle, "observer")
        obs_handle = SessionHandle(
            session_ref=handle.session_ref, attachment=observer,
            owner_id=handle.owner_id, lease_id=handle.lease_id)
        _assert_error(
            lambda: service.queue.create(obs_handle, "user_text", "x"),
            "permission_denied")

        # in_flight：只读（不可改/删/清空）
        hold1 = service.queue.create(handle, "user_text", "hold-1")
        hold2 = service.queue.create(handle, "user_text", "hold-2")
        queue_obj = runtime.input_queue
        handlers = queue_obj._handlers
        original = handlers.user_text
        gate = threading.Event()
        started = threading.Event()

        def _blocking(payload):
            started.set()
            gate.wait(timeout=5)
            return original(payload)

        handlers.user_text = _blocking
        worker = threading.Thread(
            target=lambda: queue_obj.process_until(
                hold1.item_id, timeout=10),
            daemon=True)
        try:
            worker.start()
            assert started.wait(timeout=5)
            deadline = time.time() + 5
            flying = None
            while time.time() < deadline:
                flying = service.queue.get(handle, hold1.item_id)
                if flying is not None and flying.in_flight:
                    break
                time.sleep(0.01)
            assert flying is not None and flying.in_flight is True, flying
            assert service.queue.update(
                handle, hold1.item_id, "nope") is False
            assert service.queue.remove(handle, hold1.item_id) is False
            assert service.queue.clear(handle) == 1
            assert service.queue.get(handle, hold2.item_id) is None
            assert service.queue.get(handle, hold1.item_id).in_flight is True
            gate.set()
            worker.join(timeout=15)
            assert service.queue.get(handle, hold1.item_id) is None
        finally:
            gate.set()
            handlers.user_text = original

        # max_depth：队列满 → accepted=False（可见 error；不静默丢弃）
        depth = runtime.input_queue.max_depth
        for index in range(depth):
            assert service.queue.create(
                handle, "user_text", f"m{index}").accepted
        overflow = service.queue.create(handle, "user_text", "overflow")
        assert overflow.accepted is False and overflow.error, overflow
        assert service.queue.clear(handle) == depth
    print("✅ queue CRUD（create/get/update/remove/clear；confirm/cancel 拒绝；"
          "observer 拒绝；in_flight 只读；max_depth/审计）")


def test_turn_stream_accepted_and_driver_lease():
    """TurnStream.accepted + 同会话单 driver（turn_busy）+ close 作用域。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_lease_")
        runtimes: list[_FakeRuntime] = []

        def _factory(ref: SessionRef, *, restore=False):
            runtime = _FinishGateRuntime(ref, generation=2)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        _seed(work, "ses_lease")
        handle = service.session.open(
            SessionRef(work, "ses_lease", 0), owner_id="u1")
        runtime = runtimes[-1]
        runtime.stream_events = [
            DisplayEvent(type=TYPE_TEXT, delta="ok")]

        stream = service.turn.stream(handle, "one")
        assert stream.accepted.accepted is True
        assert stream.accepted.item_id == "in-1"
        assert service.turn.status(handle).driver == {
            "kind": "stream", "item_id": "in-1", "state": "running"}
        runtime.input_queue.finish_gate.set()
        events = list(stream)
        assert [event.type for event in events] == [TYPE_TEXT]
        assert service.turn.status(handle).driver is None
        stream.close()
        assert runtime.cancelled == 0, "正常完成后的 close 不得取消新回合"

        runtime.stream_block = True
        blocked = service.turn.stream(handle, "blocked")
        _assert_error(
            lambda: service.turn.stream(handle, "second"), "turn_busy")
        _assert_error(lambda: service.turn.run(handle, "third"), "turn_busy")
        _assert_error(
            lambda: service.turn.drive(handle, "in-1"), "turn_busy")
        assert service.turn.status(handle).driver["kind"] == "stream"
        blocked.close()
        assert runtime.cancelled == 1
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service.turn.status(handle).driver is None

        # 已完成的旧 stream close 不得取消后续 driver 的回合
        runtime.stream_block = False
        finished = service.turn.stream(handle, "fast")
        list(finished)
        runtime.stream_block = True
        running = service.turn.stream(handle, "running")
        finished.close()
        assert runtime.cancelled == 1, "旧 stream close 只能作用于自己"
        assert service.turn.status(handle).driver["kind"] == "stream"
        running.close()
        assert runtime.cancelled == 2
        assert service.turn.wait_settled(handle, timeout=5.0)
        service.session.close(handle)
    print("✅ TurnStream.accepted + driver lease（turn_busy；close 只取消"
          "自己的回合）")


def test_turn_drive_fifo_and_command():
    """turn.drive 只驱动 FIFO 队首；user_text 事件 / command 结果。"""
    with _real_harness("harness_drive_", "ses_drive") as (service, handle,
                                                         _runtime):
        one = service.queue.create(handle, "user_text", "one")
        two = service.queue.create(handle, "user_text", "two")
        assert one.accepted and two.accepted
        assert one.ts and service.queue.get(handle, one.item_id).ts == one.ts
        assert service.queue.list_items(handle).items[0].ts == one.ts

        _assert_error(
            lambda: service.turn.drive(handle, two.item_id),
            "queue_not_ready")
        _assert_error(
            lambda: service.turn.drive(handle, "in-missing"),
            "queue_not_ready")
        assert service.queue.get(handle, one.item_id).in_flight is False

        hooked: list = []
        drive = service.turn.drive(
            handle, one.item_id, on_event=hooked.append)
        assert drive.accepted.accepted and drive.accepted.kind == "user_text"
        assert drive.accepted.item_id == one.item_id
        assert drive.accepted.ts == one.ts, drive.accepted
        assert drive.result is None or drive.result.final_content
        events = list(drive.events)
        assert events, "user_text drive 必须产出既有 DisplayEvent"
        assert hooked == events, "on_event 与 events 同源可见"
        result = drive.result
        assert result is not None and result.final_content == "harness-ok"

        drive = service.turn.drive(handle, two.item_id)
        list(drive.events)
        assert drive.result.final_content == "harness-ok"

        # command：既有命令 handler 结果（QueueItemResult）
        command = service.queue.create(
            handle, "command", {"text": "/cost"}, source="webui")
        command_ts = service.queue.get(handle, command.item_id).ts
        assert command_ts, "command 条目也必须有真实受理 ts"
        lines: list[str] = []
        cdrive = service.turn.drive(
            handle, command.item_id,
            emit=lambda text, level="info": lines.append(text))
        assert cdrive.accepted.kind == "command"
        assert cdrive.accepted.ts == command_ts, cdrive.accepted
        cresult = cdrive.result
        assert cresult is not None and cresult.kind == "command"
        assert cresult.ok is True and cresult.error == ""
        assert lines and any("成本统计" in line for line in lines), lines
        assert service.queue.get(handle, command.item_id) is None

        # 会话变更命令（/new）经 drive：Host rekey + 可续接句柄
        switch = service.queue.create(handle, "command", {
            "text": "/new",
            "ctx_kwargs": {"confirm": lambda *_a: True}})
        switched = service.turn.drive(handle, switch.item_id)
        assert switched.result.ok is True
        assert switched.handle is not None
        assert service.turn.run(
            switched.handle, "after-new").final_content == "harness-ok"
    print("✅ turn.drive（FIFO 队首/queue_not_ready；user_text 事件；"
          "command QueueItemResult；会话变更 rekey）")


def test_turn_drive_atomic_claim_race():
    """R4：drive 原子认领后并发 remove/clear 只作用于非目标；不消费非目标。"""
    with _real_harness("harness_drive_atomic_", "ses_drive_atomic") as (
            service, handle, runtime):
        queue_obj = runtime.input_queue
        handlers = queue_obj._handlers
        original = handlers.user_text
        gate = threading.Event()
        started = threading.Event()
        calls: list[str] = []

        def _blocking(payload):
            calls.append(str(payload.get("task") or ""))
            started.set()
            gate.wait(timeout=10)
            return original(payload)

        handlers.user_text = _blocking
        try:
            target = service.queue.create(handle, "user_text", "target")
            other = service.queue.create(handle, "user_text", "other")
            assert target.accepted and other.accepted
            drive = service.turn.drive(handle, target.item_id)
            assert drive.accepted.ts == target.ts
            assert started.wait(timeout=5), "drive worker 未开始消费目标"
            # 两线程并发：drive worker 已原子认领目标；remove/clear 只能
            # 作用于非目标——目标 in_flight 只读，其他 pending 可被清空。
            assert service.queue.remove(handle, target.item_id) is False
            assert service.queue.clear(handle) == 1
            flying = service.queue.get(handle, target.item_id)
            assert flying is not None and flying.in_flight is True, flying
            assert flying.ts == target.ts
            assert service.queue.remove(handle, other.item_id) is False
            gate.set()
            events = list(drive.events)
            assert events
            assert drive.result is not None
            assert drive.result.final_content == "harness-ok"
            assert calls == ["target"], calls
            assert service.queue.get(handle, target.item_id) is None
            assert service.queue.get(handle, other.item_id) is None
        finally:
            gate.set()
            handlers.user_text = original

        # 目标在 drive 前已被 remove/clear：queue_not_ready，且不消费任何条目
        for action in ("remove", "clear"):
            target2 = service.queue.create(handle, "user_text", "target-2")
            other2 = service.queue.create(handle, "user_text", "other-2")
            assert target2.accepted and other2.accepted
            calls.clear()
            if action == "remove":
                assert service.queue.remove(handle, target2.item_id) is True
                remaining = other2.item_id
            else:
                assert service.queue.clear(handle) == 2
                remaining = ""
            _assert_error(
                lambda t=target2.item_id: service.turn.drive(handle, t),
                "queue_not_ready")
            assert calls == [], "queue_not_ready 不得消费任何条目"
            if remaining:
                assert service.queue.get(handle, remaining) is not None
                assert service.queue.remove(handle, remaining) is True
            else:
                assert service.queue.get(handle, other2.item_id) is None
    print("✅ turn.drive 原子认领（并发 remove/clear 不消费非目标；"
          "queue_not_ready 可见）")


def test_turn_run_on_event_real():
    """turn.run(on_event) 透传既有 DisplayEvent 回调。"""
    with _real_harness("harness_run_event_", "ses_run_event") as (
            service, handle, _runtime):
        seen: list = []
        result = service.turn.run(handle, "hello", on_event=seen.append)
        assert result.final_content == "harness-ok"
        assert any(event.type == TYPE_TEXT for event in seen), seen
        assert service.turn.status(handle).driver is None
    print("✅ turn.run(on_event)（既有 DisplayEvent 回调透传）")


def test_queue_drive_scoped_per_runtime():
    """每个 ProductRuntime 独立 InputQueue/驱动回调（item id 可重名）。"""
    with _real_harness("harness_scope_", "ses_scope_a") as (
            service, handle_a, _runtime_a):
        work = handle_a.session_ref.work_dir
        _seed(work, "ses_scope_b")
        handle_b = service.session.open(
            SessionRef(work, "ses_scope_b", 0), owner_id="real-b")
        item_a = service.queue.create(handle_a, "user_text", "A")
        item_b = service.queue.create(handle_b, "user_text", "B")
        assert item_a.item_id == item_b.item_id, (
            "独立 InputQueue 的编号可重名——驱动槽必须按 runtime 隔离")
        drive_a = service.turn.drive(handle_a, item_a.item_id)
        events_a = list(drive_a.events)
        drive_b = service.turn.drive(handle_b, item_b.item_id)
        events_b = list(drive_b.events)
        assert events_a and events_b, (events_a, events_b)
        assert drive_a.result.final_content == "harness-ok"
        assert drive_b.result.final_content == "harness-ok"
    print("✅ queue/drive 按 ProductRuntime 隔离（同名 item_id 不串会话）")


def test_turn_submit_then_stream_no_duplicate():
    """turn.submit 后 pending；turn.stream accepted 先于事件；不重复入队。"""
    with _real_harness("harness_submit_stream_", "ses_submit_stream") as (
            service, handle, runtime):
        submitted = service.turn.submit(handle, "queued")
        assert submitted.accepted is True
        status = service.turn.status(handle)
        assert status.pending.page.depth == 1 and status.pending.items[0].item_id == (
            submitted.item_id)

        # 卡住首条（submit 的）handler，稳定观察 stream 是否只入队自己一条
        queue_obj = runtime.input_queue
        handlers = queue_obj._handlers
        original = handlers.user_text
        gate = threading.Event()
        first = [True]

        def _blocking(payload):
            if first[0]:
                first[0] = False
                gate.wait(timeout=5)
            return original(payload)

        handlers.user_text = _blocking
        try:
            stream = service.turn.stream(handle, "streamed")
            assert stream.accepted.accepted is True
            assert stream.accepted.item_id
            assert stream.accepted.item_id != submitted.item_id
            deadline = time.time() + 5
            while time.time() < deadline:
                if queue_obj.in_flight == submitted.item_id:
                    break
                time.sleep(0.01)
            assert queue_obj.in_flight == submitted.item_id
            # stream 只把**自己的一条**加入 pending（不是重复入队）
            status = service.turn.status(handle)
            assert status.pending.page.depth == 1, status
            assert status.in_flight["item_id"] == submitted.item_id
            gate.set()
            events = list(stream)
            assert events, "stream 自己的条目必须产出事件"
            assert service.turn.status(handle).pending.page.depth == 0
        finally:
            gate.set()
            handlers.user_text = original
    print("✅ turn.submit + turn.stream（accepted 先于事件；FIFO 不重复入队）")


# ============================================================
# 6b. PLAN-000417：队列属于会话（切换/取消/in_flight/单源入队/DTO）
# ============================================================

def test_queue_owned_by_session_on_new():
    """A/D/E：/new 成功 → 旧队列关闭、pending 不迁移、旧 handle 失效、
    new_handle；in_flight 的 /new 在旧队列 close 后独立完成。"""
    with _real_harness("harness_owner_new_", "ses_owner_new") as (
            service, handle, runtime):
        old_queue = runtime.input_queue
        audit: list[tuple] = []
        old_queue.set_event_sink(
            lambda event, data: audit.append((event, dict(data))))

        u0 = service.queue.create(handle, "user_text", "u0")
        switch = service.queue.create(handle, "command", {
            "text": "/new",
            "ctx_kwargs": {"confirm": lambda *_a: True}})
        u1 = service.queue.create(handle, "user_text", "u1")
        assert service.turn.status(handle).pending.page.depth == 3

        # U0 在 S0 执行（FIFO 队首）
        first = service.turn.drive(handle, u0.item_id)
        events0 = list(first.events)
        assert events0 and first.result.final_content == "harness-ok"

        switched = service.turn.drive(handle, switch.item_id)
        assert switched.result is not None and switched.result.ok is True
        # A：成功切换的可见归类（取消 != 成功换会话）
        assert switched.result.status == "session_changed", switched.result
        assert switched.handle is not None
        assert switched.handle.session_ref != handle.session_ref
        # 旧队列 closed；pending（u1）不迁移
        assert old_queue.closed is True
        assert old_queue.depth == 0, "旧 pending 不得迁移"
        # E：/new 条目在旧队列 close（handler 内发生）之后独立完成
        assert old_queue.in_flight is None
        assert any(event == "consumed"
                   and data.get("item_id") == switch.item_id
                   for event, data in audit), audit
        # 新会话新空队列；U1 不进入 S1
        assert runtime.input_queue is not old_queue
        assert runtime.input_queue.depth == 0
        assert service.queue.get(switched.handle, u1.item_id) is None
        # 旧 handle 失效；new_handle 可继续入队/驱动
        _assert_error(lambda: service.turn.status(handle), "session_not_open")
        status = service.turn.status(switched.handle)
        assert status.pending.page.depth == 0 and status.in_flight is None
        after = service.queue.create(switched.handle, "user_text", "after")
        drove = service.turn.drive(switched.handle, after.item_id)
        list(drove.events)
        assert drove.result.final_content == "harness-ok"
    print("✅ /new 成功：旧队列 closed/pending 丢弃/new_handle/旧 handle 失效；"
          "in_flight 独立完成；S1 空队列")


def test_new_cancel_keeps_session_and_queue():
    """B：/new 取消 → 旧 session/队列保持、cancelled 可见、无 new_handle；
    drive 注入 confirm/select 与 command.execute 同源。"""
    with _real_harness("harness_owner_cancel_", "ses_owner_cancel") as (
            service, handle, runtime):
        queue_obj = runtime.input_queue
        keep = service.queue.create(handle, "user_text", "keep-me")

        outcome = service.command.execute(
            handle, "/new", confirm=lambda *_a: False)
        assert outcome.ok is True
        assert outcome.cancelled is True and outcome.status == "cancelled"
        assert outcome.session_ref is None and outcome.new_handle is None
        assert runtime.input_queue is queue_obj and queue_obj.closed is False
        assert service.queue.get(handle, keep.item_id) is not None
        assert service.turn.status(handle).pending.page.depth == 1
        assert any("已取消" in line.text for line in outcome.output), (
            outcome.output)

        # drive 级 confirm 注入：取消同样不产生 handle / 不换队列
        assert service.queue.remove(handle, keep.item_id) is True
        switch = service.queue.create(handle, "command", "/new")
        cancelled = service.turn.drive(
            handle, switch.item_id, confirm=lambda *_a: False)
        assert cancelled.result.ok is True
        assert cancelled.result.cancelled is True
        assert cancelled.result.status == "cancelled"
        assert cancelled.handle is None
        assert runtime.input_queue is queue_obj and queue_obj.closed is False

        # drive 级 select 注入：会话选择取消 → 可见 cancelled（不换会话）
        choose = service.queue.create(
            handle, "command", "/sessions resume main")
        picked = service.turn.drive(handle, choose.item_id,
                                    select=lambda *_a: None)
        assert picked.result.ok is True
        assert picked.result.cancelled is True
        assert picked.result.status == "cancelled"
        assert picked.handle is None
        assert runtime.input_queue is queue_obj and queue_obj.closed is False

        # 取消不丢弃既有 pending（旧 session/queue 保持）
        keep2 = service.queue.create(handle, "user_text", "keep-2")
        assert service.queue.get(handle, keep2.item_id) is not None
        assert service.turn.status(handle).pending.page.depth == 1
        assert service.queue.clear(handle) == 1
    print("✅ /new 取消：旧队列保持 + cancelled 可见 + 无 new_handle；"
          "drive confirm/select 注入")


def test_session_switch_paths_share_queue_ownership():
    """C：/sessions fork|resume、/cd、/workspace use 全部走同一队列所有权
    路径（旧队列 closed、pending 不迁移、rekey 新句柄、旧句柄失效）。"""
    with scoped_user_config(prefix="harness_home_"):
        first = _work("harness_switch_a_")
        second = _work("harness_switch_b_")
        third = _work("harness_switch_c_")
        for path in (first, second, third):
            write_config(path, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(first, "ses_switch_a", [{"role": "user", "content": "hi"}])
        _seed(first, "ses_switch_b", [{"role": "user", "content": "b"}])
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            runtimes: list = []

            def _make(ref, *, restore=False):
                runtime = ProductRuntime(
                    provider="fake", api_key="k", work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")
                runtimes.append(runtime)
                return runtime

            service = HarnessService(first, runtime_factory=_make)
            for path in (first, second, third):
                service.workspace.create(path)
            from deeparche.product.orch.workspaces import add_workspace
            for path in (second, third):
                add_workspace(path)    # 自身真源自声明
            add_workspace(third, work_dir=second)  # second 上下文可见 third
            handle = service.session.open(
                SessionRef(first, "ses_switch_a", 0), owner_id="real")
            runtime = runtimes[-1]
            assert service.turn.run(handle, "seed").final_content == "harness-ok"

            def _switch(command: str):
                nonlocal handle
                before_queue = runtime.input_queue
                pending = service.queue.create(
                    handle, "user_text", "pending")
                outcome = service.command.execute(handle, command)
                assert outcome.ok is True, (command,
                                            outcome.last_command_result)
                assert outcome.status == "session_changed", (command, outcome)
                assert outcome.new_handle is not None, command
                assert (outcome.new_handle.session_ref
                        != handle.session_ref), command
                assert before_queue.closed is True, command
                assert before_queue.depth == 0, command
                assert runtime.input_queue is not before_queue, command
                assert runtime.input_queue.depth == 0, command
                assert service.queue.get(
                    outcome.new_handle, pending.item_id) is None, command
                _assert_error(lambda: service.turn.status(handle),
                              "session_not_open")
                handle = outcome.new_handle

            _switch("/sessions fork")
            _switch("/sessions resume main ses_switch_b")
            _switch(f'/cd "{second}"')
            _switch(f'/workspace use "{third}"')
            service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 会话切换路径单一（fork/resume/cd/workspace use：旧队列关闭 + "
          "pending 不迁移 + rekey）")


def test_command_audit_survives_workspace_switch():
    """F3b：/cd、/workspace use 的 sys_command 成对落新 session，旧 session 零写入。"""
    def _sys_rows(work: str, sid: str) -> list[dict]:
        store = make_session_store(sessions_dir(work))
        journal = store.open_journal(sid, read_only=True)
        try:
            events = list(journal.iter_events())
        finally:
            journal.close()
        return [dict(event.get("payload") or {}) for event in events
                if event.get("kind") == "sys_command"]

    def _assert_pair(rows: list[dict], text: str) -> None:
        ins = [row for row in rows
               if row.get("direction") == "input" and row.get("text") == text]
        assert len(ins) == 1, (text, rows)
        outs = [row for row in rows
                if row.get("direction") == "output"
                and row.get("call_id") == ins[0].get("call_id")]
        assert len(outs) == 1, (text, rows)

    def _no_audit_warnings(caught) -> None:
        assert not any("命令审计" in str(item.message) for item in caught), (
            [str(item.message) for item in caught])

    with scoped_user_config(prefix="harness_home_"):
        first = _work("harness_audit_a_")
        second = _work("harness_audit_b_")
        third = _work("harness_audit_c_")
        for path in (first, second, third):
            write_config(path, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(first, "ses_audit_a", [{"role": "user", "content": "hi"}])
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k", work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(first, runtime_factory=_make)
            for path in (first, second, third):
                service.workspace.create(path)
            from deeparche.product.orch.workspaces import add_workspace
            for path in (second, third):
                add_workspace(path)    # 自身真源自声明
            add_workspace(third, work_dir=second)  # second 上下文可见 third
            handle = service.session.open(
                SessionRef(first, "ses_audit_a", 0), owner_id="real")
            old_first_sid = handle.session_ref.session_id
            first_before = len(_sys_rows(first, old_first_sid))

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                cd = service.command.execute(handle, f'/cd "{second}"')
            _no_audit_warnings(caught)
            assert cd.ok is True and cd.status == "session_changed", cd
            assert cd.new_handle is not None
            handle = cd.new_handle
            second_sid = handle.session_ref.session_id
            assert handle.session_ref.work_dir == second
            assert len(_sys_rows(first, old_first_sid)) == first_before, (
                "/cd 不得向旧 session 追加审计")

            # /cd 的新 session 是 pending：首条非生命周期命令物化时把
            # input/output 成对同步进新 journal。
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                assert service.command.execute(handle, "/help").ok is True
            _no_audit_warnings(caught)
            second_rows = _sys_rows(second, second_sid)
            _assert_pair(second_rows, f'/cd "{second}"')

            second_before = len(second_rows)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                use = service.command.execute(
                    handle, f'/workspace use "{third}"')
            _no_audit_warnings(caught)
            assert use.ok is True and use.status == "session_changed", use
            assert use.new_handle is not None
            handle = use.new_handle
            third_sid = handle.session_ref.session_id
            assert handle.session_ref.work_dir == third
            assert len(_sys_rows(second, second_sid)) == second_before, (
                "/workspace use 不得向旧 session 追加审计")

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                assert service.command.execute(handle, "/help").ok is True
            _no_audit_warnings(caught)
            _assert_pair(_sys_rows(third, third_sid),
                         f'/workspace use "{third}"')
            service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ /cd、/workspace use：审计成对落新 session；旧 session 零写入")


def test_submit_drive_events_and_queue_create_attachments():
    """F/G/H/K：submit→drive 事件完整（无槽 warning 不空流）；queue.create
    附件入队→drive；失败回滚；QueueItemInfo attachments/media 投影；
    queue.list/list_items 同一 typed 页。"""
    with _real_harness("harness_owner_attach_", "ses_owner_attach") as (
            service, handle, runtime):
        submitted = service.turn.submit(handle, "submitted")
        assert submitted.accepted is True
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            drive = service.turn.drive(handle, submitted.item_id)
            events = list(drive.events)
        assert events and any(event.type == TYPE_TEXT for event in events)
        assert drive.result.final_content == "harness-ok"
        assert any("没有驱动回调槽" in str(item.message) for item in caught), (
            [str(item.message) for item in caught])

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        image = service.input.attach(handle, "probe.png", "image/png", png)
        runtime.components.loop.capabilities = {
            "modalities": ["text", "image"]}
        created = service.queue.create(
            handle, "user_text", "with-attachment",
            attachments=[image.attachment_id], attachment_media="auto")
        assert created.accepted is True
        info = service.queue.get(handle, created.item_id)
        # H：payload 单源投影（附件/媒体摘要；不暴露路径/base64）
        assert len(info.attachments) == 1, info.attachments
        assert info.attachments[0]["display_name"] == "probe.png"
        assert "path" not in info.attachments[0]
        assert info.media_parts and info.media_parts[0]["mime_type"] == (
            "image/png")
        assert all("media_base64" not in row and "media_path" not in row
                   for row in info.media_parts)
        typed = service.queue.list_items(handle)
        assert typed.items and typed.items[0] == info, (typed, info)
        # K/3B：list 与 list_items 同一 typed 页（不再有 legacy dict 行）
        listed = service.queue.list(handle)
        assert isinstance(listed, PageResult) and listed == typed

        # G：queue.create(user_text, attachments) → drive 附件进入
        drove = service.turn.drive(handle, created.item_id)
        list(drove.events)
        assert drove.result.final_content == "harness-ok"
        # drive 成功不回滚绑定：bound 附件不可 drop
        _assert_error(
            lambda: service.input.drop(handle, image.attachment_id),
            "attachment_already_bound")

        # G：入队失败（队列满）→ 附件绑定回滚到 ready（可 drop）
        rollback = service.input.attach(
            handle, "rollback.png", "image/png", png)
        depth = runtime.input_queue.max_depth
        fillers = [service.queue.create(
            handle, "user_text", f"fill-{index}") for index in range(depth)]
        assert all(item.accepted for item in fillers), "队列应可填满"
        rejected = service.queue.create(
            handle, "user_text", "overflow",
            attachments=[rollback.attachment_id])
        assert rejected.accepted is False and rejected.error, rejected
        assert service.input.drop(handle, rollback.attachment_id) is True
        assert service.queue.clear(handle) == depth
    print("✅ submit→drive 事件完整（无槽 warning）；queue.create 附件"
          "→drive；失败回滚；QueueItemInfo 附件/媒体；typed 页统一")


def test_queue_slot_cleanup_stream_guard_and_reload_contract():
    """J/I：remove/clear 清 drive 槽；stream 条目不可二次 drive；无槽/一次性
    回调不空流；reload_workspace queue=cleared/preserved 契约保持。"""
    with _real_harness("harness_owner_slots_", "ses_owner_slots") as (
            service, handle, runtime):
        def _slot_ids() -> set[str]:
            return {item_id for runtime_key, item_id in service._drive_slots
                    if runtime_key == id(runtime)}

        first = service.queue.create(handle, "user_text", "first")
        assert first.item_id in _slot_ids()
        assert service.queue.remove(handle, first.item_id) is True
        assert first.item_id not in _slot_ids()

        second = service.queue.create(handle, "user_text", "second")
        assert second.item_id in _slot_ids()
        assert service.queue.clear(handle) == 1
        assert _slot_ids() == set()

        # stream 条目由直接回调消费（一次性）——完成后不可再 drive
        stream = service.turn.stream(handle, "streamed")
        stream_item = stream.accepted.item_id
        assert stream_item and list(stream), "stream 必须产出事件"
        _assert_error(
            lambda: service.turn.drive(handle, stream_item), "queue_not_ready")
        # 显式 stream-owned 标记：drive 拒绝而非静默空流
        owned = runtime.input_queue.enqueue(
            "user_text", {"task": "owned", "_stream_owned": True},
            source="api")
        assert owned.accepted and owned.item_id
        try:
            service.turn.drive(handle, owned.item_id)
        except HarnessError as exc:
            assert exc.code == "queue_not_ready", exc
            assert exc.details.get("reason") == "stream_owned", exc.details
        else:
            raise AssertionError("stream-owned 条目必须拒绝二次 drive")
        assert runtime.input_queue.remove(owned.item_id) is True

        # I：reload_workspace 结果契约（cleared / preserved）
        target = _work("harness_owner_reload_target_")
        write_config(target, "deeparche.toml", _TOML, encoding="utf-8")
        service.workspace.create(target)
        from deeparche.product.orch.workspaces import add_workspace
        add_workspace(target)  # 目标自身 local 真源自声明（local 遮蔽 user）
        old_queue = runtime.input_queue
        pending = service.queue.create(handle, "user_text", "keep")
        result = runtime.reload_workspace(target)
        assert result.get("ok") is True and result.get("noop") is False, result
        assert result.get("queue") == "cleared", result
        assert old_queue.closed is True and old_queue.depth == 0
        assert runtime.input_queue is not old_queue
        assert runtime.input_queue.depth == 0
        assert pending.item_id not in {
            row["item_id"] for row in runtime.input_queue.list_pending()}

        kept = runtime.input_queue.enqueue(
            "user_text", {"task": "kept"}, source="api")
        assert kept.accepted
        queue_after = runtime.input_queue
        noop = runtime.reload_workspace(target)
        assert noop.get("ok") is True and noop.get("noop") is True, noop
        assert noop.get("queue") == "preserved", noop
        assert runtime.input_queue is queue_after
        assert queue_after.closed is False and queue_after.depth == 1

        missing = _work("harness_owner_reload_missing_")
        failed = runtime.reload_workspace(missing)
        assert failed.get("ok") is False, failed
        assert failed.get("queue") == "preserved", failed
        assert runtime.input_queue is queue_after and queue_after.depth == 1
        queue_after.clear_pending()
        runtime.close()
    print("✅ remove/clear 清槽；stream 不可二次 drive；reload queue 契约"
          "（cleared/preserved）")


def test_startup_capabilities_projection():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_projection_")
        _seed(work, "ses_projection")
        runtimes: list[_FakeRuntime] = []

        def _factory(ref: SessionRef, *, restore=False):
            runtime = _FakeRuntime(ref, generation=2)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        handle = service.session.open(
            SessionRef(work, "ses_projection", 0), owner_id="u1")
        info = service.startup(handle)
        assert isinstance(info, StartupInfo)
        assert info.session_ref == handle.session_ref
        assert info.work_dir == work
        assert info.provider == "fake" and info.model == "fake-model"
        assert info.protocol == "compatible"
        assert info.endpoint == "https://fake.local"
        assert info.thinking is True and info.thinking_effort == "high"
        assert info.agent == "code"
        assert info.sandbox_mode == "passthrough"
        assert info.sandbox_effective == "SimpleNamespace"
        assert info.trust_policy == "explicit"
        assert info.trust is not None and info.trust.path == work
        assert info.provider_name == "Fake Provider"
        assert info.model_map == {"wire-x": "profile-x"}
        assert info.pricing_source == "精确（fake）"
        assert info.subagent_configs == ("builder", "code")
        assert info.subagent_policy["enabled"] is True
        assert info.subagent_policy["max_depth"] == 3
        assert len(info.trust_paths) == 6
        assert all(isinstance(cp, ConfigPathInfo)
                   for cp in info.trust_paths)
        assert {cp.tier for cp in info.trust_paths} == {"本地级", "用户级"}
        assert all(cp.root for cp in info.trust_paths)
        assert info.snapshot_unavailable_reason == ""

        caps = service.capabilities(handle)
        assert isinstance(caps, CapabilitiesInfo)
        assert caps == info.capabilities
        assert caps.tools == ("t1", "t2")
        assert caps.commands[0].name == "/cost"
        assert caps.skills[0].name == "skill-a"
        assert caps.mcp[0].name == "mcp-a" and caps.mcp[0].connected
        assert caps.presets[0].name == "code" and caps.presets[0].active
        assert caps.presets[0].default is True
        assert caps.compaction.max_tokens == 128000
        assert caps.compaction.tail_turns == 3
        assert caps.user_tools == ("user-tool",)
        assert caps.agent_options[0].name == "code"
        assert caps.agent_options[0].description == "主代理"
        assert caps.model_efforts.model == "fake-model"
        assert "high" in caps.model_efforts.efforts
        assert caps.providers[0].name == "fake"
        assert caps.providers[0].display == "Fake Provider"
        assert caps.providers[0].default_model == "fake-model"
        assert caps.providers[0].models == ("fake-model",)
        assert caps.providers[0].base_url == "https://fake.local"
        assert caps.media.modalities == ("text", "image")
        assert caps.media.attachment_media == "path"
        for value in (info, caps, caps.commands[0], caps.compaction,
                      caps.agent_options[0], caps.providers[0], caps.media):
            assert value.__class__.__module__ == "deeparche.product.harness.contracts"
        service.session.close(handle)
    print("✅ startup/capabilities 只读投影（模型/沙箱/信任/工具/命令/"
          "技能/MCP/预设/压缩；稳定 DTO）")


# ============================================================
# 6. 真实 ProductRuntime 单源回合（一次装配）
# ============================================================

_TOML = """\
[approval]
tool_confirmation = false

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

    def chat_stream(self, messages, tools=None, capabilities=None,
                    format=None, **kwargs):
        yield {"type": "text", "delta": "harness-ok"}
        yield {"type": "done", "usage": Usage(input_tokens=1,
                                               output_tokens=1)}


_SNAPSHOT_TOML = """\
[approval]
tool_confirmation = false

[snapshot]
enabled = false

[providers.alpha]
name = "Alpha"
base_url = "https://alpha.local"
api_key = "${ALPHA_KEY}"
protocol = "compatible"
models = ["alpha-model"]
default_model = "alpha-model"
pricing = "alpha-price"

[providers.beta]
name = "Beta"
base_url = "https://beta.local"
api_key = "${BETA_KEY}"
protocol = "compatible"
models = ["beta-model"]
default_model = "beta-model"
pricing = "beta-price"

[models.alpha-model]
modalities = ["text", "image"]
thinking = true
thinking_effort = "high"
thinking_efforts = ["low", "high"]

[models.beta-model]
modalities = ["text"]
thinking = false
thinking_effort = "low"
thinking_efforts = ["low"]

[cost.presets.alpha-price]
input_price = 9.0
output_price = 27.0
reasoning_price = 27.0
cache_read_price = 1.0

[cost.presets.beta-price]
input_price = 1.0
output_price = 2.0
reasoning_price = 2.0
cache_read_price = 0.1
"""


def _snapshot_factory(provider: str, model: str, *,
                      agent: str | None = None):
    from deeparche.product.api import ProductRuntime

    def _make(ref, *, restore=False):
        # restore 由 HarnessService 按 open(False)/resume(True) 传入——
        # 测试不再硬编码，直接验证注入 factory 协议。
        return ProductRuntime(
            provider=provider, model=model, api_key="k",
            work_dir=ref.work_dir, session_id=ref.session_id or None,
            load_env=False, sandbox_mode="passthrough",
            restore_product_state=restore, agent=agent)

    return _make


def _checkpoint_of(work: str, sid: str) -> dict:
    loaded = make_session_store(sessions_dir(work)).load_window(sid)
    return dict((loaded or {}).get("checkpoint") or {})


def _anchor_snapshot(runtime) -> tuple:
    """(model_ref.spec.id, model_ref.model, subagent.active_spec.id) 快照。"""
    ref = getattr(runtime.components, "model_ref", None) or {}
    mgr = getattr(runtime, "_subagent_mgr", None)
    deps = getattr(mgr, "_deps", None)
    return (getattr(ref.get("spec"), "id", ""), ref.get("model"),
            getattr(getattr(deps, "active_spec", None), "id", ""))


def _effective_targets(runtime) -> dict:
    """通道 C（summarize/title/reviewer）的 effective (provider, model)。"""
    svc = runtime.model_calls
    out = {}
    for name in ("summarize", "title", "reviewer"):
        spec = svc.spec(name)
        targets = svc._resolve_targets(spec, svc.call_config(name))
        out[name] = (svc.effective_provider(name), targets[0]["model"])
    return out


def test_session_config_snapshot_open_resume():
    """PLAN-000418 T1-T4：首次快照 / open 不恢复 / resume 恢复 / 失败可见。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_snapshot_")
        write_config(work, "deeparche.toml", _SNAPSHOT_TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            # E + A + D：pending 不落盘；首次 turn 落盘 active 快照；
            # thinking_effort 默认不写，仅 /thinking 显式写。
            alpha = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = alpha.session.create(work)
            sid = handle.session_ref.session_id
            assert sid and sid not in _seed_session_ids(work), \
                "session.create 只建内存 pending"
            info0 = alpha.session.restore_info(handle)
            assert info0.source == "none" and info0.restored is False, info0
            assert info0.restore_requested is False, info0
            assert info0.restore_applied is False, info0
            assert info0.restore_skipped_reason == "open_no_restore", info0
            assert info0.active_provider == "alpha"
            assert info0.active_model == "alpha-model"

            result = alpha.turn.run(handle, "hello")
            assert result.final_content == "harness-ok"
            assert sid in _seed_session_ids(work), "首次 turn 物化会话索引"
            cp = _checkpoint_of(work, sid)
            assert cp.get("provider") == "alpha", cp
            assert cp.get("model") == "alpha-model", cp
            assert cp.get("agent") == "code", cp
            assert "thinking_effort" not in cp, \
                f"初始快照不得写模型默认 effort: {cp}"
            assert "agent_type" not in cp, \
                f"快照 helper 不得写 agent_type: {cp}"

            out = alpha.command.execute(handle, "/thinking high")
            assert out.ok is True, out.last_command_result
            cp = _checkpoint_of(work, sid)
            assert cp.get("thinking_effort") == "high", cp
            alpha.session.close(handle)

            # F：session.open 不应用产品配置恢复（beta 启动配置保持 active）。
            beta_open = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model"))
            opened = beta_open.session.open(
                SessionRef(work, sid, 0), owner_id="open")
            oi = beta_open.session.restore_info(opened)
            assert oi.source == "none" and oi.restored is False, oi
            assert oi.restore_requested is False, oi
            assert oi.restore_applied is False, oi
            assert oi.restore_skipped_reason == "open_no_restore", oi
            assert oi.saved_provider == "alpha", oi
            assert oi.saved_model == "alpha-model", oi
            assert oi.active_provider == "beta", oi
            assert oi.active_model == "beta-model", oi
            assert beta_open.startup(opened).model == "beta-model"
            beta_open.session.close(opened)

            # A：以 beta 启动配置 resume -> 快照 alpha 全面生效。
            beta_resume = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model"))
            resumed = beta_resume.session.resume(
                SessionRef(work, sid, 0), owner_id="resume")
            ri = beta_resume.session.restore_info(resumed)
            assert ri.source == "checkpoint" and ri.restored is True, ri
            assert ri.restore_requested is True, ri
            assert ri.restore_applied is True, ri
            assert ri.restore_skipped_reason == "", ri
            assert ri.saved_provider == "alpha", ri
            assert ri.saved_model == "alpha-model", ri
            assert ri.saved_agent == "code", ri
            assert ri.saved_effort == "high", ri
            assert ri.active_provider == "alpha", ri
            assert ri.active_model == "alpha-model", ri
            assert ri.active_agent == "code", ri
            assert ri.active_effort == "high", ri
            startup = beta_resume.startup(resumed)
            assert startup.provider == "alpha", startup
            assert startup.model == "alpha-model", startup
            assert startup.agent == "code", startup
            assert startup.thinking is True, startup
            assert startup.thinking_effort == "high", startup
            assert startup.pricing_source == "精确（alpha-price）", \
                startup.pricing_source
            caps = beta_resume.capabilities(resumed)
            assert caps.model_efforts.model == "alpha-model", caps
            assert "image" in caps.media.modalities, caps.media
            runtime = beta_resume._host.get(resumed.session_ref)
            assert runtime._provider == "alpha", runtime._provider
            assert runtime._model == "alpha-model", runtime._model
            assert runtime._active_provider == "alpha", runtime._active_provider
            assert runtime._active_model == "alpha-model", runtime._active_model
            assert runtime._active_agent == "code", runtime._active_agent
            ctx = runtime.command_context()
            assert ctx.provider == "alpha" and ctx.model == "alpha-model", ctx
            assert getattr(ctx.active_spec, "id", "") == "alpha", ctx
            assert runtime.components.cost_tracker.pricing.input_price == 9.0
            beta_resume.session.close(resumed)

            # C：快照 provider 凭证不可用 -> restored=false + 可见原因。
            os.environ.pop("ALPHA_KEY", None)
            c_resume = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model"))
            fell = c_resume.session.resume(
                SessionRef(work, sid, 0), owner_id="fallback")
            fi = c_resume.session.restore_info(fell)
            assert fi.source == "fallback" and fi.restored is False, fi
            assert fi.restore_requested is True, fi
            assert fi.restore_applied is False, fi
            assert fi.restore_skipped_reason == "fallback", fi
            assert "凭证不可用" in fi.fallback_reason, fi
            assert fi.active_provider == "beta", fi
            assert fi.active_model == "beta-model", fi
            fs = c_resume.startup(fell)
            assert fs.provider == "beta" and fs.model == "beta-model", fs
            c_resume.session.close(fell)
            os.environ["ALPHA_KEY"] = "a"

            # B：/provider B /model B 后 resume -> B。
            alpha_resume = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            hb = alpha_resume.session.resume(
                SessionRef(work, sid, 0), owner_id="switch")
            assert alpha_resume.command.execute(hb, "/provider beta").ok
            assert alpha_resume.command.execute(hb, "/model beta-model").ok
            cp = _checkpoint_of(work, sid)
            assert cp.get("provider") == "beta", cp
            assert cp.get("model") == "beta-model", cp
            alpha_resume.session.close(hb)

            b_resume = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            hb2 = b_resume.session.resume(
                SessionRef(work, sid, 0), owner_id="switch-resume")
            bi = b_resume.session.restore_info(hb2)
            assert bi.source == "checkpoint" and bi.restored is True, bi
            assert bi.saved_provider == "beta", bi
            assert bi.saved_model == "beta-model", bi
            assert bi.active_provider == "beta", bi
            assert bi.active_model == "beta-model", bi
            assert b_resume.startup(hb2).model == "beta-model"
            b_resume.session.close(hb2)

            # D（agent）：初始 agent 快照 + resume 恢复 active agent
            # （handler 视角的 start_preset 同步，不是只改一个内部字段）。
            plan_alpha = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model", agent="plan"))
            hplan = plan_alpha.session.create(work)
            sid2 = hplan.session_ref.session_id
            assert plan_alpha.turn.run(hplan, "hello").final_content
            cp2 = _checkpoint_of(work, sid2)
            assert cp2.get("agent") == "plan", cp2
            plan_alpha.session.close(hplan)

            plan_resume = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model", agent="code"))
            hpr = plan_resume.session.resume(
                SessionRef(work, sid2, 0), owner_id="agent")
            pri = plan_resume.session.restore_info(hpr)
            assert pri.saved_agent == "plan", pri
            assert pri.active_agent == "plan", pri
            ps = plan_resume.startup(hpr)
            assert ps.agent == "plan", ps
            prt = plan_resume._host.get(hpr.session_ref)
            assert prt.command_context().start_preset.name == "plan"
            prows = [p.name for p in plan_resume.capabilities(hpr).presets
                     if p.active]
            assert prows == ["plan"], prows
            plan_resume.session.close(hpr)

            # G：旧会话无 snapshot -> source none，保持 fallback，不伪造。
            _seed(work, "ses_old_no_snapshot", [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "reply"},
            ], checkpoint={"agent": "code"})
            g = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model"))
            hg = g.session.resume(
                SessionRef(work, "ses_old_no_snapshot", 0), owner_id="old")
            gi = g.session.restore_info(hg)
            assert gi.source == "none" and gi.restored is False, gi
            assert gi.restore_requested is True, gi
            assert gi.restore_applied is False, gi
            assert gi.restore_skipped_reason == "no_checkpoint", gi
            assert gi.saved_provider == "" and gi.saved_model == "", gi
            assert gi.active_provider == "beta", gi
            assert gi.active_model == "beta-model", gi
            old_cp = _checkpoint_of(work, "ses_old_no_snapshot")
            assert "provider" not in old_cp and "model" not in old_cp, old_cp
            g.session.close(hg)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ 会话配置快照：首次保存/open 不恢复/resume 恢复/"
          "失败可见/旧会话不伪造")


def test_startup_pricing_live_after_session_resume():
    """OUT-000671：`--session` 恢复（/sessions resume 命令）后启动台 Pricing
    与 /config 现场解析同源；不读 runtime._pricing_source 启动缓存。

    根因形态：CLI --session 走 `/sessions resume` -> cmd_resume 重建
    adapter/pricing，但 sync_from_context 只同步 provider/model/agent，
    不回写 `_pricing_source`；启动台此前读该缓存显示启动模型来源。
    """
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_pricing_live_")
        write_config(work, "deeparche.toml", _SNAPSHOT_TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            # checkpoint：alpha/alpha-model/plan/high（与启动 beta 不同）。
            sid = _seed(work, "ses_pricing_live", [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
            ], checkpoint={"provider": "alpha", "model": "alpha-model",
                           "agent": "plan", "thinking_effort": "high"})
            service = HarnessService(
                work, runtime_factory=_snapshot_factory("beta", "beta-model"))
            pending = service.session.create(work)
            runtime = service._host.get(pending.session_ref)
            before = service.startup(pending)
            assert before.provider == "beta" and before.model == "beta-model"
            assert before.pricing_source == "精确（beta-price）", before
            # CLI --session 同一入口：pending 启动后走命令面恢复
            # （不是 session.resume API）。
            outcome = service.command.execute(
                pending, f"/sessions resume main {sid}")
            assert outcome.ok is True, outcome.last_command_result
            assert outcome.new_handle is not None, outcome
            resumed = outcome.new_handle
            # 强制陈旧哨兵：即使缓存仍是启动值，启动台必须现场解析。
            runtime._pricing_source = "陈旧（启动缓存）"
            info = service.startup(resumed)
            assert info.provider == "alpha", info
            assert info.model == "alpha-model", info
            assert info.agent == "plan", info
            assert info.thinking is True and info.thinking_effort == "high", info
            assert info.pricing_source == "精确（alpha-price）", info
            caps = service.capabilities(resumed)
            assert info.context_window == caps.compaction.max_tokens, (
                info.context_window, caps.compaction.max_tokens)
            out = service.command.execute(resumed, "/config")
            text = "\n".join(line.text for line in out.output)
            assert "精确（alpha-price）" in text, text
            service.session.close(resumed)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ 启动台 pricing live：/sessions resume 后与 /config 同源；"
          "provider/model/agent/thinking/context 一致")


def test_session_resume_syncs_model_anchors():
    """OUT-000826 / PLAN-000486：API/WebUI resume 同步模型锚（H7/H8）。

    启动 A（alpha）+ checkpoint B（beta）→ session.resume：
      - components.model_ref == B（H7）；
      - 显式子代理 manager 的 active_spec == B.spec（H8，同一对象）；
      - summarize/title/reviewer effective target == B；
      - fake 客户端捕获实际请求 model/provider（通道 C 真打到 B）；
      - session.open 不恢复（锚保持启动模型——契约不被混淆）。
    """
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_model_anchor_")
        write_config(work, "deeparche.toml", _SNAPSHOT_TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            sid = _seed(work, "ses_model_anchor", [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
            ], checkpoint={"provider": "beta", "model": "beta-model",
                           "agent": "code"})

            # 契约：session.open **不**应用产品恢复——锚保持启动模型 A。
            opened_svc = HarnessService(
                work, runtime_factory=_snapshot_factory("alpha", "alpha-model"))
            opened = opened_svc.session.open(
                SessionRef(work, sid, 0), owner_id="anchor-open")
            ort = opened_svc._host.get(opened.session_ref)
            assert _anchor_snapshot(ort) == ("alpha", "alpha-model", "alpha"), \
                _anchor_snapshot(ort)
            assert all(target == ("alpha", "alpha-model")
                       for target in _effective_targets(ort).values()), \
                _effective_targets(ort)
            opened_svc.session.close(opened)

            # resume：启动 A + checkpoint B -> 锚与通道 C 全部指向 B。
            service = HarnessService(
                work, runtime_factory=_snapshot_factory("alpha", "alpha-model"))
            resumed = service.session.resume(
                SessionRef(work, sid, 0), owner_id="anchor-resume")
            runtime = service._host.get(resumed.session_ref)
            ref = runtime.components.model_ref
            assert getattr(ref.get("spec"), "id", "") == "beta", ref
            assert ref.get("model") == "beta-model", ref
            mgr = runtime._subagent_mgr
            assert mgr is not None, "服务面应持有子代理管理器"
            assert getattr(mgr._deps.active_spec, "id", "") == "beta", mgr._deps
            assert mgr._deps.active_spec is ref["spec"], \
                "H8 active_spec 应与 H7 是同一 spec 对象"
            targets = _effective_targets(runtime)
            for name, target in targets.items():
                assert target == ("beta", "beta-model"), (name, target)

            # fake 客户端捕获**实际请求**（summary/title 走通道 C）。
            captured: list = []
            real_client = _providers_mod.build_llm_client

            class _CaptureClient:
                def __init__(self, text):
                    self._text = text

                def stream(self, messages, tools=None, **kwargs):
                    def _gen():
                        yield SimpleNamespace(type="text", delta=self._text)
                        yield SimpleNamespace(type="done", usage=None,
                                              finish_reason="stop")
                    return _gen()

            def _capture(text):
                def _build(**kw):
                    captured.append(kw)
                    return _CaptureClient(text)
                return _build

            svc = runtime.model_calls
            try:
                _providers_mod.build_llm_client = _capture(
                    "## 目标\n- 继续原任务\n")
                res = svc.invoke_detailed("summarize", turns="[user] hi")
            finally:
                _providers_mod.build_llm_client = real_client
            assert res.ok is True, res.error
            assert (res.provider, res.model) == ("beta", "beta-model"), res
            assert captured[-1]["model"] == "beta-model", captured[-1]
            assert captured[-1]["base_url"] == "https://beta.local", captured[-1]

            try:
                _providers_mod.build_llm_client = _capture('{"title": "T"}')
                res_title = svc.invoke_detailed(
                    "title", first_user_message="hi", assistant_summary="")
            finally:
                _providers_mod.build_llm_client = real_client
            assert res_title.ok is True, res_title.error
            assert (res_title.provider, res_title.model) == ("beta", "beta-model")
            assert captured[-1]["model"] == "beta-model", captured[-1]
            service.session.close(resumed)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ session.resume 模型锚：model_ref/subagent/通道 C 目标/实际请求 == "
          "checkpoint；open 不恢复")


def test_cli_resume_syncs_model_anchors():
    """OUT-000826：CLI `/sessions resume`（cmd_resume）不回归——锚与通道 C
    目标同样跟随 checkpoint（与 API resume 单点一致）。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_cli_anchor_")
        write_config(work, "deeparche.toml", _SNAPSHOT_TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            sid = _seed(work, "ses_cli_anchor", [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
            ], checkpoint={"provider": "beta", "model": "beta-model",
                           "agent": "code"})
            service = HarnessService(
                work, runtime_factory=_snapshot_factory("alpha", "alpha-model"))
            pending = service.session.create(work)
            runtime = service._host.get(pending.session_ref)
            outcome = service.command.execute(
                pending, f"/sessions resume main {sid}")
            assert outcome.ok is True, outcome.last_command_result
            assert outcome.new_handle is not None, outcome
            ref = runtime.components.model_ref
            assert getattr(ref.get("spec"), "id", "") == "beta", ref
            assert ref.get("model") == "beta-model", ref
            mgr = runtime._subagent_mgr
            assert mgr is not None, "CLI resume 应持有子代理管理器"
            assert getattr(mgr._deps.active_spec, "id", "") == "beta", mgr._deps
            targets = _effective_targets(runtime)
            for name, target in targets.items():
                assert target == ("beta", "beta-model"), (name, target)
            service.session.close(outcome.new_handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ CLI /sessions resume：model_ref/subagent/通道 C 目标 == "
          "checkpoint（无回归）")


def test_startup_pricing_live_fallback_unpriced():
    """OUT-000671 D：fallback/unpriced 启动台显示 live 来源，不伪装精确。

    checkpoint 供应商不可用 -> 恢复回退启动配置；启动台 Pricing 必须是
    当前 active 模型的实际来源（gamma 未定价 = tokens-only）。
    """
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_pricing_fallback_")
        write_config(work, "deeparche.toml", _SNAPSHOT_TOML + """

[providers.gamma]
name = "Gamma"
base_url = "https://gamma.local"
api_key = "${GAMMA_KEY}"
protocol = "compatible"
models = ["gamma-model"]
default_model = "gamma-model"
""", encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["GAMMA_KEY"] = "g"
        try:
            sid = _seed(work, "ses_pricing_fallback", [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
            ], checkpoint={"provider": "ghost", "model": "ghost-model",
                           "agent": "code"})
            service = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "gamma", "gamma-model"))
            pending = service.session.create(work)
            outcome = service.command.execute(
                pending, f"/sessions resume main {sid}")
            assert outcome.ok is True, outcome.last_command_result
            resumed = outcome.new_handle
            info = service.startup(resumed)
            assert info.provider == "gamma", info
            assert info.model == "gamma-model", info
            assert info.pricing_source == "未定价（tokens-only）", info
            out = service.command.execute(resumed, "/config")
            text = "\n".join(line.text for line in out.output)
            assert "未定价（tokens-only）" in text, text
            service.session.close(resumed)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("GAMMA_KEY", None)
    print("✅ 启动台 pricing fallback：恢复回退后显示 live 来源（unpriced 不伪装）")


def test_injected_runtime_factory_receives_restore():
    """F4（PLAN-000422 T4）：注入 factory 按 open/resume 意图收到 restore。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_factory_restore_")
        _seed(work, "ses_f4_factory", [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ])
        seen: list[tuple[bool, bool]] = []

        def _factory(ref: SessionRef, *, restore: bool):
            seen.append((bool(str(ref.session_id or "")), bool(restore)))
            if not str(ref.session_id or ""):
                ref = SessionRef(ref.work_dir, "ses-f4-pending", 0)
            return _FakeRuntime(ref, generation=2)

        service = HarnessService(work, runtime_factory=_factory)
        pending = service.session.create(work)
        assert seen[-1] == (False, False), seen
        service.session.close(pending)

        opened = service.session.open(
            SessionRef(work, "ses_f4_factory", 0), owner_id="open")
        assert seen[-1] == (True, False), seen
        service.session.close(opened)

        resumed = service.session.resume(
            SessionRef(work, "ses_f4_factory", 0), owner_id="resume")
        assert seen[-1] == (True, True), seen
        service.session.close(resumed)
    print("✅ 注入 runtime_factory：pending/open restore=False、resume=True")


def test_channel_runtime_host_open_resume_restore():
    """F4：ChannelRuntimeHost 转发 open/resume；resume 恢复快照，open 不恢复。"""
    from deeparche.product.process.channel_runtime import ChannelRuntimeHost
    from deeparche.product.process.options import ChannelHostOptions

    def _channel_host(provider: str, model: str):
        return ChannelRuntimeHost(
            ChannelHostOptions(
                work_dir=work, provider=provider, model=model),
            SimpleNamespace(name="demo"))

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_channel_restore_")
        write_config(work, "deeparche.toml", _SNAPSHOT_TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            alpha = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = alpha.session.create(work)
            sid = handle.session_ref.session_id
            assert alpha.turn.run(handle, "hello").final_content
            assert alpha.command.execute(handle, "/thinking high").ok
            alpha.session.close(handle)

            # open：渠道 host 不应用 checkpoint；active 保持启动配置。
            open_host = _channel_host("beta", "beta-model")
            beta_open = HarnessService(
                work, runtime_factory=open_host.create)
            opened = beta_open.session.open(
                SessionRef(work, sid, 0), owner_id="channel-open")
            oi = beta_open.session.restore_info(opened)
            assert oi.restore_requested is False, oi
            assert oi.restore_applied is False, oi
            assert oi.restore_skipped_reason == "open_no_restore", oi
            assert oi.saved_provider == "alpha", oi
            assert oi.active_provider == "beta", oi
            assert oi.active_model == "beta-model", oi
            assert beta_open.startup(opened).model == "beta-model"
            # E：渠道 runtime /thinking 后 startup/restore_info/config 同源
            # （无 _restore_info 的 open 会话也按 F0 读 live active）。
            assert beta_open.command.execute(opened, "/thinking high").ok
            c_startup = beta_open.startup(opened)
            assert (c_startup.thinking,
                    c_startup.thinking_effort) == (True, "high"), c_startup
            oi2 = beta_open.session.restore_info(opened)
            assert oi2.restore_requested is False, oi2
            assert oi2.restore_skipped_reason == "open_no_restore", oi2
            assert oi2.active_effort == "high", oi2
            cfg_text = "\n".join(
                row.text for row in
                beta_open.command.execute(opened, "/config").output)
            assert "thinking: on (high)" in cfg_text, cfg_text
            beta_open.session.close(opened)

            # resume：渠道 host 应用快照（provider/model/agent/thinking 同源）。
            resume_host = _channel_host("beta", "beta-model")
            beta_resume = HarnessService(
                work, runtime_factory=resume_host.create)
            resumed = beta_resume.session.resume(
                SessionRef(work, sid, 0), owner_id="channel-resume")
            ri = beta_resume.session.restore_info(resumed)
            assert ri.restore_requested is True, ri
            assert ri.restore_applied is True, ri
            assert ri.restore_skipped_reason == "", ri
            assert ri.saved_provider == "alpha", ri
            assert ri.saved_model == "alpha-model", ri
            assert ri.active_provider == "alpha", ri
            assert ri.active_model == "alpha-model", ri
            assert ri.active_agent == "code", ri
            assert ri.active_effort == "high", ri
            startup = beta_resume.startup(resumed)
            assert (startup.provider, startup.model) == (
                "alpha", "alpha-model"), startup
            assert (startup.agent, startup.thinking_effort) == (
                "code", "high"), startup
            caps = beta_resume.capabilities(resumed)
            assert caps.model_efforts.model == "alpha-model", caps
            beta_resume.session.close(resumed)

            # fallback：saved provider 凭证不可用 -> applied=False 可见。
            os.environ.pop("ALPHA_KEY", None)
            fallback_host = _channel_host("beta", "beta-model")
            fallback = HarnessService(
                work, runtime_factory=fallback_host.create)
            hf = fallback.session.resume(
                SessionRef(work, sid, 0), owner_id="channel-fallback")
            fi = fallback.session.restore_info(hf)
            assert fi.restore_requested is True, fi
            assert fi.restore_applied is False, fi
            assert fi.restore_skipped_reason == "fallback", fi
            assert fi.active_model == "beta-model", fi
            fallback.session.close(hf)
            os.environ["ALPHA_KEY"] = "a"

            # no_checkpoint：resume 请求恢复但没有快照。
            _seed(work, "ses_f4_no_snapshot", [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "reply"},
            ], checkpoint={"agent": "code"})
            no_cp_host = _channel_host("beta", "beta-model")
            no_cp = HarnessService(work, runtime_factory=no_cp_host.create)
            hg = no_cp.session.resume(
                SessionRef(work, "ses_f4_no_snapshot", 0),
                owner_id="channel-none")
            gi = no_cp.session.restore_info(hg)
            assert gi.restore_requested is True, gi
            assert gi.restore_applied is False, gi
            assert gi.restore_skipped_reason == "no_checkpoint", gi
            assert gi.active_provider == "beta", gi
            no_cp.session.close(hg)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ ChannelRuntimeHost：open 不恢复/resume 恢复/"
          "fallback/no_checkpoint 同源")


def test_real_runtime_roundtrip():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_real_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_real1", [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ])
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir, session_id=ref.session_id,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            handle = service.session.open(
                SessionRef(work, "ses_real1", 0), owner_id="real")
            assert handle.attachment.role == "controller"

            result = service.turn.run(handle, "hello")
            assert result.final_content == "harness-ok"

            snapshot = service.event.snapshot(handle)
            assert isinstance(snapshot, Snapshot) and snapshot.cursor > 0
            batch = service.event.since(handle, 0)
            assert isinstance(batch, PageResult)
            assert isinstance(batch.page, EventPageMeta)
            assert batch.page.kind == "event"
            page = service.event.history(handle)
            assert isinstance(page, PageResult)
            assert isinstance(page.page, InteractionPageMeta)
            assert isinstance(snapshot.state["transcript"], PageResult)

            cmd = service.command.execute(handle, "/cost")
            assert cmd.ok is True and cmd.output
            candidates = service.command.candidates(handle, "/mo")
            assert candidates["mode"] == "command"
            assert any("/model" in row["value"]
                       for row in candidates["candidates"])

            accepted = service.turn.submit(handle, "queued")
            assert accepted.accepted is True
            status = service.turn.status(handle)
            assert status.pending.page.depth == 1
            assert service.queue.update(
                handle, accepted.item_id, "edited") is True
            assert service.queue.remove(handle, accepted.item_id) is True
            assert service.queue.clear(handle) == 0

            assert service.config.source(handle)["layer"] in {
                "local", "user", "none"}
            assert service.config.keys(handle).items
            assert service.turn.status(handle).in_flight is None

            assert service.cost.summary(handle)
            assert service.cost.full(handle)
            report = service.cost.report(handle)
            assert report.schema == 1 and report.source == "derived"
            turns_page = service.cost.turns(handle)
            assert (turns_page.page.session_id
                    == handle.session_ref.session_id)
            runtime = service._runtime(handle)
            harness_steps = service.cost.steps(handle)
            runtime_steps = runtime.cost_steps()
            assert isinstance(harness_steps, PageResult)
            assert isinstance(harness_steps.page, CostPageMeta)
            assert harness_steps.items == tuple(runtime_steps.items)
            assert harness_steps.page.schema == runtime_steps.page.schema == 1
            assert harness_steps.page.source == runtime_steps.page.source
            assert (harness_steps.page.diagnostics
                    == runtime_steps.page.diagnostics)
            assert harness_steps.page.partial == runtime_steps.page.partial
            assert any(s.state == "completed"
                       for s in harness_steps.items), harness_steps
            json.dumps([row.to_dict() for row in harness_steps.items])

            service.input_history.record(handle, "history-item")
            assert "history-item" in service.input_history.list(handle).items
            service.input_history.clear(handle)

            service.session.save(handle)
            assert service.session.branch_info(handle)["session_id"]

            observer = service.attachment.attach(handle, "observer")
            updated = service.attachment.transfer_controller(
                handle, observer.attachment_id)
            assert updated.attachment.role == "controller"
            service.session.close(updated)

            _assert_error(
                lambda: service.event.snapshot(handle),
                "session_not_open")
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 真实 ProductRuntime 单源（回合/事件/命令/队列/config/cost/"
          "history/save/controller 转移）")


def test_command_candidates_workspace_no_session_scan():
    """方案 B：/workspace use 候选来自真实登记（不触发会话计数扫描）。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_candidates_ws_")
        ws = Path(work) / "ws-demo"
        ws.mkdir()
        ws_norm = os.path.realpath(str(ws))
        write_config(
            work, "deeparche.toml",
            _TOML + f"\n[workspace.'{ws_norm}']\nalias = \"demo-ws\"\n",
            encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            handle = service.session.create(work)
            try:
                scanned: list[str] = []
                orig_count = service._session_count

                def _probe(path):
                    scanned.append(str(path))
                    return orig_count(path)

                service._session_count = _probe
                try:
                    payload = service.command.candidates(
                        handle, "/workspace use ")
                finally:
                    service._session_count = orig_count
                values = [row["value"] for row in payload["candidates"]]
                assert ws_norm in values, values
                assert scanned == [], (
                    "候选读取不得触发 WorkspaceInfo 会话计数扫描: "
                    f"{scanned}")
            finally:
                service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ HarnessService /workspace use 候选真实路径（无会话计数扫描）")


def test_real_create_materialize_fork_stream():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_real_create_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            assert _seed_session_ids(work) == set(), "初始无会话落盘"
            handle = service.session.create(work)
            sid = handle.session_ref.session_id
            assert sid and sid not in _seed_session_ids(work), (
                "create 只建内存 pending，不落盘")

            result = service.turn.run(handle, "hello")
            assert result.final_content == "harness-ok"
            assert sid in _seed_session_ids(work), "首次 turn 物化会话索引"

            batches = list(service.event.stream(handle, 0, limit=100))
            seqs = [ev.seq for page in batches for ev in page.items]
            assert seqs and seqs == sorted(set(seqs)), "stream 顺序/去重"
            assert all(isinstance(page, PageResult) for page in batches)
            assert all(isinstance(page.page, EventPageMeta)
                       for page in batches)

            forked = service.session.fork(handle)
            forked_sid = forked.session_ref.session_id
            assert forked_sid and forked_sid != sid
            assert forked_sid in _seed_session_ids(work)
            assert sid in _seed_session_ids(work), "fork 保留原会话"
            branch = service.turn.run(forked, "branch")
            assert branch.final_content == "harness-ok"
            forked_seqs = [ev.seq for page in service.event.stream(
                forked, 0, limit=100) for ev in page.items]
            assert forked_seqs and forked_seqs == sorted(set(forked_seqs))

            _assert_error(lambda: service.turn.status(handle),
                          "session_not_open")
            service.session.close(handle)
            service.session.close(forked)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 真实 pending（create→首轮物化→fork→stream）")


def test_fork_title_result_gated_between_plan_and_commit_no_stale():
    """T3/T4：title 结果在 fork plan→commit 窗口完成 ⇒ fence 丢弃、fork 不 stale。

    确定性 gate：title adapter 在请求事实已落盘后阻塞；主线程完成 fork
    plan 后才放行结果。结果 append 因旧 token 失效被拒绝
    （SessionWriteFenced），源/新会话均不出现 title 结果/内部事件，
    名称不被 D3 写入。不依赖 sleep；join 只确认线程退出。
    """
    from deeparche.product.orch import auto_title as auto_title_mod

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_title_gate_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        gate = {
            "title_started": threading.Event(),
            "fork_done": threading.Event(),
        }
        title_requests: list[str] = []

        class _GatedTitleAdapter(_FakeAdapter):
            def chat_stream(self, messages, tools=None, capabilities=None,
                            format=None, **kwargs):
                text = json.dumps(messages, ensure_ascii=False)
                if "会话标题生成器" in text:
                    title_requests.append("request")
                    gate["title_started"].set()
                    assert gate["fork_done"].wait(timeout=5)
                    yield {"type": "text",
                           "delta": "{\"title\": \"门控标题\"}"}
                    yield {"type": "done",
                           "usage": Usage(input_tokens=1, output_tokens=1)}
                    return
                yield from super().chat_stream(
                    messages, tools=tools, capabilities=capabilities,
                    format=format, **kwargs)

        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _GatedTitleAdapter()
        os.environ["FAKE_KEY"] = "k"
        created: list = []

        def _make(ref, *, restore=False):
            from deeparche.product.api import ProductRuntime
            rt = ProductRuntime(
                provider="fake", api_key="k",
                work_dir=ref.work_dir,
                session_id=ref.session_id or None,
                load_env=False, sandbox_mode="passthrough")
            created.append(rt)
            return rt

        try:
            service = HarnessService(work, runtime_factory=_make)
            handle = service.session.create(work)
            sid = handle.session_ref.session_id
            assert service.turn.run(handle, "hello").final_content == (
                "harness-ok")
            assert gate["title_started"].wait(timeout=10), (
                "title 请求未在 fork plan 前开始")
            assert title_requests == ["request"], title_requests
            runtime = created[-1]
            assert auto_title_mod._PENDING, "title 线程未登记"
            title_thread = auto_title_mod._PENDING[-1]

            forked = service.session.fork(handle)
            forked_sid = forked.session_ref.session_id
            assert forked_sid and forked_sid != sid
            gate["fork_done"].set()
            title_thread.join(timeout=10)
            assert not title_thread.is_alive(), "title 线程未按 gate 退出"

            store = runtime.session_mgr

            def _events(session_id: str) -> list[dict]:
                journal = store.open_journal(session_id, read_only=True)
                try:
                    return [
                        dict(ev) if isinstance(ev, dict) else ev.to_dict()
                        for ev in journal.iter_events()]
                finally:
                    journal.close()

            source = _events(sid)
            target = _events(forked_sid)
            for label, events in (("source", source), ("forked", target)):
                results = [
                    ev for ev in events
                    if ev.get("kind") == "sys_model_result"
                    and (ev.get("payload") or {}).get("name") == "title"]
                assert results == [], (label, "title 结果不得落旧/新时间线")
                internals = [ev for ev in events
                             if ev.get("kind") == "sys_internal"]
                assert internals == [], (label, internals)
            assert any(
                ev.get("kind") == "sys_request"
                and (ev.get("payload") or {}).get(
                    "background_sidecall") is True
                for ev in source), "plan 前 title 请求应进入源/前缀"
            detail = store.load_detail(sid) or {}
            assert str(getattr(detail.get("meta"), "name", "") or "") == "", (
                "token stale ⇒ D3 不 set_name")
            service.session.close(forked)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ T3/T4 title gate：plan→commit 窗口结果被 fence，fork 不 stale")


def test_session_restore_info_active_sync_and_model_fallback():
    """PLAN-000418 R1-R2：同会话切换后 restore_info.active 同步；
    saved model 不在供应商模型集 -> 可见 fallback（不冒充 restored）。"""
    toml = """\
[approval]
tool_confirmation = false

[snapshot]
enabled = false

[providers.alpha]
name = "Alpha"
base_url = "https://alpha.local"
api_key = "${ALPHA_KEY}"
protocol = "compatible"
models = ["alpha-model"]
default_model = "alpha-model"

[providers.beta]
name = "Beta"
base_url = "https://beta.local"
api_key = "${BETA_KEY}"
protocol = "compatible"
models = ["beta-model"]
default_model = "beta-model"

[models.alpha-model]
thinking = true
thinking_effort = "high"
thinking_efforts = ["low", "high"]

[models.beta-model]
thinking = true
thinking_effort = "low"
thinking_efforts = ["low", "high"]
"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_snapshot_r12_")
        write_config(work, "deeparche.toml", toml, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            # 建 alpha 会话并物化快照。
            alpha = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = alpha.session.create(work)
            sid = handle.session_ref.session_id
            assert alpha.turn.run(handle, "hello").final_content == "harness-ok"
            alpha.session.close(handle)

            # R1：resume 后 /provider /model /agent /thinking 均同步 active，
            # saved/source/restored/fallback_reason 保持恢复语义。
            resumed = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model"))
            h = resumed.session.resume(
                SessionRef(work, sid, 0), owner_id="r1-sync")
            info = resumed.session.restore_info(h)
            assert info.source == "checkpoint" and info.restored is True, info
            assert info.active_provider == "alpha", info
            assert info.active_model == "alpha-model", info

            assert resumed.command.execute(h, "/provider beta").ok
            info = resumed.session.restore_info(h)
            assert info.active_provider == "beta", info
            assert info.active_model == "beta-model", info
            assert info.saved_provider == "alpha", info
            assert info.saved_model == "alpha-model", info
            assert info.source == "checkpoint", info
            assert info.restored is True, info
            assert info.fallback_reason == "", info
            assert resumed.startup(h).provider == "beta"
            assert resumed.startup(h).model == "beta-model"
            assert resumed.capabilities(h).model_efforts.model == "beta-model"

            assert resumed.command.execute(h, "/model beta-model").ok
            info = resumed.session.restore_info(h)
            assert info.active_model == "beta-model", info
            assert info.saved_model == "alpha-model", info
            assert resumed.startup(h).model == "beta-model"

            agent_out = resumed.command.execute(
                h, "/agent plan", confirm=lambda *a, **k: True)
            assert agent_out.ok is True and agent_out.cancelled is False, agent_out
            info = resumed.session.restore_info(h)
            assert info.active_agent == "plan", info
            assert info.saved_agent == "code", info
            assert resumed.startup(h).agent == "plan"
            active_rows = [p.name for p in resumed.capabilities(h).presets
                           if p.active]
            assert active_rows == ["plan"], active_rows

            assert resumed.command.execute(h, "/thinking high").ok
            info = resumed.session.restore_info(h)
            assert info.active_effort == "high", info
            assert info.saved_effort == "", info
            assert resumed.startup(h).thinking_effort == "high"
            assert _checkpoint_of(work, sid).get("thinking_effort") == "high"
            resumed.session.close(h)

            # R2：saved provider/key 正常但 saved model 不在供应商模型集 ->
            # restored=false + 明确原因；active 保持启动模型（不应用未知模型）。
            r2_sid = _seed(work, "ses_bad_model_snapshot", [
                {"role": "user", "content": "old"},
                {"role": "assistant", "content": "reply"},
            ], checkpoint={"provider": "alpha", "model": "ghost-model",
                           "agent": "code"})
            fallback = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model"))
            hb = fallback.session.resume(
                SessionRef(work, r2_sid, 0), owner_id="r2-fallback")
            fi = fallback.session.restore_info(hb)
            assert fi.source == "fallback" and fi.restored is False, fi
            assert fi.fallback_reason == "保存模型不可用", fi
            assert fi.saved_provider == "alpha", fi
            assert fi.saved_model == "ghost-model", fi
            assert fi.active_provider == "beta", fi
            assert fi.active_model == "beta-model", fi
            fs = fallback.startup(hb)
            assert fs.provider == "beta" and fs.model == "beta-model", fs
            fallback.session.close(hb)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ 会话快照 R1/R2：同会话 active 同步；未知保存模型可见 fallback")


def test_thinking_projection_single_source():
    """F0（PLAN-000422 T1）：/thinking 后 adapter/命令面/startup/restore 同源。"""
    toml = """\
[approval]
tool_confirmation = false

[snapshot]
enabled = false

[providers.alpha]
name = "Alpha"
base_url = "https://alpha.local"
api_key = "${ALPHA_KEY}"
protocol = "compatible"
models = ["alpha-model", "plain-model"]
default_model = "alpha-model"

[providers.beta]
name = "Beta"
base_url = "https://beta.local"
api_key = "${BETA_KEY}"
protocol = "compatible"
models = ["beta-model"]
default_model = "beta-model"

[models.alpha-model]
thinking = true
thinking_effort = "low"
thinking_efforts = ["low", "high", "xhigh"]

[models.plain-model]
thinking = false
thinking_effort = "low"
thinking_efforts = ["low"]

[models.beta-model]
thinking = true
thinking_effort = "high"
thinking_efforts = ["low", "high"]
"""

    def _build(**kwargs):
        # 与真实 adapter 契约一致：thinking 由装配/切换（rebuild_llm）显式
        # 传入；不依赖构造默认值。
        adapter = _FakeAdapter()
        adapter.model = str(kwargs.get("model") or "alpha-model")
        adapter.thinking = kwargs.get("thinking")
        return adapter

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_thinking_projection_")
        write_config(work, "deeparche.toml", toml, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = _build
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            service = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = service.session.create(work)
            sid = handle.session_ref.session_id
            rt = service._host.get(handle.session_ref)

            def _state():
                out = service.command.execute(handle, "/config")
                info = service.session.restore_info(handle)
                startup = service.startup(handle)
                ctx = rt.command_context()
                adapter = rt.components.adapter
                cfg = getattr(adapter, "thinking", None)
                return {
                    "adapter": (bool(getattr(cfg, "enabled", False)),
                                str(getattr(cfg, "effort", "") or "")),
                    "args": (bool(rt.args.thinking),
                             str(rt.args.thinking_effort or "")),
                    "ctx": (bool(ctx.thinking),
                            str(ctx.thinking_effort or "")),
                    "startup": (bool(startup.thinking),
                                startup.thinking_effort),
                    "restore": info.active_effort,
                    "config": "\n".join(row.text for row in out.output),
                    "checkpoint": str(
                        (rt.components.session.checkpoint or {}).get(
                            "thinking_effort") or ""),
                }

            # 启动默认 = 模型配置 low；/thinking 前命令面也同源。
            snap = _state()
            assert snap["adapter"] == (True, "low"), snap
            assert snap["ctx"] == (True, "low"), snap
            assert "thinking: on (low)" in snap["config"], snap["config"]

            # A：新会话 /thinking high -> adapter/args/config/startup/restore 全高。
            out = service.command.execute(handle, "/thinking high")
            assert out.ok is True, out.last_command_result
            snap = _state()
            assert snap["adapter"] == (True, "high"), snap
            assert snap["args"] == (True, "high"), snap
            assert snap["ctx"] == (True, "high"), snap
            assert snap["startup"] == (True, "high"), snap
            assert snap["restore"] == "high", snap
            assert snap["checkpoint"] == "high", snap
            assert "thinking: on (high)" in snap["config"], snap["config"]

            # D：/thinking 无参从当前 high 循环到 xhigh（不是列表首档 low）。
            assert service.command.execute(handle, "/thinking").ok
            snap = _state()
            assert snap["adapter"] == (True, "xhigh"), snap
            assert snap["ctx"] == (True, "xhigh"), snap
            assert snap["startup"] == (True, "xhigh"), snap
            assert snap["restore"] == "xhigh", snap
            assert "thinking: on (xhigh)" in snap["config"], snap["config"]
            assert service.command.execute(handle, "/thinking high").ok

            # E：非配置命令不改变 effort。
            cost = service.command.execute(handle, "/cost")
            assert cost.ok is True, cost.last_command_result
            snap = _state()
            assert snap["adapter"] == (True, "high"), snap
            assert snap["ctx"] == (True, "high"), snap
            assert snap["startup"] == (True, "high"), snap

            # C：/model /provider /agent 后仍保持 high（模型档位允许时）。
            for command, extra in (
                    ("/model alpha-model", {}),
                    ("/provider alpha", {}),
                    ("/agent plan", {"confirm": lambda *a, **k: True})):
                out = service.command.execute(handle, command, **extra)
                assert out.ok is True, (command, out.last_command_result)
                snap = _state()
                assert snap["adapter"] == (True, "high"), (command, snap)
                assert snap["ctx"] == (True, "high"), (command, snap)
                assert snap["startup"] == (True, "high"), (command, snap)
            service.session.close(handle)

            # B：resumed 会话同一投影；checkpoint=high。
            resumed = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            h = resumed.session.resume(
                SessionRef(work, sid, 0), owner_id="thinking")
            rrt = resumed._host.get(h.session_ref)
            try:
                rstartup = resumed.startup(h)
                assert (rstartup.thinking,
                        rstartup.thinking_effort) == (True, "high"), rstartup
                rinfo = resumed.session.restore_info(h)
                assert rinfo.active_effort == "high", rinfo
                rctx = rrt.command_context()
                assert (rctx.thinking,
                        rctx.thinking_effort) == (True, "high"), rctx
                rcfg = resumed.command.execute(h, "/config")
                assert "thinking: on (high)" in "\n".join(
                    row.text for row in rcfg.output)
                assert resumed.command.execute(h, "/thinking high").ok
                assert _checkpoint_of(work, sid).get(
                    "thinking_effort") == "high"

                # F：非 thinking 模型——显式 high 不在档位内 -> 模型配置
                # fallback（off/low），全链同源且不崩溃。
                out = resumed.command.execute(h, "/model plain-model")
                assert out.ok is True, out.last_command_result
                fctx = rrt.command_context()
                fcfg = getattr(rrt.components.adapter, "thinking", None)
                assert (bool(getattr(fcfg, "enabled", True)),
                        str(getattr(fcfg, "effort", "") or "")) == (
                            False, "low")
                assert (fctx.thinking,
                        fctx.thinking_effort) == (False, "low")
                assert (bool(rrt.args.thinking),
                        str(rrt.args.thinking_effort or "")) == (False, "low")
                fstartup = resumed.startup(h)
                assert (fstartup.thinking,
                        fstartup.thinking_effort) == (False, "low"), fstartup
                fout = resumed.command.execute(h, "/config")
                assert "thinking: off" in "\n".join(
                    row.text for row in fout.output)
            finally:
                resumed.session.close(h)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ thinking 投影单一真源（新会话/循环/非配置命令/切模型/resume/非思考）")


def test_agent_active_sync_on_model_switch():
    """PLAN-000419：/agent plan 后 /model /provider 不得重置 active_agent。"""
    toml = """\
[approval]
tool_confirmation = false

[snapshot]
enabled = false

[providers.alpha]
name = "Alpha"
base_url = "https://alpha.local"
api_key = "${ALPHA_KEY}"
protocol = "compatible"
models = ["alpha-model", "alpha-model2"]
default_model = "alpha-model"

[providers.beta]
name = "Beta"
base_url = "https://beta.local"
api_key = "${BETA_KEY}"
protocol = "compatible"
models = ["beta-model"]
default_model = "beta-model"
"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_agent_sync_")
        write_config(work, "deeparche.toml", toml, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            service = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = service.session.create(work)
            sid = handle.session_ref.session_id
            rt = service._host.get(handle.session_ref)

            def _snapshot():
                info = service.session.restore_info(handle)
                caps = service.capabilities(handle)
                startup = service.startup(handle)
                ctx = rt.command_context()
                return {
                    "active": str(getattr(rt, "_active_agent", "")),
                    "restore": info.active_agent,
                    "startup": startup.agent,
                    "presets": [p.name for p in caps.presets if p.active],
                    "context": getattr(
                        getattr(ctx, "start_preset", None), "name", ""),
                    "assembly": getattr(
                        getattr(rt.assembly, "start_preset", None), "name", ""),
                    "checkpoint": str(
                        (rt.components.session.checkpoint or {}).get(
                            "agent", "")),
                }

            # D：无 /agent 的 /model（不同模型）保持启动默认 code，不误改。
            out = service.command.execute(handle, "/model alpha-model2")
            assert out.ok is True, out.last_command_result
            snap = _snapshot()
            assert snap["active"] == "code", snap
            assert snap["restore"] == "code", snap
            assert snap["startup"] == "code", snap
            assert snap["presets"] == ["code"], snap
            assert snap["context"] == "code", snap
            assert snap["checkpoint"] == "code", snap

            # A：/agent plan -> /model（不同模型）：全部保持 plan。
            out = service.command.execute(
                handle, "/agent plan", confirm=lambda *a, **k: True)
            assert out.ok is True and out.cancelled is False, out
            assert _snapshot()["active"] == "plan"
            out = service.command.execute(handle, "/model alpha-model")
            assert out.ok is True, out.last_command_result
            snap = _snapshot()
            assert snap["active"] == "plan", snap
            assert snap["restore"] == "plan", snap
            assert snap["startup"] == "plan", snap
            assert snap["presets"] == ["plan"], snap
            assert snap["context"] == "plan", snap
            assert snap["assembly"] == "plan", snap
            assert snap["checkpoint"] == "plan", snap
            assert _checkpoint_of(work, sid).get("agent") == "plan"

            # C：/agent plan -> /model 同名模型：仍 plan（关键回归）。
            out = service.command.execute(handle, "/model alpha-model")
            assert out.ok is True, out.last_command_result
            snap = _snapshot()
            assert snap["active"] == "plan", snap
            assert snap["context"] == "plan", snap
            assert snap["checkpoint"] == "plan", snap

            # B：/agent plan -> /provider（不同供应商）：仍 plan。
            out = service.command.execute(handle, "/provider beta")
            assert out.ok is True, out.last_command_result
            snap = _snapshot()
            assert snap["active"] == "plan", snap
            assert snap["restore"] == "plan", snap
            assert snap["startup"] == "plan", snap
            assert snap["presets"] == ["plan"], snap
            assert snap["context"] == "plan", snap
            assert snap["checkpoint"] == "plan", snap
            assert service.startup(handle).provider == "beta"
            assert _checkpoint_of(work, sid).get("agent") == "plan"

            # E1：/agent 选择器取消：active 不变。
            out = service.command.execute(
                handle, "/agent", select=lambda *a, **k: None)
            assert out.ok is True and out.cancelled is False, out
            snap = _snapshot()
            assert snap["active"] == "plan", snap
            assert snap["context"] == "plan", snap
            # E2：/agent 未知预设：失败，active 不变。
            out = service.command.execute(handle, "/agent no_such_agent")
            assert out.ok is False, out
            snap = _snapshot()
            assert snap["active"] == "plan", snap
            assert snap["context"] == "plan", snap
            service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ /agent 后 /model|/provider active 同步（A-E）")


def test_provider_model_reject_non_dialogue_protocol():
    """C5：systemone 非对话协议经 /provider /model/选择器拒绝为 user_error
    invalid_provider；不改状态/不构建 adapter/不调用模型；正常切换不回归。"""
    with scoped_user_config(prefix="harness_non_dialogue_home_"):
        work = _work("harness_non_dialogue_")
        toml = """\
[approval]
tool_confirmation = false

[snapshot]
enabled = false

[agent]
provider = "alpha"
model = "alpha-model"

[providers.alpha]
name = "Alpha"
base_url = "https://alpha.local"
api_key = "${ALPHA_KEY}"
protocol = "compatible"
models = ["alpha-model"]
default_model = "alpha-model"

[providers.beta]
name = "Beta"
base_url = "https://beta.local"
api_key = "${BETA_KEY}"
protocol = "compatible"
models = ["beta-model"]
default_model = "beta-model"

[providers.commandcode_jev]
name = "Jev"
base_url = "https://api.commandcode.ai/provider"
api_key = "${JEV_KEY}"
protocol = "systemone"
models = ["typesafe/jev"]
default_model = "typesafe/jev"
"""
        write_config(work, "deeparche.toml", toml, encoding="utf-8")
        orig = _providers_mod.build_adapter
        build_calls: list[dict] = []
        chat_calls = {"n": 0}

        class _TrackedAdapter(_FakeAdapter):
            def chat_stream(self, *args, **kwargs):
                chat_calls["n"] += 1
                yield from super().chat_stream(*args, **kwargs)

        def _build(**kwargs):
            build_calls.append(kwargs)
            return _TrackedAdapter()

        _providers_mod.build_adapter = _build
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        os.environ.pop("JEV_KEY", None)
        try:
            service = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = service.session.create(work)
            sid = handle.session_ref.session_id
            rt = service._host.get(handle.session_ref)
            assert sid not in _seed_session_ids(work), "pending 不应落盘"

            def _state() -> dict:
                info = service.session.restore_info(handle)
                startup = service.startup(handle)
                ctx_now = rt.command_context()
                adapter = getattr(
                    getattr(rt.components, "llm", None), "adapter", None)
                return {
                    "info_provider": info.active_provider,
                    "info_model": info.active_model,
                    "startup_provider": startup.provider,
                    "startup_model": startup.model,
                    "rt_provider": rt._provider,
                    "rt_model": rt._model,
                    "rt_active_provider": rt._active_provider,
                    "rt_active_model": rt._active_model,
                    "ctx_provider": ctx_now.provider,
                    "ctx_model": ctx_now.model,
                    "ctx_active_spec": getattr(ctx_now.active_spec, "id", ""),
                    "checkpoint": dict(ctx_now.session.checkpoint or {}),
                    "adapter": id(adapter),
                    "chat_calls": chat_calls["n"],
                }

            base_state = _state()
            base_builds = len(build_calls)
            assert base_builds >= 1, "初始装配应构建 adapter"
            assert base_state["ctx_provider"] == "alpha", base_state
            assert base_state["ctx_model"] == "alpha-model", base_state

            def _assert_rejected(outcome, label: str) -> None:
                result = outcome.last_command_result
                assert outcome.ok is False, (label, outcome)
                assert result is not None, label
                assert (result.status, result.code) == (
                    "user_error", "invalid_provider"), (label, result)
                assert result.exit_code == 2, (label, result)
                text = "\n".join(row.text for row in outcome.output)
                assert "不是对话协议" in text, (label, text)
                assert "判别" in text and "reviewer" in text, (label, text)
                assert "凭证缺失" not in text, (label, text)
                assert len(build_calls) == base_builds, (label, build_calls)
                assert _state() == base_state, (label, _state())
                assert sid not in _seed_session_ids(work), label

            _assert_rejected(
                service.command.execute(handle, "/provider commandcode_jev"),
                "/provider")
            _assert_rejected(
                service.command.execute(
                    handle, "/model commandcode_jev/typesafe/jev"),
                "/model cross-provider")
            selector_calls: list[list[str]] = []

            def _select_jev(prompt, options):
                selector_calls.append([row[0] for row in options])
                assert "commandcode_jev" in selector_calls[-1], options
                return "commandcode_jev"

            _assert_rejected(
                service.command.execute(
                    handle, "/provider", select=_select_jev),
                "/provider selector")
            assert selector_calls and "alpha" in selector_calls[-1], \
                selector_calls

            from deeparche.product.orch.actions import agent as agent_actions
            orig_switch = agent_actions._switch_provider_model

            def _raise_switch(*_args, **_kwargs):
                raise ValueError("模拟切换解析失败")

            agent_actions._switch_provider_model = _raise_switch
            try:
                out = service.command.execute(handle, "/provider beta")
                result = out.last_command_result
                assert out.ok is False and result is not None, out
                assert (result.status, result.code) == (
                    "user_error", "invalid_provider"), result
                text = "\n".join(row.text for row in out.output)
                assert "模拟切换解析失败" in text, text
                assert "命令执行失败" not in text, text
                assert len(build_calls) == base_builds, build_calls
                assert _state() == base_state, _state()

                out_m = service.command.execute(handle, "/model alpha-model")
                result_m = out_m.last_command_result
                assert out_m.ok is False and result_m is not None, out_m
                assert (result_m.status, result_m.code) == (
                    "user_error", "invalid_model"), result_m
                text_m = "\n".join(row.text for row in out_m.output)
                assert "模拟切换解析失败" in text_m, text_m
                assert "命令执行失败" not in text_m, text_m
                assert len(build_calls) == base_builds, build_calls
                assert _state() == base_state, _state()
            finally:
                agent_actions._switch_provider_model = orig_switch

            out = service.command.execute(handle, "/provider beta")
            assert out.ok is True, out.last_command_result
            assert len(build_calls) == base_builds + 1, build_calls
            st = service.startup(handle)
            assert st.provider == "beta" and st.model == "beta-model", st
            info = service.session.restore_info(handle)
            assert info.active_provider == "beta", info
            assert info.active_model == "beta-model", info
            assert _checkpoint_of(work, sid).get("provider") == "beta"

            out2 = service.command.execute(handle, "/model alpha/alpha-model")
            assert out2.ok is True, out2.last_command_result
            assert len(build_calls) == base_builds + 2, build_calls
            st2 = service.startup(handle)
            assert st2.provider == "alpha" and st2.model == "alpha-model", st2
            assert chat_calls["n"] == 0, "命令切换不得调用模型"
            service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
            os.environ.pop("JEV_KEY", None)
    print("✅ C5：systemone 非对话协议 /provider /model/选择器 → user_error "
          "invalid_provider（无 adapter/状态/模型调用）；防御性 ValueError "
          "user_error；正常切换不回归")


def test_agent_switch_persists_checkpoint():
    """PLAN-000425：/agent 成功即落盘；无新消息 resume 仍恢复新 agent。"""
    from deeparche.llm.adapter import SamplingConfig

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_agent_persist_")
        # memory_note_template=""：pending 新会话不注入 workspace turn ⇒
        # 真正覆盖“无历史”分支（默认配置会注入一条 context user turn）。
        write_config(work, "deeparche.toml",
                     _SNAPSHOT_TOML
                     + '\n[prompts]\nmemory_note_template = ""\n',
                     encoding="utf-8")
        # 项目级自定义预设：普通（miao_niang）+ 带 [agent] sampling。
        for preset_name, extra in (("miao_niang", ""),
                                   ("sampler", "temperature = 0.2\n")):
            preset_dir = Path(work) / ".deeparche" / "agents" / preset_name
            preset_dir.mkdir(parents=True)
            (preset_dir / "agent.toml").write_text(
                f'[agent]\nname = "{preset_name}"\n'
                f'description = "{preset_name}"\nmode = "all"\n{extra}',
                encoding="utf-8")
        orig = _providers_mod.build_adapter

        def _build(**kwargs):
            adapter = _FakeAdapter()
            adapter.model = str(kwargs.get("model") or adapter.model)
            adapter.sampling = kwargs.get("sampling") or SamplingConfig()
            return adapter

        _providers_mod.build_adapter = _build
        os.environ["ALPHA_KEY"] = "a"
        os.environ["BETA_KEY"] = "b"
        try:
            # A/B：有历史会话——/agent 后不发新消息，close 后 resume 仍新 agent。
            _seed(work, "ses_agent_persist", [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
            ], checkpoint={"agent": "code", "provider": "alpha",
                           "model": "alpha-model"})
            service = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            handle = service.session.resume(
                SessionRef(work, "ses_agent_persist", 0),
                owner_id="agent-persist")
            out = service.command.execute(
                handle, "/agent miao_niang", confirm=lambda *a, **k: True)
            assert out.ok is True and out.cancelled is False, out
            cp = _checkpoint_of(work, "ses_agent_persist")
            assert cp.get("agent") == "miao_niang", cp
            service.session.close(handle)

            resumed = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model", agent="code"))
            rh = resumed.session.resume(
                SessionRef(work, "ses_agent_persist", 0),
                owner_id="agent-persist-2")
            info = resumed.session.restore_info(rh)
            assert info.saved_agent == "miao_niang", info
            assert info.active_agent == "miao_niang", info
            assert resumed.startup(rh).agent == "miao_niang", resumed.startup(rh)
            # D：未知 agent 失败不改变 checkpoint（磁盘与内存都保持旧值）。
            out = resumed.command.execute(rh, "/agent no_such_agent")
            assert out.ok is False, out
            assert _checkpoint_of(
                work, "ses_agent_persist").get("agent") == "miao_niang"
            rrt = resumed._host.get(rh.session_ref)
            assert rrt.components.session.checkpoint.get(
                "agent") == "miao_niang"
            resumed.session.close(rh)

            # C：sampling 预设路径——persist=True 保存的必须是新 agent。
            _seed(work, "ses_agent_sampling", [
                {"role": "user", "content": "hi"},
            ], checkpoint={"agent": "code", "provider": "alpha",
                           "model": "alpha-model"})
            samp = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            sh = samp.session.resume(
                SessionRef(work, "ses_agent_sampling", 0),
                owner_id="agent-sampling")
            out = samp.command.execute(
                sh, "/agent sampler", confirm=lambda *a, **k: True)
            assert out.ok is True and out.cancelled is False, out
            cp = _checkpoint_of(work, "ses_agent_sampling")
            assert cp.get("agent") == "sampler", cp
            srt = samp._host.get(sh.session_ref)
            assert srt.components.adapter.sampling.temperature == 0.2
            samp.session.close(sh)

            # 无历史 + 无参 selector：成功即物化并保存新 agent（C/E）。
            fresh = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "alpha", "alpha-model"))
            fh = fresh.session.create(work)
            sid = fh.session_ref.session_id
            assert sid not in _seed_session_ids(work), "create 仍应是 pending"
            out = fresh.command.execute(
                fh, "/agent", select=lambda *a, **k: "plan")
            assert out.ok is True and out.cancelled is False, out
            assert _checkpoint_of(work, sid).get("agent") == "plan"
            fresh.session.close(fh)

            replay = HarnessService(
                work, runtime_factory=_snapshot_factory(
                    "beta", "beta-model", agent="code"))
            ph = replay.session.resume(SessionRef(work, sid, 0),
                                       owner_id="agent-persist-selector")
            assert replay.startup(ph).agent == "plan", replay.startup(ph)
            replay.session.close(ph)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("ALPHA_KEY", None)
            os.environ.pop("BETA_KEY", None)
    print("✅ /agent 切换持久化（有/无历史、sampling、selector、未知失败）")


def test_real_turn_stream_and_command_session_change():
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_real_stream_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_stream_real", [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ])
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir, session_id=ref.session_id,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            handle = service.session.open(
                SessionRef(work, "ses_stream_real", 0), owner_id="real")
            stream = service.turn.stream(handle, "hello")
            events = list(stream)
            assert any(event.type == TYPE_TEXT for event in events)
            assert "".join(
                event.delta for event in events
                if event.type == TYPE_TEXT) == "harness-ok"
            assert any(event.type == TYPE_DONE for event in events)

            # G1-G6：converter → DisplayEvent → Harness 透传；与 cost.steps 同源。
            step_events = [event for event in events
                           if event.type == TYPE_STEP_READY]
            assert len(step_events) == 1, [event.type for event in events]
            step_ev = step_events[0]
            assert step_ev.step_id == (
                f"{step_ev.assistant_event_id}:{step_ev.step_index}"), step_ev
            assert step_ev.turn_id == step_ev.assistant_event_id
            assert step_ev.usage.input_tokens == 1
            assert step_ev.usage.output_tokens == 1
            assert step_ev.cost is None, "step_ready 不携带成本"
            steps_page = service.cost.steps(handle)
            assert any(row.step_id == step_ev.step_id
                       and row.state == "completed"
                       for row in steps_page.items), steps_page

            # 热窗口单事件查询：source=hot_context；与历史页同一 step 行。
            hot = service.cost.steps(
                handle, event_id=step_ev.assistant_event_id)
            assert hot.page.source == "hot_context", hot
            hot_row = next(row for row in hot.items
                           if row.step_id == step_ev.step_id)
            history_row = next(row for row in steps_page.items
                               if row.step_id == step_ev.step_id)
            assert hot_row == history_row, (hot_row, history_row)
            exact = service.cost.steps(handle, step_id=step_ev.step_id)
            assert [row.step_id for row in exact.items] == [
                step_ev.step_id], exact
            miss = service.cost.steps(handle, event_id="evt-not-in-window")
            assert miss.items == () and miss.page.source == "hot_context"
            assert [d["kind"] for d in miss.page.diagnostics] == [
                "not_in_hot_context"], miss

            # done.cost.entries 契约：当前轮 entries 与热 step 一致。
            done_ev = next(event for event in events
                           if event.type == TYPE_DONE)
            assert done_ev.cost is not None, done_ev
            entry = next(entry for entry in done_ev.cost.entries
                         if entry.entry_id == step_ev.step_id)
            assert entry.event_id == step_ev.assistant_event_id, entry
            assert entry.step_index == step_ev.step_index, entry
            assert entry.usage.to_dict() == hot_row.usage.to_dict(), entry
            assert (entry.total.to_dict() if entry.total else None) == \
                (hot_row.total.to_dict() if hot_row.total else None), entry

            runtime = service._runtime(handle)
            # API 流同一转换链：runtime.stream 也透传 step_ready。
            api_events = list(runtime.stream("api hello"))
            api_steps = [event for event in api_events
                         if event.type == TYPE_STEP_READY]
            assert len(api_steps) == 1, [event.type for event in api_events]
            api_ev = api_steps[0]
            assert api_ev.step_id == (
                f"{api_ev.assistant_event_id}:{api_ev.step_index}")
            assert api_ev.turn_id == api_ev.assistant_event_id
            assert api_ev.usage.input_tokens == 1
            assert api_ev.cost is None
            step_ids = {row.step_id
                        for row in service.cost.steps(handle).items}
            assert {step_ev.step_id, api_ev.step_id} <= step_ids, step_ids

            live_meta = stream.result.display_meta
            assert live_meta["user_ts"], live_meta
            assert str(live_meta["completed_at"]).endswith("Z"), live_meta
            assert isinstance(live_meta["duration_ms"], int), live_meta
            assert isinstance(live_meta["generation_ms"], int), live_meta
            metas = [event.payload for event in runtime.components.context.events
                     if event.kind == "sys_turn_meta"]
            user_meta = next(meta for meta in metas if meta.get("ui_ts"))
            assistant_meta = next(
                meta for meta in metas if meta.get("completed_at"))
            assert user_meta["ui_ts"] == live_meta["user_ts"], \
                (user_meta, live_meta)
            assert assistant_meta["completed_at"] == live_meta["completed_at"], \
                (assistant_meta, live_meta)
            assert assistant_meta["duration_ms"] == live_meta["duration_ms"], \
                (assistant_meta, live_meta)
            assert assistant_meta["generation_ms"] == \
                live_meta["generation_ms"], (assistant_meta, live_meta)

            outcome = service.command.execute(
                handle, "/new", confirm=lambda *_a: True)
            assert outcome.ok is True, outcome.last_command_result
            assert outcome.session_ref is not None
            assert outcome.new_handle is not None
            assert (outcome.session_ref.session_id
                    != handle.session_ref.session_id)
            assert outcome.session_ref.work_dir == work
            assert outcome.new_handle.attachment.role == "controller"
            _assert_error(lambda: service.turn.status(handle),
                          "session_not_open")

            materialized = service.turn.run(outcome.new_handle, "next")
            assert materialized.final_content == "harness-ok"

            startup = service.startup(outcome.new_handle)
            assert startup.provider == "fake"
            assert startup.model == "fake-model"
            assert startup.session_ref == outcome.new_handle.session_ref
            assert startup.capabilities.compaction.max_tokens > 0
            assert any(command.name == "/cost"
                       for command in startup.capabilities.commands)
            service.session.close(outcome.new_handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 真实 turn.stream（token 流）+ /new 命令 rekey（新 handle 继续）"
          " + 真实 startup 投影")


def test_turn_stream_user_ts_live_resume_single_source():
    """OUT-000672：live 用户时间戳单源（accepted.ts == sys_turn_meta.ui_ts）。"""
    import io
    import re
    from contextlib import redirect_stdout

    from deeparche.orch.transcript import DisplayProjector
    from deeparche.product.cli.consume import print_user_timestamp
    from deeparche.product.orch.transcript_view import to_messages

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_user_ts_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_user_ts", [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ])
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir, session_id=ref.session_id,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            handle = service.session.open(
                SessionRef(work, "ses_user_ts", 0), owner_id="user-ts")
            try:
                stream = service.turn.stream(handle, "hello")
                accepted_ts = stream.accepted.ts
                assert accepted_ts, "live 用户输入必须有入队 ts"
                out = io.StringIO()
                with redirect_stdout(out):
                    print_user_timestamp(stream)
                assert re.search(
                    r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]",
                    out.getvalue()), out.getvalue()
                list(stream)

                runtime = service._runtime(handle)
                events = runtime.components.context.events
                user_meta = next(
                    e.payload for e in events
                    if e.kind == "sys_turn_meta" and e.payload.get("ui_ts"))
                assert user_meta["ui_ts"] == accepted_ts, \
                    (user_meta, accepted_ts)
                user_msg = next(
                    m for m in to_messages(DisplayProjector.project(events))
                    if m["role"] == "user" and m["content"] == "hello")
                assert user_msg["ts"] == accepted_ts, (user_msg, accepted_ts)

                explicit = "2026-12-12T01:02:03Z"
                stream = service.turn.stream(
                    handle, "explicit", user_ts=explicit)
                assert stream.accepted.ts == explicit, stream.accepted
                list(stream)
                events = runtime.components.context.events
                explicit_meta = [
                    e.payload for e in events
                    if e.kind == "sys_turn_meta"
                    and e.payload.get("ui_ts") == explicit]
                assert explicit_meta, "显式 user_ts 必须原样进入 sys_turn_meta"
                explicit_msg = next(
                    m for m in to_messages(DisplayProjector.project(events))
                    if m["role"] == "user" and m["content"] == "explicit")
                assert explicit_msg["ts"] == explicit, explicit_msg

                queued = service.turn.submit(handle, "queued")
                assert queued.accepted and queued.ts, queued
            finally:
                service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ OUT-000672：live 用户 ts == accepted.ts == ui_ts == resume；"
          "显式 user_ts/submit 路径不变")


def test_real_workspace_use():
    with scoped_user_config(prefix="harness_home_"):
        first = _work("harness_real_use_a_")
        second = _work("harness_real_use_b_")
        third = _work("harness_real_use_c_")
        write_config(first, "deeparche.toml", _TOML, encoding="utf-8")
        write_config(second, "deeparche.toml", _TOML, encoding="utf-8")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(first, runtime_factory=_make)
            service.workspace.create(first)
            service.workspace.create(second)
            from deeparche.product.orch.workspaces import add_workspace
            add_workspace(second)      # B 自身真源自声明（local 遮蔽 user）
            handle = service.session.create(first)
            old_sid = handle.session_ref.session_id

            binding = service.workspace.use(second, handle=handle)
            assert binding.noop is False
            assert binding.workspace.root == second
            assert binding.workspace.active is True
            assert {"workspace", "session"} <= set(binding.rebuilt)
            moved = binding.session_handle
            assert moved is not None
            assert moved.session_ref.work_dir == second
            assert moved.session_ref.session_id != old_sid
            assert _seed_session_ids(second) == set(), "reload 后仍是 pending"

            service.session.close(moved)
            assert _seed_session_ids(second) == set(), "pending close 不落盘"

            noop = service.workspace.use(second)
            assert noop.noop is True and noop.workspace.active is True
            _assert_error(lambda: service.workspace.use(third),
                          "workspace_not_trusted")
            assert service.work_dir == second, "拒绝不得改 facade 默认工作区"
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 真实 workspace.use（重装配 + 新 pending + Host rekey + 门禁）")


# ============================================================
# 7. bootstrap / channel tools 归属 / 附件媒体默认
# ============================================================

def test_bootstrap_readonly_single_source():
    import importlib
    bootstrap_mod = importlib.import_module(
        "deeparche.product.harness.bootstrap")
    from deeparche.product.harness import BootstrapInfo, bootstrap

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_bootstrap_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        from deeparche.product.orch.workspaces import add_workspace
        add_workspace(work)
        service = HarnessService(work)
        assert not sessions_dir(work).exists()

        info = bootstrap(work)
        assert isinstance(info, BootstrapInfo)
        assert info.work_dir == service.work_dir
        assert info.provider == "fake" and info.model == "fake-model"
        assert info.protocol == "compatible"
        assert info.thinking is True
        assert info.source.layer == "local"
        assert info.source.dir
        assert info.trust is not None and info.trust.trusted is True
        assert info.trust.path == service.work_dir
        assert len(info.config_paths) == 6
        from deeparche.product.orch.config import load_config
        assert info.config == load_config(work)
        assert set(bootstrap_mod.__all__) == {"BootstrapInfo", "bootstrap"}
        # 只读：不建会话产物/运行时（bootstrap 不 import ProductRuntime）。
        assert not sessions_dir(work).exists()
    print("✅ bootstrap 只读投影（config/source/provider/model/protocol/"
          "thinking/trust/config_paths；不建 runtime/journal）")


def test_no_channel_tools_surface_and_media_default():
    """DEC-000127 N2：channel tools 归 process；harness 无绑定/安装面。"""
    import inspect

    import deeparche.product.harness as hp

    assert "ChannelToolBinding" not in hp.__all__
    assert not hasattr(hp, "ChannelToolBinding")
    params = inspect.signature(HarnessService).parameters
    assert "channel_tools" not in params, list(params)
    assert not hasattr(HarnessService, "install_channel_tools")
    assert not hasattr(HarnessService, "uninstall_channel_tools")
    assert not hasattr(HarnessService, "_apply_channel_tools")

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_channel_")
        _seed(work, "ses_channel")
        runtimes: list[_FakeRuntime] = []

        def _factory(ref: SessionRef, *, restore=False):
            runtime = _FakeRuntime(ref, generation=2)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(
            work, runtime_factory=_factory, attachment_media="auto")
        assert service.attachment_media == "auto"
        handle = service.session.open(
            SessionRef(work, "ses_channel", 0), owner_id="u1")
        assert service.capabilities(handle).media.attachment_media == "auto"
        try:
            HarnessService(work, attachment_media="bogus")
        except HarnessError as exc:
            assert exc.code == "invalid_argument", exc
        else:
            raise AssertionError("非法 attachment_media 必须可见拒绝")
        service.session.close(handle)
    print("✅ channel tools 归属（process 安装/卸载；harness 只消费 runtime）"
          "+ 渠道附件默认媒体模式")


def test_attachment_default_path_and_auto_media():
    """DEC-000128：默认 path（所有附件路径块，无 media part）；auto 编码。"""
    from deeparche.product.orch.config import load_config
    from deeparche.product.orch.input_attachment import (
        InputAttachmentError,
        InputAttachmentService,
    )

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_attachment_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        service = InputAttachmentService(work, toml_config=load_config(work))
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        wav_bytes = b"RIFF\x00\x00\x00\x00WAVEprobe"
        caps = {"modalities": ["text", "image"]}

        image = service.attach("ses-a", "probe.png", "image/png", png_bytes)
        default = service.start_turn(
            "ses-a", "hello", [image.attachment_id], capabilities=caps)
        assert default.media_parts == (), default.media_parts
        assert "probe.png" in default.model_text
        assert "路径：" in default.model_text

        image2 = service.attach("ses-a", "probe.png", "image/png", png_bytes)
        auto = service.start_turn(
            "ses-a", "hello", [image2.attachment_id], capabilities=caps,
            attachment_media="auto")
        assert len(auto.media_parts) == 1, auto.media_parts
        assert getattr(auto.media_parts[0], "media_base64", ""), auto.media_parts
        assert "probe.png" in auto.model_text, "auto 必须保留路径块"

        wav = service.attach("ses-a", "probe.wav", "audio/wav", wav_bytes)
        unsupported = service.start_turn(
            "ses-a", "hello", [wav.attachment_id], capabilities=caps,
            attachment_media="auto")
        assert unsupported.media_parts == (), "不支持的 modality 不得伪造 part"
        assert "probe.wav" in unsupported.model_text

        note = service.attach("ses-a", "note.txt", "text/plain", b"note")
        try:
            service.start_turn(
                "ses-a", "hello", [note.attachment_id], capabilities=caps,
                attachment_media="bogus")
        except InputAttachmentError as exc:
            assert exc.code == "invalid_argument", exc
        else:
            raise AssertionError("非法 attachment_media 必须可见拒绝")
    print("✅ 附件默认 path / 显式 auto（DEC-000128：路径块保留、modality 门控）")


def test_approval_transport_publish_wait():
    """E2c：approval.publish/wait 复用审批单源（audit/timeout/取消/缺身份）。"""
    from deeparche.product.harness import (
        ApprovalDecisionInfo,
        ApprovalRequestSpec,
        ApprovalTicketInfo,
    )
    from deeparche.product.orch.approval_api import FileApprovalBus

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_approval_")
        service = HarnessService(work)

        # 工具审批必须复用确认身份（request_id/args_hash 缺一即拒绝）
        _assert_error(
            lambda: service.approval.publish(
                ApprovalRequestSpec(kind="tool", tool_name="shell")),
            "invalid_argument")
        _assert_error(
            lambda: service.approval.publish(
                ApprovalRequestSpec(kind="tool", tool_name="shell",
                                    request_id="req-x")),
            "invalid_argument")

        # 命令确认：发布 → 外部主体（独立 bus 实例）作答 → 决策保真
        ticket = service.approval.publish(ApprovalRequestSpec(
            kind="command", tool_name="revert", args_display="--last",
            system_reason="确认 revert？", session_id="ses-e2c",
            timeout_s=5.0))
        assert isinstance(ticket, ApprovalTicketInfo)
        request_file = os.path.join(
            work, ".deeparche", "approvals", "requests",
            f"{ticket.request_id}.json")
        assert os.path.isfile(request_file)
        bus = FileApprovalBus(work)
        assert bus.decide(ticket.request_id, "approve", decider="cli")
        decision = service.approval.wait(ticket)
        assert isinstance(decision, ApprovalDecisionInfo)
        assert decision.request_id == ticket.request_id
        assert decision.decision == "approve"
        assert decision.raw_decision == "approve"
        assert decision.decider == "cli"
        assert decision.session_id == "ses-e2c"

        # audit 单源：等待方按既有 audit_decision/approver 映射落一条
        audit = os.path.join(work, ".deeparche", "audit.log")
        rows = [line for line in Path(audit).read_text(
            encoding="utf-8").splitlines() if ticket.request_id in line]
        assert len(rows) == 1, rows
        assert "→ approve" in rows[0]
        assert "审批人: user" in rows[0]  # cli → user（既有 approver 映射）
        assert "actor: cli" in rows[0]

        # audit=False：调用方已有 ApprovalPort/terminal 审计 owner
        t2 = service.approval.publish(ApprovalRequestSpec(
            kind="command", tool_name="new", system_reason="确认 /new？"))
        assert bus.decide(t2.request_id, "deny", decider="command")
        d2 = service.approval.wait(t2, audit=False)
        assert d2.decision == "deny" and d2.raw_decision == "deny"
        assert t2.request_id not in Path(audit).read_text(encoding="utf-8")

        # 超时保真：timeout 不降级为 deny；默认 audit 落 system
        t3 = service.approval.publish(ApprovalRequestSpec(
            kind="command", tool_name="timeout", system_reason="等？",
            timeout_s=0.2))
        d3 = service.approval.wait(t3)
        assert d3.decision == "timeout"
        assert d3.raw_decision == "timeout"
        assert d3.decider == "none"
        timeout_rows = [line for line in Path(audit).read_text(
            encoding="utf-8").splitlines() if t3.request_id in line]
        assert len(timeout_rows) == 1 and "审批人: system" in timeout_rows[0]

        # 取消保真：cancelled 原样返回（不降级为 deny）
        t4 = service.approval.publish(ApprovalRequestSpec(
            kind="command", tool_name="cancel", system_reason="取消？"))
        assert bus.decide(t4.request_id, "cancelled", decider="supervisor")
        d4 = service.approval.wait(t4)
        assert d4.decision == "cancelled"
        assert d4.raw_decision == "cancelled"

        # 票据/入参错误可见
        _assert_error(
            lambda: service.approval.wait(
                ApprovalTicketInfo(request_id="apr-missing")),
            "approval_not_found")
        _assert_error(
            lambda: service.approval.wait("not-a-ticket"),
            "invalid_argument")
        _assert_error(
            lambda: service.approval.publish({"kind": "command"}),
            "invalid_argument")
        _assert_error(
            lambda: service.approval.publish(ApprovalRequestSpec(
                kind="command", timeout_s=-1)),
            "invalid_argument")
    print("✅ approval transport（publish/wait 单源、audit/timeout/取消保真）")


def test_media_build_public_surface():
    """E2c：media.capabilities/build 复用现有媒体单源（不伪造 Part）。"""
    from deeparche.product.harness import MediaBuildInfo

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_media_build_")
        service = HarnessService(work, attachment_media="auto")

        text_caps = service.media.capabilities("deepseek-v4-pro")
        assert text_caps.modalities == ("text",)
        assert text_caps.attachment_media == "auto"
        multi_caps = service.media.capabilities("mimo-v2.5")
        assert {"text", "image", "audio", "video"} <= set(
            multi_caps.modalities)
        # model_map（wire id → [models] profile）+ 配置覆盖走 resolve_model_config
        overridden = service.media.capabilities(
            "wire-x",
            config={"models": {
                "deepseek-v4-pro": {"modalities": ["text", "image"]}}},
            model_map={"wire-x": "deepseek-v4-pro"})
        assert overridden.modalities == ("text", "image")

        png = os.path.join(work, "photo.png")
        Path(png).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        encoded = service.media.build(images=[png], capabilities=multi_caps)
        assert isinstance(encoded, MediaBuildInfo)
        assert encoded.errors == ()
        assert len(encoded.parts) == 1
        part = encoded.parts[0]
        assert part.type == "media"
        assert part.media_base64
        assert part.media_path == os.path.abspath(png)
        assert part.mime_type == "image/png"

        path_only = service.media.build(images=png, capabilities=text_caps)
        assert path_only.errors == ()
        assert len(path_only.parts) == 1
        assert not path_only.parts[0].media_base64
        assert path_only.parts[0].media_path == os.path.abspath(png)
        assert path_only.modalities == ("text",)

        no_caps = service.media.build(images=png)
        assert not no_caps.parts[0].media_base64
        assert no_caps.modalities == ()

        missing = service.media.build(images=os.path.join(work, "nope.png"))
        assert missing.parts == ()
        assert any("不存在" in err for err in missing.errors)

        bad = os.path.join(work, "file.xyz")
        Path(bad).write_text("x", encoding="utf-8")
        unsupported = service.media.build(
            images=[bad], capabilities=multi_caps)
        assert unsupported.parts == ()
        assert any("不支持" in err for err in unsupported.errors)

        url = service.media.build(
            images=["https://example.com/a.png"], capabilities=text_caps)
        assert url.parts[0].media_url == "https://example.com/a.png"

        _assert_error(lambda: service.media.build(images=123),
                      "invalid_argument")
        _assert_error(
            lambda: service.media.build(capabilities=object()),
            "invalid_argument")
        _assert_error(
            lambda: service.media.capabilities("m", config=[]),
            "invalid_argument")
        _assert_error(
            lambda: service.media.capabilities("m", model_map=[]),
            "invalid_argument")
    print("✅ media build（多模态/纯文本/错误；复用 build_media_parts）")


def test_approval_local_audit_single_source():
    """E4b：本地确认审计经 `audit_local`（audit_decision 单源；不发总线）。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_local_audit_")
        service = HarnessService(work)
        service.approval.audit_local(
            tool_name="revert", decision="approve",
            summary="确认 revert？", session_id="ses-local",
            request_id="req-local")
        audit = Path(work) / ".deeparche" / "audit.log"
        rows = audit.read_text(encoding="utf-8").splitlines()
        assert len(rows) == 1, rows
        row = rows[0]
        assert "revert → approve" in row, row
        assert "确认 revert？" in row, row
        assert "审批人: user" in row, row
        assert "session: ses-local" in row and "request: req-local" in row, row
        # 本地审计不发布审批总线（无 requests 目录）
        assert not (Path(work) / ".deeparche" / "approvals").exists()

        # work_dir 覆盖：落目标工作区，不改 facade 默认审计
        other = _work("harness_local_audit_other_")
        service.approval.audit_local(
            work_dir=other, tool_name="new", decision="deny",
            summary="确认 /new？")
        other_audit = Path(other) / ".deeparche" / "audit.log"
        other_rows = other_audit.read_text(encoding="utf-8").splitlines()
        assert len(other_rows) == 1 and "new → deny" in other_rows[0], other_rows
        assert len(audit.read_text(encoding="utf-8").splitlines()) == 1
    print("✅ approval.audit_local（audit_decision 单源；work_dir/字段保真）")


def test_agents_live_options_projection():
    """E4b：`agents.options` 每次调用 live 重扫（新增/删除立即反映）。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_agents_")
        service = HarnessService(work)
        names = [a.name for a in service.agents.options().items]
        assert "code" in names, names
        assert service.agents.options(work_dir=work).items == service.agents.options().items

        anchor = Path(work) / ".deeparche" / "agents" / "live_probe"
        anchor.mkdir(parents=True)
        (anchor / "agent.toml").write_text(
            '[agent]\ndescription = "live probe"\nmode = "all"\n',
            encoding="utf-8")
        live = service.agents.options().items
        assert any(a.name == "live_probe"
                   and a.description == "live probe" for a in live), live

        import shutil
        shutil.rmtree(anchor)
        after = [a.name for a in service.agents.options().items]
        assert "live_probe" not in after, after
    print("✅ agents.options live 重扫（新增/删除立即反映；非 caps 快照）")


def test_agents_options_apply_directory_settings():
    """T3：`agents.options(toml_config=...)` 应用 [agents] 扫描根设置。

    无参/空配置 = 默认锚定（不伪装配置热读）；extend 追加额外目录，
    replace 只扫声明目录（不追加默认锚点）；已配置目录内文件增删 live。
    """
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_agents_settings_")
        service = HarnessService(work)

        extra = Path(work) / "extra_agents" / "cfg_extra"
        extra.mkdir(parents=True)
        (extra / "agent.toml").write_text(
            '[agent]\ndescription = "extra live"\nmode = "all"\n',
            encoding="utf-8")
        only = Path(work) / "only_agents" / "cfg_only"
        only.mkdir(parents=True)
        (only / "agent.toml").write_text(
            '[agent]\ndescription = "only live"\nmode = "all"\n',
            encoding="utf-8")

        # 无参 = 空配置默认锚定：内置 code 在，显式声明目录不在。
        base = [a.name for a in service.agents.options().items]
        assert "code" in base, base
        assert "cfg_extra" not in base and "cfg_only" not in base, base

        # 无参调用不热读磁盘 deeparche.toml（否则 replace 会清空锚定）。
        (Path(work) / "deeparche.toml").write_text(
            '[agents]\ndirectories = ["only_agents"]\n'
            'directories_mode = "replace"\n',
            encoding="utf-8")
        still = [a.name for a in service.agents.options().items]
        assert "code" in still and "cfg_only" not in still, still

        # extend：默认锚定 + 额外扫描根（相对 work_dir 解析）。
        extend_cfg = {"agents": {"directories": ["extra_agents"]}}
        ext = service.agents.options(toml_config=extend_cfg).items
        rows = [(a.name, a.description) for a in ext]
        assert "code" in [name for name, _ in rows], rows
        assert ("cfg_extra", "extra live") in rows, rows
        assert "cfg_only" not in [name for name, _ in rows], rows

        # replace：不追加默认锚点（code 不出现），只扫声明目录。
        replace_cfg = {"agents": {
            "directories": ["only_agents"],
            "directories_mode": "replace"}}
        rep = service.agents.options(toml_config=replace_cfg).items
        assert [(a.name, a.description) for a in rep] == [
            ("cfg_only", "only live")], rep

        # 已配置目录内新增/删除 live（同一配置快照，不 refresh/不写盘）。
        added = Path(work) / "extra_agents" / "cfg_extra_new"
        added.mkdir()
        (added / "agent.toml").write_text(
            '[agent]\ndescription = "new live"\nmode = "all"\n',
            encoding="utf-8")
        live_names = [a.name for a in service.agents.options(
            toml_config=extend_cfg).items]
        assert "cfg_extra_new" in live_names, live_names
        import shutil
        shutil.rmtree(extra)
        removed = [a.name for a in service.agents.options(
            toml_config=extend_cfg).items]
        assert "cfg_extra" not in removed, removed
        assert "cfg_extra_new" in removed, removed
    print("✅ agents.options 应用 [agents] 设置"
          "（extend/replace/默认锚定/live）")


def test_unsupported_are_explicit():
    with scoped_user_config(prefix="harness_home_"):
        service = HarnessService(_work("harness_unsup_"))
        expected = {
            "attachment.list", "attachment.storage",
            "attachment.cleanup", "turn.idempotency",
        }
        assert expected == set(UNSUPPORTED_CAPABILITIES)

        cases = [
            (lambda: service.attachment.list(None), "attachment.list"),
            (lambda: service.attachment.storage(None), "attachment.storage"),
            (lambda: service.attachment.cleanup(None), "attachment.cleanup"),
            (lambda: service.turn.submit(
                None, "x", idempotency_key="k"), "turn.idempotency"),
        ]
        for fn, name in cases:
            exc = _assert_error(fn, "unsupported_capability")
            assert exc.details["capability"] == name
    print("✅ 范围外 API（B5 附件/idempotency 全部 unsupported_capability）")


def test_run_turn_meta_generation_ms_same_source():
    """TG1（PLAN-000423）：assistant sys_turn_meta.generation_ms 与事件
    usage.elapsed 同源；duration_ms 保持 wall 语义；无 usage 不伪造。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.types import CANCELLED_MARKER, Part, Turn
    from deeparche.orch.turn import run_turn

    class _Store:
        sessions_dir = None

        def __init__(self):
            self.saved = []

        def save_index(self, session_id, **kwargs):
            self.saved.append(session_id)

    def _run(usage_elapsed: float | None, *, content: str = "ok"):
        ctx = ContextManager(system_message="SYS")
        holder = {}

        def consume(loop, user_input, media_parts, subagent_mgr,
                    cost_tracker, messages_log):
            ctx.add_user(user_input)
            time.sleep(0.02)  # wall 段：duration_ms 应覆盖，generation_ms 不应
            usage = None
            if usage_elapsed is not None:
                usage = Usage(input_tokens=11, output_tokens=5, calls=1,
                              elapsed=usage_elapsed)
            ev = ctx.add_assistant(
                Turn(role="assistant",
                     parts=[Part(type="text", text="答复")]),
                usage=usage,
                step_usages=[usage] if usage is not None else None,
                context_window=None)
            holder["eid"] = ev.event_id
            return (content, [], "", {})

        result = run_turn(
            loop=SimpleNamespace(last_abort_reason=None),
            user_input="hi", messages_log=[],
            session=SimpleNamespace(checkpoint={}, system_message="SYS"),
            session_mgr=_Store(), current_session_id="sid",
            components=SimpleNamespace(), cost_tracker=None,
            args=SimpleNamespace(), consume=consume, context=ctx,
            user_ts="2026-12-11T00:00:00Z")
        metas = [e for e in ctx.events
                 if e.kind == "sys_turn_meta"
                 and e.payload.get("target_event_id") == holder["eid"]]
        assert len(metas) == 1, metas
        assistant_ev = [e for e in ctx.events
                        if e.event_id == holder["eid"]][0]
        return result, metas[0].payload, assistant_ev.payload.get("usage")

    result, meta, usage = _run(6.266)
    assert result.cancelled is False, result
    assert usage and usage.get("elapsed") == 6.266, usage
    assert meta["generation_ms"] == int(round(usage["elapsed"] * 1000)), meta
    assert meta["generation_ms"] == 6266, meta
    assert isinstance(meta["duration_ms"], int) and meta["duration_ms"] >= 10, \
        meta
    assert meta["stopped"] is False, meta

    result, meta, usage = _run(1.5, content=CANCELLED_MARKER)
    assert result.cancelled is True, result
    assert meta["stopped"] is True and meta["generation_ms"] == 1500, meta

    result, meta, usage = _run(None)
    assert usage is None
    assert "generation_ms" not in meta, meta
    print("✅ TG1：sys_turn_meta.generation_ms = usage.elapsed（同源；"
          "duration_ms=wall；无 usage 不伪造）")


def test_session_state_and_show_history_parity():
    """session.state durable 坐标与 snapshot/since 一致；show 与 event.history 同源分页。"""
    messages = []
    for i in range(5):
        messages.append({"role": "user", "content": f"q{i}"})
        messages.append({"role": "assistant", "content": f"a{i}"})
    with _real_harness("harness_parity_", "ses_parity",
                       messages) as (service, handle, _runtime):
        ref = handle.session_ref
        snap = service.event.snapshot(handle)
        since = service.event.since(handle, 0)
        latest = since.items[-1].seq if since.items else 0
        seq_by_id = {ev.event_id: ev.seq for ev in since.items}
        state = service.session.state(ref)
        assert state.latest_seq == snap.latest_seq == latest, (
            state.latest_seq, snap.latest_seq, latest)
        last_record = snap.state["transcript"].items[-1].records[-1]
        assert snap.cursor == seq_by_id[last_record["event_id"]], (
            snap.cursor, last_record["event_id"])
        assert state.view_epoch == snap.view_epoch
        assert state.runtime is not None and state.runtime.available is True
        assert state.runtime.driver is None
        assert state.runtime.in_flight is None
        assert state.runtime.queue_depth == 0
        assert state.runtime.pending_approvals == 0

        full_hist = service.event.history(handle, limit=100)
        full_show = service.session.show(ref, limit=100)
        assert [u.start_event_id for u in full_show.items] == [
            u.start_event_id for u in full_hist.items]
        assert full_show.page.view_epoch == full_hist.page.view_epoch

        tail_hist = service.event.history(handle, limit=3)
        tail_show = service.session.show(ref, limit=3)
        assert len(tail_show.items) == len(tail_hist.items) == 3
        assert tail_show.page.has_more == tail_hist.page.has_more is True
        assert tail_show.page.next_cursor == tail_hist.page.next_cursor
        assert tail_show.page.view_epoch == tail_hist.page.view_epoch
        assert tail_show.page.tool_timings == tail_hist.page.tool_timings

        pages = [tail_show]
        cursor = tail_show.page.next_cursor.value
        while cursor is not None:
            page = service.session.show(ref, cursor=cursor, limit=3)
            hist = service.event.history(handle, cursor=cursor, limit=3)
            assert [u.start_event_id for u in page.items] == [
                u.start_event_id for u in hist.items], cursor
            assert page.page.has_more == hist.page.has_more
            assert page.page.next_cursor == hist.page.next_cursor
            assert page.page.view_epoch == hist.page.view_epoch
            pages.append(page)
            nxt = page.page.next_cursor
            cursor = nxt.value if nxt is not None else None
            assert len(pages) < 100, "分页未收敛"
        collected: list[str] = []
        for page in reversed(pages):
            collected.extend(
                record["event_id"]
                for unit in page.items for record in unit.records)
        expected_ids = [
            record["event_id"]
            for unit in full_show.items for record in unit.records]
        assert collected == expected_ids, (collected, expected_ids)
        assert len(collected) == len(set(collected)), "翻页不得重复记录"

        accepted = service.turn.submit(handle, "queued")
        assert accepted.accepted is True
        assert service.session.state(ref).runtime.queue_depth == 1
        service.queue.clear(handle)
        assert service.session.state(ref).runtime.queue_depth == 0
    print("✅ session.state/show：durable 坐标与 snapshot/since 一致；"
          "records/cursor 与 event.history 同源无重复无漏项；live 队列")


def test_session_state_live_projection_and_no_runtime_creation():
    """未打开 runtime 时 state 不创建 lease/runtime；已打开时 live 字段来自 runtime。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_state_live_")
        _seed(work, "ses_state")
        counter = [0]
        service = HarnessService(
            work, runtime_factory=_fake_factory(counter))
        ref = SessionRef(work, "ses_state", 0)
        before = service.session.state(ref)
        assert before.runtime is None
        detail = service.session.get(ref)
        assert detail.info is not None
        page = service.session.show(ref, limit=2)
        assert page.items
        assert service.session.state(ref).runtime is None
        assert service._host.list_sessions() == []
        assert counter[0] == 0, "state/get/show 不得触发 runtime 构造"

        handle = service.session.open(ref, owner_id="u-state")
        runtime = service._runtime(handle)
        runtime.input_queue.depth = 2
        runtime.input_queue.in_flight_item = {"item_id": "fly"}
        runtime._pending_approval_count = lambda: 2
        runtime.stream_block = True
        stream = service.turn.stream(handle, "blocked")
        try:
            live = service.session.state(ref)
            assert isinstance(live.runtime, SessionRuntimeState)
            assert live.runtime.available is True
            assert live.runtime.driver is not None
            assert live.runtime.driver["kind"] == "stream"
            assert live.runtime.in_flight == {"item_id": "fly"}
            assert live.runtime.queue_depth == 2
            assert live.runtime.pending_approvals == 2
        finally:
            stream.close()
        assert service.turn.wait_settled(handle, timeout=5.0)
        service.session.close(handle)
        closed = service.session.state(ref)
        assert closed.runtime is None
    print("✅ session.state：未打开不建 runtime/lease；已打开 live 字段投影；关闭后 None")


def test_queue_and_status_pagination_contract():
    """3B：queue.list/list_items PageResult 有界游标 + turn.status 首页/depth。"""
    with _real_harness("harness_queue_page_", "ses_queue_page") as (
            service, handle, runtime):
        empty = service.queue.list(handle)
        assert isinstance(empty, PageResult)
        assert isinstance(empty.page, QueuePageMeta)
        assert empty.items == () and empty.page.depth == 0
        assert empty.page.has_more is False
        assert empty.page.next_cursor is None
        assert service.queue.list_items(handle) == empty

        created = [
            service.queue.create(handle, "user_text", f"m{i}")
            for i in range(5)
        ]
        assert all(item.accepted for item in created)
        ids = [item.item_id for item in created]
        collected: list[str] = []
        cursor = None
        pages = 0
        while True:
            page = service.queue.list(handle, limit=2, cursor=cursor)
            assert isinstance(page, PageResult)
            assert page.page.depth == 5, page
            assert all(isinstance(item, QueueItemInfo) for item in page.items)
            collected.extend(item.item_id for item in page.items)
            pages += 1
            if not page.page.has_more:
                assert page.page.next_cursor is None
                break
            assert page.page.next_cursor and pages < 10
            cursor = page.page.next_cursor.value
        assert pages == 3 and collected == ids, (pages, collected, ids)
        assert service.queue.list_items(handle, limit=2) == \
            service.queue.list(handle, limit=2)

        for bad in (0, -1, 501, True, "2"):
            _assert_error(
                lambda b=bad: service.queue.list(handle, limit=b),
                "invalid_argument")
        for bad_cursor in ("bogus", "", 123):
            _assert_error(
                lambda c=bad_cursor: service.queue.list(
                    handle, cursor=c),
                "invalid_argument")

        # 稳定游标：翻页间更新文本/删除/追加不重复漏项；depth 精确
        first_page = service.queue.list(handle, limit=2)
        create_cursor = first_page.page.next_cursor.value
        assert create_cursor
        assert service.queue.update(
            handle, ids[2], "m2-edited") is True
        assert service.queue.remove(handle, ids[3]) is True
        extra = service.queue.create(handle, "user_text", "m5")
        assert extra.accepted
        second = service.queue.list(
            handle, limit=10, cursor=create_cursor)
        assert second.page.depth == 5 and second.page.has_more is False
        assert [item.item_id for item in second.items] == [
            ids[2], ids[4], extra.item_id]
        assert second.items[0].text == "m2-edited"
        assert service.queue.clear(handle) == 5

        # in_flight 不在 pending 页；status depth/in_flight/页面一致
        flight = [
            service.queue.create(handle, "user_text", f"f{i}")
            for i in range(3)
        ]
        queue_obj = runtime.input_queue
        claim = queue_obj.claim_head(flight[0].item_id)
        assert claim.accepted is True
        try:
            got = service.queue.get(handle, flight[0].item_id)
            assert got is not None and got.in_flight is True
            pending_page = service.queue.list(handle)
            assert pending_page.page.depth == 2
            assert [item.item_id for item in pending_page.items] == [
                flight[1].item_id, flight[2].item_id]
            status = service.turn.status(handle)
            assert status.pending.page.depth == 2
            assert status.in_flight is not None
            assert status.in_flight["item_id"] == flight[0].item_id
            assert [item.item_id for item in status.pending.items] == [
                flight[1].item_id, flight[2].item_id]
            assert status.pending.page.has_more is False
        finally:
            queue_obj.process_claimed(claim)
        assert service.queue.get(handle, flight[0].item_id) is None
        assert service.queue.clear(handle) == 2

        # 默认 status pending 为首个有界页（非隐式全量），depth 仍精确
        many = [
            service.queue.create(handle, "user_text", f"p{i}")
            for i in range(60)
        ]
        assert all(item.accepted for item in many)
        many_ids = [item.item_id for item in many]
        status = service.turn.status(handle)
        assert (status.pending.page.depth == 60
                and len(status.pending.items) == 50)
        assert status.pending.page.has_more is True
        assert status.pending.page.next_cursor
        assert [item.item_id for item in status.pending.items] == many_ids[:50]
        status2 = service.turn.status(
            handle, limit=50, cursor=status.pending.page.next_cursor.value)
        assert (status2.pending.page.depth == 60
                and status2.pending.page.has_more is False)
        assert [item.item_id for item in status2.pending.items] == many_ids[50:]
        q2 = service.queue.list(
            handle, limit=50, cursor=status.pending.page.next_cursor.value)
        assert [item.item_id for item in q2.items] == many_ids[50:]
        assert q2.page.depth == 60
        for bad in (0, -1, 501, True):
            _assert_error(
                lambda b=bad: service.turn.status(handle, limit=b),
                "invalid_argument")
        _assert_error(
            lambda: service.turn.status(handle, cursor="bad"),
            "invalid_argument")
        assert service.queue.clear(handle) == 60
    print("✅ 3B queue/status 分页（PageResult/游标稳定/depth 精确/in_flight 排除/"
          "status 首页有界/非法 limit·cursor 拒绝）")


def test_approval_pagination_merge_and_direct_get():
    """3B：approval.list 有界分页（local+bus 合并）+ get 直接查找不扫描。"""
    with _real_harness("harness_approval_page_", "ses_approval_page") as (
            service, handle, runtime):
        from deeparche.product.orch.approval_api import (
            KIND_COMMAND,
            FileApprovalBus,
        )
        from deeparche.product.orch.approval_pending import (
            build_request,
            publish_request,
        )
        work = str(service.work_dir)
        sid = handle.session_ref.session_id
        local = runtime._local_approval_service()
        assert local is not None

        t1 = local.request(
            session_id=sid, call_id="c1", tool_name="/a", args={},
            requester="main", reason="r1", kind=KIND_COMMAND)
        t2 = local.request(
            session_id=sid, call_id="c2", tool_name="/b", args={},
            requester="main", reason="r2", kind=KIND_COMMAND)
        t3 = local.request(
            session_id=sid, call_id="c3", tool_name="/c", args={},
            requester="main", reason="r3", kind=KIND_COMMAND)
        duplicate = local.get_pending(t3.request_id)
        assert duplicate is not None
        publish_request(duplicate)
        for index in range(2):
            req = build_request(
                kind=KIND_COMMAND, tool_name=f"/bus{index}",
                args_display="", system_reason="bus-only",
                work_dir=work, session_id=sid, call_id=f"bus-{index}",
                request_id=f"req-bus-{index}", args_hash="")
            publish_request(req)

        full = service.approval.list(handle, limit=100)
        assert isinstance(full, PageResult)
        assert isinstance(full.page, EntityPageMeta)
        assert len(full.items) == 5 and full.page.has_more is False
        assert full.page.next_cursor is None
        full_ids = [row["request_id"] for row in full.items]
        assert len(full_ids) == len(set(full_ids))
        keys = [(float(row["created_at"]), str(row["request_id"]))
                for row in full.items]
        assert keys == sorted(keys)
        by_id = {row["request_id"]: row for row in full.items}
        assert {t1.request_id, t2.request_id, t3.request_id,
                "req-bus-0", "req-bus-1"} == set(full_ids)
        assert by_id[t1.request_id]["presenter"] == "local"
        assert by_id[t3.request_id]["presenter"] == "bus"
        assert by_id[t3.request_id]["effective_presenter"] == "bus"
        assert by_id[t3.request_id]["approval_source"] == "bus"
        assert by_id["req-bus-0"]["approval_source"] == "bus"

        collected: list[str] = []
        cursor = None
        pages = 0
        while True:
            page = service.approval.list(handle, limit=2, cursor=cursor)
            assert isinstance(page, PageResult)
            assert all("request_id" in row for row in page.items)
            collected.extend(row["request_id"] for row in page.items)
            pages += 1
            if not page.page.has_more:
                assert page.page.next_cursor is None
                break
            assert page.page.next_cursor and pages < 10
            cursor = page.page.next_cursor.value
        assert pages == 3 and collected == full_ids, (
            pages, collected, full_ids)

        for bad in (0, -1, 501, True, "2"):
            _assert_error(
                lambda b=bad: service.approval.list(handle, limit=b),
                "invalid_argument")
        for bad_cursor in ("bogus", "", 123):
            _assert_error(
                lambda c=bad_cursor: service.approval.list(
                    handle, cursor=c),
                "invalid_argument")

        observer = service.attachment.attach(handle, "observer")
        obs_handle = SessionHandle(
            session_ref=handle.session_ref, attachment=observer,
            owner_id=handle.owner_id, lease_id=handle.lease_id)
        obs_page = service.approval.list(obs_handle, limit=100)
        assert all(row["can_decide"] is False for row in obs_page.items)
        assert service.approval.list(handle, limit=1).items[0][
            "can_decide"] is True

        assert service.approval.get(
            handle, t1.request_id) == by_id[t1.request_id]
        assert service.approval.get(
            handle, t3.request_id)["presenter"] == "bus"
        assert service.approval.get(
            handle, "req-bus-0")["approval_source"] == "bus"
        _assert_error(
            lambda: service.approval.get(handle, "missing"),
            "approval_not_found")

        # get 不扫描全部：local.list_pending / bus.list_pending 被禁用仍成功
        orig_local_list = local.list_pending
        orig_bus_list = FileApprovalBus.list_pending

        def _no_local_scan(*_a, **_k):
            raise AssertionError("approval.get 不得扫描 local list_pending")

        def _no_bus_scan(*_a, **_k):
            raise AssertionError("approval.get 不得扫描 bus list_pending")

        local.list_pending = _no_local_scan
        FileApprovalBus.list_pending = _no_bus_scan
        try:
            assert service.approval.get(
                handle, t1.request_id)["presenter"] == "local"
            assert service.approval.get(
                handle, t3.request_id)["presenter"] == "bus"
            assert service.approval.get(
                handle, "req-bus-0")["request_id"] == "req-bus-0"
        finally:
            local.list_pending = orig_local_list
            FileApprovalBus.list_pending = orig_bus_list

        # decide/audit 单源不变：决定后不再出现在 pending；get 找不到
        decided = service.approval.decide(handle, t1.request_id, "approve")
        assert decided["accepted"] is True
        remaining = service.approval.list(handle, limit=100).items
        assert t1.request_id not in [r["request_id"] for r in remaining]
        _assert_error(
            lambda: service.approval.get(handle, t1.request_id),
            "approval_not_found")
        audit = Path(work) / ".deeparche" / "audit.log"
        audit_lines = [ln for ln in audit.read_text(
            encoding="utf-8").splitlines() if t1.request_id in ln]
        assert len(audit_lines) == 1, audit_lines
    print("✅ 3B approval 分页（local+bus 合并去重/DTO/presenter/can_decide/"
          "非法 limit·cursor 拒绝；get 直接查 local/bus 不扫描；decide/audit 单源）")


def test_config_backups_pagination_and_control_snapshots():
    """3C：Harness config.backups 游标分页/restore 不变；caps/agents 快照未改。"""
    from deeparche.product.orch.config import config_write_target
    from deeparche.product.orch.config_manager import backup_path

    with _real_harness("harness_cfg_backups_", "ses_cfg_backups") as (
            service, handle, runtime):
        work = service.work_dir
        empty = service.config.backups(handle)
        assert isinstance(empty, PageResult)
        assert isinstance(empty.page, EntityPageMeta)
        assert empty.items == () and empty.page.has_more is False
        assert empty.page.next_cursor is None

        target = Path(config_write_target(work))
        bdir = backup_path(target, kind="deeparche").parent
        bdir.mkdir(parents=True, exist_ok=True)
        spec = [("b0", 100.0), ("b1", 200.0), ("b2", 200.0), ("b3", 150.0),
                ("b4", 300.0), ("b5", 50.0), ("b6", 250.0)]
        for stem, mtime in spec:
            f = bdir / f"deeparche.toml.bak.{stem}"
            f.write_text("[display]\nverbose = false\n", encoding="utf-8")
            os.utime(f, (mtime, mtime))
        expected = [f"deeparche.toml.bak.{stem}"
                    for stem in ("b4", "b6", "b2", "b1", "b3", "b0", "b5")]

        name_pages: list[str] = []
        cursor = None
        while True:
            page = service.config.backups(handle, limit=2, cursor=cursor)
            assert isinstance(page, PageResult)
            assert all(set(row) == {"name", "mtime", "size"}
                       for row in page.items), page
            assert all(not Path(row["name"]).is_absolute()
                       for row in page.items)
            name_pages.extend(row["name"] for row in page.items)
            if not page.page.has_more:
                assert page.page.next_cursor is None
                break
            assert page.page.next_cursor
            cursor = page.page.next_cursor.value
        assert name_pages == expected, name_pages
        assert len(set(name_pages)) == len(expected)

        for kwargs in ({"limit": 0}, {"limit": 501}, {"limit": True},
                       {"cursor": "bogus"}, {"cursor": 123}):
            _assert_error(
                lambda kw=kwargs: service.config.backups(handle, **kw),
                "invalid_argument")
        # target 独立：permissions 空页；deeparche cursor 跨目标拒绝。
        perm_page = service.config.backups(
            handle, target="permissions")
        assert perm_page.items == () and perm_page.page.has_more is False
        _assert_error(
            lambda: service.config.backups(
                handle, target="permissions", cursor=cursor
                or service.config.backups(
                    handle, limit=1).page.next_cursor.value),
            "invalid_argument")

        # restore 语义不变：仍 name-only、校验回读、恢复前备份。
        restored = service.config.restore(handle, expected[0])
        assert restored["verified"] is True and restored["pre_backup"], restored
        assert service.config.get(handle, "display.verbose")["value"] is False
        after = len(list(bdir.glob("*.bak.*")))
        assert after == len(spec) + 1, "restore 前备份仍产生且格式不变"

        # capabilities 完整快照 / agents.options live 完整候选：
        # 不套 PageResult（CompletionView.items 完整候选），无 cursor/limit。
        caps = service.capabilities(handle)
        assert isinstance(caps, CapabilitiesInfo)
        assert not hasattr(caps, "next_cursor") and not hasattr(caps, "has_more")
        assert caps.commands and caps.tools
        opts = service.agents.options(work_dir=work).items
        assert isinstance(opts, tuple) and opts
        assert all(isinstance(item, AgentInfo) for item in opts)

        # runtime 候选补齐 /config restore：显式分页遍历（不因首页截断漏项）。
        from deeparche.product.harness import CONFIG_BACKUPS_MAX_LIMIT
        calls: list[tuple] = []

        def _fake_pages(*, target="deeparche", limit=50, cursor=None):
            calls.append((target, limit, cursor))
            if cursor is None:
                return {"items": [{"name": "p1"}],
                        "next_cursor": "cur-1", "has_more": True}
            return {"items": [{"name": "p2"}],
                    "next_cursor": None, "has_more": False}

        orig_backups = runtime.config_backups
        runtime.config_backups = _fake_pages
        try:
            att = runtime.attach("observer")
            rows = runtime.command_candidates(
                att.attachment_id, "/config restore ")["candidates"]
            values = [row["value"] for row in rows]
            assert "p1" in values and "p2" in values, values
            assert calls[0][1] == CONFIG_BACKUPS_MAX_LIMIT, calls
            assert calls[1][2] == "cur-1", calls
            runtime.detach(att.attachment_id)
        finally:
            runtime.config_backups = orig_backups
    print("✅ 3C config.backups 分页（无重复漏项/空/边界/非法 cursor·limit/"
          "restore 不变/caps·agents 未分页/候选显式分页）")


def test_event_detail_and_complete_display_records():
    """event.detail 完整原始事件；snapshot/history/show 同投影；since 不变。"""
    import hashlib
    from deeparche.tests.support.context_fixture import (
        write_large_payload_session)

    class _SingleEventGuard:
        def __init__(self, inner):
            self._inner = inner
            self.get_calls = 0
            self.forbidden: list[str] = []

        def get_event(self, event_id):
            self.get_calls += 1
            return self._inner.get_event(event_id)

        def _forbid(self, name):
            self.forbidden.append(name)
            raise AssertionError(f"event.detail 不得调用 {name}")

        def iter_events(self, *a, **k):
            return self._forbid("iter_events")

        def iter_events_by_kinds(self, *a, **k):
            return self._forbid("iter_events_by_kinds")

        def page_before(self, *a, **k):
            return self._forbid("page_before")

        def page_after(self, *a, **k):
            return self._forbid("page_after")

        def seqs_by_ids(self, *a, **k):
            return self._forbid("seqs_by_ids")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_bounded_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        store = make_session_store(sessions_dir(work))
        try:
            info = write_large_payload_session(store, "ses_big")
        finally:
            store.close()
        store_ro = make_session_store(sessions_dir(work))
        ro = store_ro.open_journal("ses_big", read_only=True)
        try:
            raw_events = list(ro.iter_events())
        finally:
            ro.close()
        raw_by_id = {ev["event_id"]: ev for ev in raw_events}
        raw = info["raw"]
        ids = info["event_ids"]
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            def _make(ref, *, restore=False):
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            handle = service.session.open(
                SessionRef(work, "ses_big", 0), owner_id="bounded")
            try:
                runtime = service._runtime(handle)
                db_path = store_ro.sessions_dir / "ses_big" / "session.db"
                before_hash = hashlib.sha256(
                    db_path.read_bytes()).hexdigest()
                snap = service.event.snapshot(handle)
                hist = service.event.history(handle, limit=50)
                shown = service.session.show(
                    SessionRef(work, "ses_big", 0), limit=50)
                assert isinstance(shown, PageResult)
                assert isinstance(shown.page, InteractionPageMeta)
                hist_records = [
                    row for unit in hist.items for row in unit.records]
                shown_records = [
                    row for unit in shown.items for row in unit.records]
                snap_records = [
                    row for unit in snap.state["transcript"].items
                    for row in unit.records]
                assert snap_records == hist_records
                assert shown_records == hist_records
                by_id = {r["event_id"]: r for r in hist_records}
                assert len(by_id) == 7, by_id.keys()
                # 所有记录完整；无裁切标记；media 用 event.detail 引用。
                small = by_id[ids["small_user"]]
                assert "truncated" not in small
                assert small["payload"]["turn"]["parts"][0]["text"] == (
                    "small-user-text")
                for rec in hist_records:
                    assert "truncated" not in rec, rec["event_id"]
                    assert "truncated_fields" not in rec, rec["event_id"]
                call_parts = by_id[ids["tool_call"]]["payload"]["turn"][
                    "parts"]
                call_args = call_parts[1]["tool_arguments"]
                assert call_parts[0]["text"] == raw["big_reason"]
                assert call_parts[2]["text"] == raw["big_text"]
                assert call_args["content"] == raw["big_arg"]
                assert call_args["diff"] == raw["big_arg"]
                assert call_args["nested"]["files"][0]["patch"] == (
                    raw["big_arg"])
                assert by_id[ids["tool_result"]]["payload"]["turn"][
                    "parts"][0]["tool_result"] == raw["big_result"]
                assert by_id[ids["command"]]["payload"]["text"] == (
                    raw["big_cmd"])
                assert by_id[ids["notice"]]["payload"]["text"] == (
                    raw["big_notice"])
                compact = by_id[ids["compaction"]]
                assert compact["payload"]["compaction"]["summary"] == (
                    raw["big_summary"])
                assert compact["payload"]["turn"]["parts"][0]["text"] == (
                    raw["big_summary"])
                media = by_id[ids["media"]]["payload"]["turn"]["parts"][0]
                assert "media_base64" not in media
                assert media["media_ref"]["event_id"] == ids["media"]
                assert media["media_ref"]["retrieval"] == "event.detail"
                assert snap_records == hist_records
                # event.since / event.stream 保持完整原始 payload。
                since = service.event.since(handle, 0, limit=500)
                assert isinstance(since, PageResult)
                assert isinstance(since.page, EventPageMeta)
                assert since.page.kind == "event"
                assert since.page.has_more is False
                assert since.page.next_cursor is None
                assert since.page.truncated is False
                assert since.page.snapshot_required is False
                assert len(since.items) == len(raw_events)
                since_by_id = {e.event_id: e for e in since.items}
                for eid, raw_ev in raw_by_id.items():
                    env = since_by_id[eid]
                    assert env.seq == int(raw_ev["seq"])
                    assert env.kind == raw_ev["kind"]
                    assert env.ts == raw_ev["ts"]
                    assert env.payload == raw_ev["payload"], eid
                stream_events = [
                    ev for page in service.event.stream(
                        handle, 0, limit=500)
                    for ev in page.items]
                assert [e.event_id for e in stream_events] == [
                    e.event_id for e in since.items]
                assert [e.payload for e in stream_events] == [
                    e.payload for e in since.items]
                assert since_by_id[ids["tool_result"]].payload["turn"][
                    "parts"][0]["tool_result"] == raw["big_result"]
                assert since_by_id[ids["tool_call"]].payload["turn"][
                    "parts"][1]["tool_arguments"]["content"] == raw["big_arg"]
                # event.detail：全字段/完整 payload，与真源逐值一致。
                for eid, raw_ev in raw_by_id.items():
                    detail = service.event.detail(handle, event_id=eid)
                    assert isinstance(detail, EventEnvelope)
                    assert detail.session_ref.session_id == "ses_big"
                    assert detail.seq == int(raw_ev["seq"])
                    assert detail.event_id == eid
                    assert detail.kind == raw_ev["kind"]
                    assert detail.ts == raw_ev["ts"]
                    assert detail.payload == raw_ev["payload"], eid
                    assert detail.payload == since_by_id[eid].payload, eid
                detailed = service.event.detail(
                    handle, event_id=ids["tool_result"])
                assert detailed.payload["turn"]["parts"][0][
                    "tool_result"] == raw["big_result"]
                # 不存在/非法 event_id → event_not_found fail-visible。
                for bad in ("evt-missing", "", "   ", None, 123):
                    _assert_error(
                        lambda b=bad: service.event.detail(
                            handle, event_id=b),
                        "event_not_found")
                # 不重放全历史：detail 只经 get_event 单源。
                guard_journal = store_ro.open_journal(
                    "ses_big", read_only=True)
                guard = _SingleEventGuard(guard_journal)
                orig_display = runtime._display_journal
                runtime._display_journal = lambda: guard
                try:
                    again = service.event.detail(
                        handle, event_id=ids["tool_result"])
                    assert guard.get_calls == 1 and not guard.forbidden
                    assert again.payload == detailed.payload
                finally:
                    runtime._display_journal = orig_display
                    guard_journal.close()
                # 不改 runtime 状态：无新事件、attachment 不变。
                att_before = handle.attachment
                assert service._resolve_handle(handle)[1] == att_before
                after = service.event.since(
                    handle, since.items[-1].seq, limit=10)
                assert after.items == ()
                assert runtime.session_id == "ses_big"
                assert service._resolve_handle(handle)[1] == att_before
                # 存储只读：db 字节哈希与事件内容/数量不变。
                assert hashlib.sha256(
                    db_path.read_bytes()).hexdigest() == before_hash
                ro2 = store_ro.open_journal("ses_big", read_only=True)
                try:
                    assert list(ro2.iter_events()) == raw_events
                finally:
                    ro2.close()
            finally:
                service.session.close(handle)
                store_ro.close()
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ Harness event.detail 完整原始事件/event_not_found/端口单源；"
          "snapshot/history/show 完整投影；since/stream 完整")


def test_durable_readonly_view_capability_matrix():
    """OUT-000728 Layer A：SessionReadHandle durable 视图/能力矩阵/无写盘。"""
    import hashlib

    from deeparche.orch.sqlite_session import SqliteSessionStore
    from deeparche.tests.support.context_fixture import (
        write_large_payload_session)

    with scoped_user_config(prefix="harness_ro_home_"):
        work = _work("harness_ro_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        sid = "ses_big"
        store = make_session_store(sessions_dir(work))
        try:
            info = write_large_payload_session(store, sid)
        finally:
            store.close()
        store_ro = make_session_store(sessions_dir(work))
        journal_ro = store_ro.open_journal(sid, read_only=True)
        try:
            raw_events = list(journal_ro.iter_events())
        finally:
            journal_ro.close()
        raw_by_id = {ev["event_id"]: ev for ev in raw_events}
        raw = info["raw"]
        ids = info["event_ids"]

        session_dir = Path(sessions_dir(work)) / sid
        def _hashes() -> dict[str, str]:
            out: dict[str, str] = {}
            for name in ("session.db", "session.meta.json"):
                path = session_dir / name
                if path.is_file():
                    out[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            return out

        before_hashes = _hashes()
        locks_dir = Path(sessions_dir(work)) / ".locks"
        assert not locks_dir.exists()

        runtime_calls: list = []

        def _forbid_runtime(*args, **kwargs):
            runtime_calls.append((args, kwargs))
            raise AssertionError("durable read-only view 不得构造 runtime")

        service = HarnessService(work, runtime_factory=_forbid_runtime)
        ref = SessionRef(work, sid, 0)
        acquire_calls: list = []
        open_calls: list[tuple[bool, bool]] = []
        orig_acquire = SqliteSessionStore.acquire_writer
        orig_open = SqliteSessionStore.open_journal

        def _forbid_acquire(self, *args, **kwargs):
            acquire_calls.append((args, kwargs))
            raise AssertionError("durable 只读视图不得 acquire writer lease")

        def _trace_open(self, session_id, *, read_only=False, lease=None):
            open_calls.append((bool(read_only), lease is None))
            if not read_only or lease is not None:
                raise AssertionError(
                    "durable 只读视图必须以 read_only=True/无 lease 打开："
                    f"read_only={read_only!r} lease={lease!r}")
            return orig_open(
                self, session_id, read_only=read_only, lease=lease)

        SqliteSessionStore.acquire_writer = _forbid_acquire
        SqliteSessionStore.open_journal = _trace_open
        try:
            handle = service.session.read(ref)
            assert isinstance(handle, SessionReadHandle)
            assert not isinstance(handle, SessionHandle)
            assert set(SessionReadHandle.__dataclass_fields__) == {
                "session_ref", "mode", "live", "runtime_attached"}
            assert handle.session_ref.session_id == sid
            assert handle.mode == "read_only"
            assert handle.live is False
            assert handle.runtime_attached is False
            for forbidden in ("lease_id", "owner_id", "attachment"):
                assert not hasattr(handle, forbidden), forbidden

            try:
                SessionReadHandle(ref, mode="write")
            except ValueError:
                pass
            else:
                raise AssertionError("SessionReadHandle.mode 非 read_only 必须拒绝")
            live_handle = SessionReadHandle(ref, live=True)
            _assert_error(
                lambda: service.session.state(live_handle),
                "read_only_live_unavailable")
            _assert_error(
                lambda: service.event.snapshot(live_handle),
                "read_only_live_unavailable")

            state = service.session.state(handle)
            assert isinstance(state, SessionState)
            assert state.runtime is None
            assert state.session_ref.session_id == sid

            snapshot = service.event.snapshot(handle)
            hist = service.event.history(handle, limit=50)
            shown = service.session.show(handle, limit=50)
            assert isinstance(snapshot, Snapshot)
            assert isinstance(hist, PageResult)
            assert isinstance(hist.page, InteractionPageMeta)
            assert isinstance(shown, PageResult)
            assert isinstance(shown.page, InteractionPageMeta)
            hist_records = [
                row for unit in hist.items for row in unit.records]
            shown_records = [
                row for unit in shown.items for row in unit.records]
            snap_records = [
                row for unit in snapshot.state["transcript"].items
                for row in unit.records]
            assert snap_records == hist_records
            assert shown_records == hist_records
            assert state.latest_seq == snapshot.cursor == snapshot.latest_seq
            by_id = {row["event_id"]: row for row in hist_records}
            assert len(by_id) == 7, by_id.keys()
            # 完整展示：无截断标记；大字段/媒体引用符合当前契约。
            assert "truncated" not in by_id[ids["small_user"]]
            for row in hist_records:
                assert "truncated" not in row, row["event_id"]
                assert "truncated_fields" not in row, row["event_id"]
            assert by_id[ids["tool_call"]]["payload"]["turn"]["parts"][2][
                "text"] == raw["big_text"]
            assert by_id[ids["tool_result"]]["payload"]["turn"]["parts"][0][
                "tool_result"] == raw["big_result"]
            media = by_id[ids["media"]]["payload"]["turn"]["parts"][0]
            assert "media_base64" not in media
            assert media["media_ref"]["retrieval"] == "event.detail"
            # event.detail 保持完整原始 payload（不裁剪）。
            command_detail = service.event.detail(
                handle, event_id=ids["command"])
            assert command_detail.payload == raw_by_id[
                ids["command"]]["payload"]
            assert command_detail.payload["text"] == raw["big_cmd"]
            tool_detail = service.event.detail(
                handle, event_id=ids["tool_result"])
            assert tool_detail.payload == raw_by_id[
                ids["tool_result"]]["payload"]

            # event.since 完整 payload + 游标增量无重复/无漏项。
            full_since = service.event.since(handle, 0, limit=500)
            assert isinstance(full_since.page, EventPageMeta)
            assert len(full_since.items) == len(raw_events)
            for env in full_since.items:
                raw_ev = raw_by_id[env.event_id]
                assert env.seq == int(raw_ev["seq"])
                assert env.event_id == raw_ev["event_id"]
                assert env.kind == raw_ev["kind"]
                assert env.ts == raw_ev["ts"]
                assert env.payload == raw_ev["payload"]
            seen_seqs: list[int] = []
            cursor = 0
            for _ in range(10):
                batch = service.event.since(handle, cursor, limit=2)
                assert all(ev.seq > cursor for ev in batch.items)
                seen_seqs.extend(ev.seq for ev in batch.items)
                if batch.items:
                    cursor = int(batch.items[-1].seq)
                if not batch.page.has_more:
                    break
            assert seen_seqs == sorted(int(ev["seq"]) for ev in raw_events)
            empty_future = service.event.since(handle, cursor + 50, limit=5)
            assert list(empty_future.items) == []
            assert empty_future.page.next_cursor is None
            assert empty_future.page.has_more is False

            # history 反向游标分页 + 前向方向 + show 同源游标。
            collected: list[str] = []
            before_cursor = None
            pages = 0
            while True:
                page = service.event.history(
                    handle, cursor=before_cursor, limit=2)
                collected.extend(
                    row["event_id"]
                    for unit in page.items for row in unit.records)
                pages += 1
                if not page.page.has_more:
                    break
                assert page.page.next_cursor is not None
                before_cursor = page.page.next_cursor.value
            # 单个 user unit 在 limit=2 下也必须完整返回（不拆 unit）。
            assert pages == 1
            assert len(collected) == len(set(collected)) == 7
            assert set(collected) == set(ids.values())
            show_tail = service.session.show(handle, limit=2)
            assert show_tail.page.has_more is False
            assert show_tail.page.next_cursor is None
            assert sum(len(unit.records) for unit in show_tail.items) == 7
            first_visible_seq = int(raw_by_id[ids["small_user"]]["seq"])
            after_page = service.event.history(
                handle, cursor=first_visible_seq - 1,
                direction="forward", limit=3)
            after_ids = {
                row["event_id"]
                for unit in after_page.items for row in unit.records}
            assert after_ids
            assert after_ids <= set(ids.values())

            for bad in ("x", 0, -1, 1001, True):
                _assert_error(
                    lambda b=bad: service.event.history(handle, limit=b),
                    "invalid_argument")
            _assert_error(
                lambda: service.event.history(handle, direction="sideways"),
                "invalid_argument")
            for bad_cursor in ("x", -1, True, 1.5, "2"):
                _assert_error(
                    lambda c=bad_cursor: service.event.history(
                        handle, cursor=c),
                    "invalid_argument")
            _assert_error(
                lambda: service.event.since(handle, -1),
                "invalid_argument")
            for bad_limit in (0, -1, 2001, "x", True, 1.5, "2"):
                _assert_error(
                    lambda b=bad_limit: service.event.since(
                        handle, 0, limit=b),
                    "invalid_argument")
            for bad_limit in (0, -1, 2001, "x", True, 1.5, "2"):
                _assert_error(
                    lambda b=bad_limit: service.event.stream(
                        handle, 0, limit=b),
                    "invalid_argument")
            for bad_before in (-1, "x", True, 1.5, "2"):
                _assert_error(
                    lambda c=bad_before: service.session.show(
                        handle, cursor=c),
                    "invalid_argument")
            _assert_error(
                lambda: service.event.detail(handle, event_id="missing"),
                "event_not_found")
            _assert_error(
                lambda: service.event.detail(handle, event_id="  "),
                "event_not_found")

            # 并发读取同一 read handle：无共享可变状态，结果稳定。
            from concurrent.futures import ThreadPoolExecutor

            def _concurrent_probe(_: int) -> tuple:
                return (
                    service.session.state(handle).latest_seq,
                    sum(len(unit.records) for unit in (
                        service.event.snapshot(handle).state[
                            "transcript"].items)),
                    len(service.event.history(handle, limit=3).items),
                    len(service.event.since(handle, 0, limit=3).items),
                )

            with ThreadPoolExecutor(max_workers=3) as pool:
                probes = list(pool.map(_concurrent_probe, range(3)))
            assert all(probe == probes[0] for probe in probes)
            assert probes[0][0] == state.latest_seq

            # runtime-only API：明确 read_only_live_unavailable（不 fake）。
            runtime_only = [
                ("startup", lambda: service.startup(handle)),
                ("capabilities", lambda: service.capabilities(handle)),
                ("turn.status", lambda: service.turn.status(handle)),
                ("turn.user_activity",
                 lambda: service.turn.user_activity(handle)),
                ("turn.boundary", lambda: service.turn.boundary(handle)),
                ("queue.get", lambda: service.queue.get(handle, "x")),
                ("queue.list", lambda: service.queue.list(handle)),
                ("queue.list_items",
                 lambda: service.queue.list_items(handle)),
                ("approval.list", lambda: service.approval.list(handle)),
                ("approval.get",
                 lambda: service.approval.get(handle, "x")),
                ("config.source", lambda: service.config.source(handle)),
                ("config.get", lambda: service.config.get(handle, "k")),
                ("config.list", lambda: service.config.list(handle)),
                ("config.sections", lambda: service.config.sections(handle)),
                ("config.keys", lambda: service.config.keys(handle)),
                ("config.backups", lambda: service.config.backups(handle)),
                ("cost.summary", lambda: service.cost.summary(handle)),
                ("cost.full", lambda: service.cost.full(handle)),
                ("cost.report", lambda: service.cost.report(handle)),
                ("cost.turns", lambda: service.cost.turns(handle)),
                ("cost.steps", lambda: service.cost.steps(handle)),
                ("input.storage", lambda: service.input.storage(handle)),
                ("input_history.list",
                 lambda: service.input_history.list(handle)),
                ("attachment.get",
                 lambda: service.attachment.get(handle, "a")),
                ("command.candidates",
                 lambda: service.command.candidates(handle, "/x")),
                ("session.restore_info",
                 lambda: service.session.restore_info(handle)),
                ("session.branch_info",
                 lambda: service.session.branch_info(handle)),
                ("event.targets", lambda: service.event.targets(handle)),
                ("event.stream", lambda: service.event.stream(handle, 0)),
            ]
            for name, fn in runtime_only:
                exc = _assert_error(fn, "read_only_live_unavailable")
                assert "未连接运行态" in exc.message, (name, exc.message)
                assert exc.details.get("method") == name, (name, exc.details)
                assert exc.details.get("live") is False, (name, exc.details)
                assert exc.details.get("runtime_attached") is False, (
                    name, exc.details)
            _assert_error(
                lambda: service.session.get(handle),
                "read_only_unsupported")

            # mutation 统一 read_only 拒绝（写方法不接受只读句柄）。
            mutations = [
                ("session.rename",
                 lambda: service.session.rename(handle, "x")),
                ("session.copy",
                 lambda: service.session.copy(handle, work)),
                ("session.move",
                 lambda: service.session.move(handle, work)),
                ("session.delete", lambda: service.session.delete(handle)),
                ("session.open", lambda: service.session.open(handle)),
                ("session.resume", lambda: service.session.resume(handle)),
                ("session.close", lambda: service.session.close(handle)),
                ("session.save", lambda: service.session.save(handle)),
                ("session.revert_plan",
                 lambda: service.session.revert_plan(handle, scope="x")),
                ("session.revert_commit",
                 lambda: service.session.revert_commit(handle, "p")),
                ("session.revert_undo",
                 lambda: service.session.revert_undo(handle)),
                ("session.fork", lambda: service.session.fork(handle)),
                ("turn.submit", lambda: service.turn.submit(handle, "x")),
                ("turn.stream", lambda: service.turn.stream(handle, "x")),
                ("turn.run", lambda: service.turn.run(handle, "x")),
                ("turn.drive", lambda: service.turn.drive(handle, "x")),
                ("turn.cancel", lambda: service.turn.cancel(handle)),
                ("queue.create",
                 lambda: service.queue.create(handle, "user_text", "x")),
                ("queue.update",
                 lambda: service.queue.update(handle, "i", "x")),
                ("queue.remove",
                 lambda: service.queue.remove(handle, "i")),
                ("queue.clear", lambda: service.queue.clear(handle)),
                ("approval.decide",
                 lambda: service.approval.decide(handle, "r", "approve")),
                ("config.set",
                 lambda: service.config.set(handle, "k", "v")),
                ("config.unset",
                 lambda: service.config.unset(handle, "k")),
                ("config.restore",
                 lambda: service.config.restore(handle, "b")),
                ("input.attach",
                 lambda: service.input.attach(
                     handle, "a.txt", "text/plain", b"x")),
                ("input.drop", lambda: service.input.drop(handle, "a")),
                ("input.cleanup",
                 lambda: service.input.cleanup(handle)),
                ("attachment.attach",
                 lambda: service.attachment.attach(handle)),
                ("attachment.detach",
                 lambda: service.attachment.detach(handle, "a")),
                ("attachment.transfer_controller",
                 lambda: service.attachment.transfer_controller(handle, "a")),
                ("input_history.record",
                 lambda: service.input_history.record(handle, "x")),
                ("input_history.clear",
                 lambda: service.input_history.clear(handle)),
                ("command.execute",
                 lambda: service.command.execute(handle, "/x")),
                ("workspace.use",
                 lambda: service.workspace.use(work, handle=handle)),
            ]
            for name, fn in mutations:
                exc = _assert_error(fn, "read_only")
                assert "只读会话句柄不允许写操作" in exc.message, (
                    name, exc.message)

            assert runtime_calls == []
            assert service._host.list_sessions() == []
            assert acquire_calls == []
            assert open_calls
            assert all(read_only and no_lease
                       for read_only, no_lease in open_calls)
        finally:
            SqliteSessionStore.acquire_writer = orig_acquire
            SqliteSessionStore.open_journal = orig_open

        assert _hashes() == before_hashes
        assert not locks_dir.exists()
        assert not (session_dir / "session.json").exists()
    print("✅ durable 只读视图（SessionReadHandle/能力矩阵/分页/截断/无 runtime/"
          "lease/写盘/拒绝）")


def test_durable_readonly_cross_process_writer_and_child_session():
    """OUT-000728 L3：跨进程 SQLite writer 活跃/提交/未提交边界 + 子代理会话。"""
    child_script = r"""
import json, sqlite3, sys
from pathlib import Path
from deeparche.orch.sqlite_session import SqliteSessionStore

sessions_path, sid, committed_id, uncommitted_id = sys.argv[1:5]
store = SqliteSessionStore(Path(sessions_path))
lease = store.acquire_writer(sid, "harness-child-owner")
journal = store.open_journal(sid, lease=lease)
seq = int(journal.latest_seq() or 0) + 1
journal.append({
    "event_id": committed_id, "seq": seq, "kind": "turn",
    "payload": {"turn": {"role": "user", "parts": [
        {"type": "text", "text": "CHILD-COMMITTED"}]}},
    "ts": "2026-12-16T00:00:00Z",
})
db_path = Path(sessions_path) / sid / "session.db"
conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
conn.execute("PRAGMA busy_timeout = 5000")
conn.execute("BEGIN IMMEDIATE")
row = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM events").fetchone()
useq = int(row[0])
payload = {"turn": {"role": "user", "parts": [
    {"type": "text", "text": "CHILD-UNCOMMITTED"}]}}
conn.execute(
    "INSERT INTO events(seq, event_id, kind, payload_json, created_at, "
    "turn_id) VALUES(?,?,?,?,?,?)",
    (useq, uncommitted_id, "turn",
     json.dumps(payload, ensure_ascii=False),
     "2026-01-01T00:00:00Z", ""))
print(json.dumps({"committed_id": committed_id, "committed_seq": seq,
                  "uncommitted_id": uncommitted_id,
                  "uncommitted_seq": useq}), flush=True)
if sys.stdin.readline().strip() != "commit":
    raise SystemExit("expected commit")
conn.execute("COMMIT")
print("committed", flush=True)
sys.stdin.readline()
conn.close()
journal.close()
store.release_writer(sid, "harness-child-owner")
print("done", flush=True)
"""
    import hashlib

    from deeparche.orch.sqlite_session import SqliteSessionStore

    with scoped_user_config(prefix="harness_xproc_home_"):
        work = _work("harness_xproc_")
        child_sid = "ses-child-subagent"
        committed_id = "evt-child-committed"
        uncommitted_id = "evt-child-uncommitted"
        store = make_session_store(sessions_dir(work))
        try:
            write_event_session(
                store, child_sid, "SYS",
                [{"role": "user", "content": "seed-child"}],
                checkpoint={
                    "agent_type": "subagent",
                    "parent": "ses-parent",
                    "root": "ses-parent",
                    "lineage": ["ses-parent"],
                })
        finally:
            store.close()

        env = dict(os.environ)
        env["PYTHONPATH"] = str(code_dir)
        env["PYTHONUTF8"] = "1"
        env["DACH_ALLOW_NEWER_PY"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [sys.executable, "-c", child_script, str(sessions_dir(work)),
             child_sid, committed_id, uncommitted_id],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env,
            creationflags=NO_WINDOW_FLAGS)
        try:
            ready_line = proc.stdout.readline().strip()
            assert ready_line, proc.stderr.read()
            ready = json.loads(ready_line)
            assert ready["committed_id"] == committed_id
            assert proc.poll() is None

            session_dir = Path(sessions_dir(work)) / child_sid
            meta_path = session_dir / "session.meta.json"
            assert meta_path.is_file()
            # meta cache 缺失：只读视图以 DB 状态为准，且不重建缓存。
            meta_path.unlink()

            def _hashes() -> dict[str, str]:
                out = {}
                for name in ("session.db", "session.db-wal",
                             "session.meta.json"):
                    path = session_dir / name
                    if path.is_file():
                        out[name] = hashlib.sha256(
                            path.read_bytes()).hexdigest()
                return out

            before_hashes = _hashes()
            runtime_calls: list = []

            def _forbid_runtime(*args, **kwargs):
                runtime_calls.append((args, kwargs))
                raise AssertionError("跨进程只读读取不得构造 runtime")

            service = HarnessService(work, runtime_factory=_forbid_runtime)
            ref = SessionRef(work, child_sid, 0)
            acquire_calls: list = []
            open_modes: list[tuple[bool, bool]] = []
            orig_acquire = SqliteSessionStore.acquire_writer
            orig_open = SqliteSessionStore.open_journal

            def _forbid_acquire(self, *args, **kwargs):
                acquire_calls.append((args, kwargs))
                raise AssertionError("reader 不得 acquire writer lease")

            def _trace_open(self, session_id, *, read_only=False, lease=None):
                open_modes.append((bool(read_only), lease is None))
                if not read_only or lease is not None:
                    raise AssertionError(
                        "reader 必须以 read_only=True/无 lease 打开 journal")
                return orig_open(
                    self, session_id, read_only=read_only, lease=lease)

            SqliteSessionStore.acquire_writer = _forbid_acquire
            SqliteSessionStore.open_journal = _trace_open
            try:
                handle = service.session.read(ref)
                assert handle.live is False
                assert not meta_path.exists()
                info = service.session.get(ref).info
                assert info is not None and info.agent_kind == "subagent"
                state = service.session.state(handle)
                assert state.runtime is None
                assert state.info.agent_kind == "subagent"
                assert state.latest_seq == ready["committed_seq"]
                assert not meta_path.exists()

                # 未提交事务边界：读 committed，不读 uncommitted；不阻塞。
                started = time.monotonic()
                since = service.event.since(handle, 0, limit=500)
                snapshot = service.event.snapshot(handle)
                shown = service.session.show(handle, limit=20)
                detail_committed = service.event.detail(
                    handle, event_id=committed_id)
                assert time.monotonic() - started < 5.0
                event_ids = [ev.event_id for ev in since.items]
                assert committed_id in event_ids
                assert uncommitted_id not in event_ids
                assert max(ev.seq for ev in since.items) == (
                    ready["committed_seq"])
                transcript_rows = [
                    row for unit in snapshot.state["transcript"].items
                    for row in unit.records]
                assert "CHILD-COMMITTED" in json.dumps(
                    transcript_rows, ensure_ascii=False)
                assert "CHILD-UNCOMMITTED" not in json.dumps(
                    transcript_rows, ensure_ascii=False)
                assert committed_id in [
                    row.get("event_id")
                    for unit in shown.items for row in unit.records]
                assert detail_committed.payload["turn"]["parts"][0][
                    "text"] == "CHILD-COMMITTED"
                _assert_error(
                    lambda: service.event.detail(
                        handle, event_id=uncommitted_id),
                    "event_not_found")
                _assert_error(
                    lambda: service.event.detail(
                        handle, event_id="missing-child-event"),
                    "event_not_found")
                assert proc.poll() is None
                assert _hashes() == before_hashes
                assert not meta_path.exists()

                # 提交后：复用同一 read handle 的增量轮询可见新事件。
                proc.stdin.write("commit\n")
                proc.stdin.flush()
                assert proc.stdout.readline().strip() == "committed"
                delta = service.event.since(
                    handle, state.latest_seq, limit=10)
                assert [ev.event_id for ev in delta.items] == [
                    uncommitted_id]
                assert [ev.seq for ev in delta.items] == [
                    ready["uncommitted_seq"]]
                assert delta.items[0].payload["turn"]["parts"][0][
                    "text"] == "CHILD-UNCOMMITTED"
                after_state = service.session.state(handle)
                assert after_state.latest_seq == ready["uncommitted_seq"]
                detail_after = service.event.detail(
                    handle, event_id=uncommitted_id)
                assert detail_after.seq == ready["uncommitted_seq"]
                assert detail_after.payload["turn"]["parts"][0][
                    "text"] == "CHILD-UNCOMMITTED"
                assert proc.poll() is None
                assert not meta_path.exists()
                assert runtime_calls == []
                assert service._host.list_sessions() == []
                assert acquire_calls == []
                assert open_modes
                assert all(read_only and no_lease
                           for read_only, no_lease in open_modes)
            finally:
                SqliteSessionStore.acquire_writer = orig_acquire
                SqliteSessionStore.open_journal = orig_open

            proc.stdin.write("exit\n")
            proc.stdin.flush()
            assert proc.stdout.readline().strip() == "done"
            proc.wait(timeout=20)
            assert proc.returncode == 0, proc.stderr.read()
            # writer 句柄/进程关闭后，已发出的 read handle 仍可稳定读取。
            closed_state = service.session.state(handle)
            assert closed_state.latest_seq == ready["uncommitted_seq"]
            closed_since = service.event.since(handle, 0, limit=500)
            assert uncommitted_id in [
                ev.event_id for ev in closed_since.items]
            assert runtime_calls == []
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
    print("✅ 跨进程 SQLite writer 活跃/提交/未提交边界 + 子代理会话只读")


def test_durable_readonly_failures_and_file_backend():
    """OUT-000728：缺失/旧格式/损坏 fail-visible + File 后端只读行为。"""
    import hashlib

    from deeparche.orch.session import FileSessionStore

    with scoped_user_config(prefix="harness_ro_fail_home_"):
        work = _work("harness_ro_fail_")
        store = make_session_store(sessions_dir(work))
        try:
            write_event_session(
                store, "ses-corrupt", "SYS",
                [{"role": "user", "content": "will-corrupt"}],
                checkpoint={})
        finally:
            store.close()
        corrupt_dir = Path(sessions_dir(work)) / "ses-corrupt"
        (corrupt_dir / "session.db").write_bytes(b"not a sqlite database")
        legacy_work = _work("harness_ro_legacy_work_")
        legacy_store = FileSessionStore(sessions_dir(legacy_work))
        write_event_session(
            legacy_store, "ses-legacy", "SYS",
            [{"role": "user", "content": "legacy"}], checkpoint={})
        legacy_store.close()
        legacy_dir = Path(sessions_dir(legacy_work)) / "ses-legacy"
        legacy_before = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in legacy_dir.iterdir() if p.is_file()}

        service = HarnessService(work)
        missing_ref = SessionRef(work, "ses-missing", 0)
        _assert_error(
            lambda: service.session.read(missing_ref), "session_not_found")
        missing_handle = SessionReadHandle(missing_ref)
        for label, fn in [
            ("state", lambda: service.session.state(missing_handle)),
            ("show", lambda: service.session.show(missing_handle)),
            ("snapshot", lambda: service.event.snapshot(missing_handle)),
            ("history", lambda: service.event.history(missing_handle)),
            ("since", lambda: service.event.since(missing_handle, 0)),
            ("detail", lambda: service.event.detail(
                missing_handle, event_id="evt-x")),
        ]:
            exc = _assert_error(fn, "session_not_found")
            assert exc.code == "session_not_found", label

        corrupt_ref = SessionRef(work, "ses-corrupt", 0)
        _assert_error(
            lambda: service.session.read(corrupt_ref), "session_corrupt")
        corrupt_handle = SessionReadHandle(corrupt_ref)
        for fn in (
            lambda: service.session.state(corrupt_handle),
            lambda: service.session.show(corrupt_handle),
            lambda: service.event.snapshot(corrupt_handle),
            lambda: service.event.history(corrupt_handle),
            lambda: service.event.since(corrupt_handle, 0),
            lambda: service.event.detail(corrupt_handle, event_id="evt-x"),
        ):
            _assert_error(fn, "session_corrupt")

        legacy_service = HarnessService(legacy_work)
        legacy_ref = SessionRef(legacy_work, "ses-legacy", 0)
        _assert_error(
            lambda: legacy_service.session.read(legacy_ref),
            "migration_required")
        legacy_handle = SessionReadHandle(legacy_ref)
        for fn in (
            lambda: legacy_service.session.state(legacy_handle),
            lambda: legacy_service.session.show(legacy_handle),
            lambda: legacy_service.event.snapshot(legacy_handle),
            lambda: legacy_service.event.history(legacy_handle),
            lambda: legacy_service.event.since(legacy_handle, 0),
            lambda: legacy_service.event.detail(
                legacy_handle, event_id="evt-x"),
        ):
            _assert_error(fn, "migration_required")
        assert not (legacy_dir / "session.db").exists()
        assert {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in legacy_dir.iterdir() if p.is_file()} == legacy_before

        # File 后端：只读视图合同；缺索引 fail-visible 且不自动重建。
        file_work = _work("harness_ro_file_")
        file_sessions = sessions_dir(file_work)
        file_store = FileSessionStore(file_sessions)
        try:
            write_event_session(
                file_store, "ses-file", "SYS",
                [{"role": "user", "content": "file-hi"},
                 {"role": "assistant", "content": "file-ok"}],
                checkpoint={})
            write_event_session(
                file_store, "ses-file-no-index", "SYS",
                [{"role": "user", "content": "no-index"}],
                checkpoint={})
        finally:
            file_store.close()
        file_dir = Path(file_sessions) / "ses-file"
        file_before = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in file_dir.iterdir() if p.is_file()}
        no_index_dir = Path(file_sessions) / "ses-file-no-index"
        index_path = no_index_dir / "events.jsonl.index"
        assert index_path.is_file()
        index_path.unlink()
        assert not (Path(file_sessions) / ".locks").exists()

        import deeparche.product.orch.workspace_service as workspace_module
        orig_make_store = workspace_module.make_session_store
        runtime_calls: list = []

        def _file_store(path):
            return FileSessionStore(path)

        def _forbid_runtime(*args, **kwargs):
            runtime_calls.append((args, kwargs))
            raise AssertionError("File 只读视图不得构造 runtime")

        workspace_module.make_session_store = _file_store
        try:
            file_service = HarnessService(
                file_work, runtime_factory=_forbid_runtime)
            file_ref = SessionRef(file_work, "ses-file", 0)
            file_handle = file_service.session.read(file_ref)
            assert file_handle.live is False
            state = file_service.session.state(file_handle)
            assert state.runtime is None and state.latest_seq > 0
            history = file_service.event.history(file_handle, limit=50)
            snapshot = file_service.event.snapshot(file_handle)
            shown = file_service.session.show(file_handle, limit=50)
            since = file_service.event.since(file_handle, 0, limit=500)
            hist_records = [
                row for unit in history.items for row in unit.records]
            snap_records = [
                row for unit in snapshot.state["transcript"].items
                for row in unit.records]
            shown_records = [
                row for unit in shown.items for row in unit.records]
            assert hist_records == shown_records == snap_records
            assert len(since.items) == len(hist_records) or (
                len(since.items) >= len(hist_records))
            detail = file_service.event.detail(
                file_handle, event_id=since.items[0].event_id)
            assert detail.event_id == since.items[0].event_id
            assert {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in file_dir.iterdir() if p.is_file()} == file_before
            assert not (Path(file_sessions) / ".locks").exists()
            assert runtime_calls == []

            no_index_handle = file_service.session.read(
                SessionRef(file_work, "ses-file-no-index", 0))
            for fn in (
                lambda: file_service.session.state(no_index_handle),
                lambda: file_service.session.show(no_index_handle),
                lambda: file_service.event.snapshot(no_index_handle),
                lambda: file_service.event.history(no_index_handle),
                lambda: file_service.event.since(no_index_handle, 0),
            ):
                _assert_error(fn, "session_corrupt")
            assert not index_path.exists(), "File 只读路径不得自动重建索引"
            # detail 经端口回退只读扫描可查单事件，仍不自动重建索引。
            first_event = json.loads(
                (no_index_dir / "events.jsonl").read_text(
                    encoding="utf-8").splitlines()[0])
            no_index_detail = file_service.event.detail(
                no_index_handle, event_id=first_event["event_id"])
            assert no_index_detail.event_id == first_event["event_id"]
            assert not index_path.exists()
            assert runtime_calls == []
        finally:
            workspace_module.make_session_store = orig_make_store
        # File 后端不伪称跨进程实时一致：无 session.db，读路径不建库/锁。
        assert not (file_dir / "session.db").exists()
        assert not (Path(file_sessions) / ".locks").exists()
    print("✅ 缺失/旧格式/损坏 fail-visible + File 后端只读合同/缺索引拒绝")


def test_live_observer_read_handle_capability_matrix():
    """OUT-000729：Host 已打开 runtime 时按 session_ref 获取 live observer。"""
    import deeparche.product.orch.assembly as assembly_mod
    from deeparche.product.harness import (
        CostReportInfo, InputStorageInfo, TurnStatus,
    )
    from deeparche.product.orch.approval_api import KIND_COMMAND

    with scoped_user_config(prefix="harness_live_home_"):
        work = _work("harness_live_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        sid = "ses-live"
        _seed(work, sid, [
            {"role": "user", "content": "seed-q"},
            {"role": "assistant", "content": "seed-a"},
        ])
        orig_adapter = _providers_mod.build_adapter
        orig_assemble = assembly_mod.assemble_session
        adapter_calls = [0]
        assemble_calls = [0]

        def _adapter(**kwargs):
            adapter_calls[0] += 1
            return _FakeAdapter()

        def _assemble(*args, **kwargs):
            assemble_calls[0] += 1
            return orig_assemble(*args, **kwargs)

        _providers_mod.build_adapter = _adapter
        assembly_mod.assemble_session = _assemble
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            factory_calls = [0]

            def _make(ref, *, restore=False):
                factory_calls[0] += 1
                return ProductRuntime(
                    provider="fake", api_key="k",
                    work_dir=ref.work_dir,
                    session_id=ref.session_id or None,
                    load_env=False, sandbox_mode="passthrough")

            service = HarnessService(work, runtime_factory=_make)
            ref = SessionRef(work, sid, 0)

            # 无 runtime：Layer A durable，不构造 runtime/lease。
            durable = service.session.read(ref)
            assert durable.live is False
            assert durable.runtime_attached is False
            assert factory_calls[0] == 0
            assert service._host.list_sessions() == []
            assert service.session.state(durable).runtime is None
            _assert_error(
                lambda: service.turn.status(durable),
                "read_only_live_unavailable")

            # 打开 writer runtime；此前发出的 durable 句柄不因此变成 live。
            writer = service.session.open(ref, owner_id="writer-live")
            assert factory_calls[0] == 1
            runtime = service._runtime(writer)
            assert service.session.state(durable).runtime is None
            assert service.event.snapshot(durable).session_ref.session_id == sid
            _assert_error(
                lambda: service.queue.list(durable),
                "read_only_live_unavailable")

            ran = service.turn.run(writer, "live-turn")
            assert ran.final_content == "harness-ok"
            attachments_before = dict(runtime._attachments)
            tools_before = runtime.tools
            components_before = runtime.components
            factory_before = factory_calls[0]
            adapter_before = adapter_calls[0]
            assemble_before = assemble_calls[0]

            live = service.session.read(ref)
            assert live.live is True and live.runtime_attached is True
            assert live.mode == "read_only"
            assert live.session_ref.session_id == sid
            assert not isinstance(live, SessionHandle)
            for forbidden in ("lease_id", "owner_id", "attachment"):
                assert not hasattr(live, forbidden), forbidden

            # 不触发 runtime/工具/模型装配；只新增 observer attachment。
            assert factory_calls[0] == factory_before
            assert adapter_calls[0] == adapter_before
            assert assemble_calls[0] == assemble_before
            assert runtime.tools is tools_before
            assert runtime.components is components_before
            new_ids = set(runtime._attachments) - set(attachments_before)
            assert len(new_ids) == 1, new_ids
            observer_pid = next(iter(new_ids))
            observer_att = runtime.get_attachment(observer_pid)
            assert observer_att is not None
            assert observer_att.role == "observer"
            assert observer_att.lease_id is None
            assert runtime._controller_attachment_id == (
                writer.attachment.attachment_id)
            assert service._host.acquire_writer(
                writer.session_ref, "writer-live").lease_id == writer.lease_id

            # 构造 live 数据：队列 + 待批 + 对话输入附件。
            q1 = service.queue.create(writer, "user_text", "live-q1")
            q2 = service.queue.create(writer, "user_text", "live-q2")
            assert q1.accepted and q2.accepted
            local = runtime._local_approval_service()
            req = local.request(
                session_id=sid, call_id="live-call", tool_name="/live",
                args={}, requester="main", reason="live-r",
                kind=KIND_COMMAND)
            att_ref = service.input.attach(
                writer, "live.txt", "text/plain", b"hello-live")
            assert att_ref.attachment_id

            # event.* / show / state 走 runtime 实时只读单源。
            snap = service.event.snapshot(live)
            snap_writer = service.event.snapshot(writer)
            assert snap.state["transcript"] == snap_writer.state["transcript"]
            assert snap.cursor == snap_writer.cursor
            history = service.event.history(live, limit=100)
            shown = service.session.show(live, limit=100)
            hist_records = [
                row for unit in history.items for row in unit.records]
            shown_records = [
                row for unit in shown.items for row in unit.records]
            writer_hist = service.event.history(writer, limit=100)
            writer_records = [
                row for unit in writer_hist.items for row in unit.records]
            assert hist_records == shown_records == writer_records
            since = service.event.since(live, 0, limit=500)
            since_writer = service.event.since(writer, 0, limit=500)
            assert [e.event_id for e in since.items] == [
                e.event_id for e in since_writer.items]
            assert since.items
            latest = since.items[-1]
            detail = service.event.detail(live, event_id=latest.event_id)
            assert detail.event_id == latest.event_id
            assert detail.payload == latest.payload
            _assert_error(
                lambda: service.event.detail(live, event_id="missing-live"),
                "event_not_found")
            streamed = list(service.event.stream(live, 0, limit=500))
            assert [e.event_id for page in streamed for e in page.items] == [
                e.event_id for e in since.items]
            targets = service.event.targets(live, limit=50)
            assert isinstance(targets, PageResult)
            assert isinstance(targets.page, EntityPageMeta)
            assert all(isinstance(row, TargetRow) for row in targets.items)

            state = service.session.state(live)
            assert isinstance(state.runtime, SessionRuntimeState)
            assert state.runtime.available is True
            assert state.runtime.queue_depth == 2
            assert state.runtime.pending_approvals is not None
            assert state.runtime.pending_approvals >= 1
            assert state.latest_seq == snap.cursor == snap.latest_seq

            status = service.turn.status(live)
            assert isinstance(status, TurnStatus)
            assert status.pending.page.depth == 2
            assert [item.item_id for item in status.pending.items] == [
                q1.item_id, q2.item_id]
            qpage = service.queue.list(live, limit=10)
            assert qpage.page.depth == 2
            assert [item.item_id for item in qpage.items] == [
                q1.item_id, q2.item_id]
            assert service.queue.list_items(live, limit=10) == qpage
            assert service.queue.get(live, q2.item_id).text == "live-q2"

            apage = service.approval.list(live, limit=100)
            assert isinstance(apage, PageResult)
            arow = next(row for row in apage.items
                        if row["request_id"] == req.request_id)
            assert arow["can_decide"] is False
            assert service.approval.get(live, req.request_id)[
                "can_decide"] is False

            report = service.cost.report(live, include_turn_rows=True)
            assert isinstance(report, CostReportInfo)
            assert report.session_id == sid
            assert service.cost.summary(live)
            assert service.cost.full(live)
            assert service.cost.turns(live).page.session_id == sid
            assert service.cost.steps(live).page.session_id == sid

            storage = service.input.storage(live)
            assert isinstance(storage, InputStorageInfo)
            assert storage == service.input.storage(writer)
            assert storage.files == 1 and storage.bytes == len(b"hello-live")
            assert service.input_history.list(live) == (
                service.input_history.list(writer))
            assert service.startup(live).session_ref.session_id == sid
            assert service.capabilities(live).tools == (
                service.capabilities(writer).tools)
            assert service.config.source(live) == service.config.source(writer)
            assert service.config.get(live, "display.verbose") == (
                service.config.get(writer, "display.verbose"))
            assert service.session.restore_info(live).source == "none"
            assert service.session.branch_info(live)["session_id"] == sid
            assert service.command.candidates(live, "/") == (
                service.command.candidates(writer, "/"))
            assert service.attachment.get(
                live, observer_pid).role == "observer"

            # 能力矩阵外/伪造 live 句柄 fail-visible；mutation 统一 read_only。
            _assert_error(
                lambda: service.session.get(live), "read_only_unsupported")
            _assert_error(
                lambda: service.session.read(live), "invalid_argument")
            mutations = [
                ("session.rename",
                 lambda: service.session.rename(live, "x")),
                ("session.copy",
                 lambda: service.session.copy(live, work)),
                ("session.move", lambda: service.session.move(live, work)),
                ("session.delete", lambda: service.session.delete(live)),
                ("session.open", lambda: service.session.open(live)),
                ("session.resume", lambda: service.session.resume(live)),
                ("session.save", lambda: service.session.save(live)),
                ("session.revert_plan",
                 lambda: service.session.revert_plan(live, scope="x")),
                ("session.revert_commit",
                 lambda: service.session.revert_commit(live, "p")),
                ("session.revert_undo",
                 lambda: service.session.revert_undo(live)),
                ("session.fork", lambda: service.session.fork(live)),
                ("turn.submit", lambda: service.turn.submit(live, "x")),
                ("turn.stream", lambda: service.turn.stream(live, "x")),
                ("turn.run", lambda: service.turn.run(live, "x")),
                ("turn.drive", lambda: service.turn.drive(live, "x")),
                ("turn.cancel", lambda: service.turn.cancel(live)),
                ("turn.user_activity",
                 lambda: service.turn.user_activity(live)),
                ("turn.boundary", lambda: service.turn.boundary(live)),
                ("queue.create",
                 lambda: service.queue.create(live, "user_text", "x")),
                ("queue.update",
                 lambda: service.queue.update(live, "i", "x")),
                ("queue.remove", lambda: service.queue.remove(live, "i")),
                ("queue.clear", lambda: service.queue.clear(live)),
                ("approval.decide",
                 lambda: service.approval.decide(live, "r", "approve")),
                ("config.set",
                 lambda: service.config.set(live, "k", "v")),
                ("config.unset",
                 lambda: service.config.unset(live, "k")),
                ("config.restore",
                 lambda: service.config.restore(live, "b")),
                ("input.attach",
                 lambda: service.input.attach(
                     live, "a.txt", "text/plain", b"x")),
                ("input.drop", lambda: service.input.drop(live, "a")),
                ("input.cleanup", lambda: service.input.cleanup(live)),
                ("attachment.attach",
                 lambda: service.attachment.attach(live)),
                ("attachment.detach",
                 lambda: service.attachment.detach(live, "a")),
                ("attachment.transfer_controller",
                 lambda: service.attachment.transfer_controller(live, "a")),
                ("input_history.record",
                 lambda: service.input_history.record(live, "x")),
                ("input_history.clear",
                 lambda: service.input_history.clear(live)),
                ("command.execute",
                 lambda: service.command.execute(live, "/x")),
                ("workspace.use",
                 lambda: service.workspace.use(work, handle=live)),
            ]
            for name, fn in mutations:
                exc = _assert_error(fn, "read_only")
                assert "只读会话句柄不允许写操作" in exc.message, (
                    name, exc.message)

            # observer close 只释放自身 attachment；writer/runtime 继续。
            service.session.close(live)
            assert runtime.get_attachment(observer_pid) is None
            assert service._host.get(writer.session_ref) is runtime
            assert runtime._closed is False
            assert runtime.get_attachment(
                writer.attachment.attachment_id) is not None
            assert service._host.acquire_writer(
                writer.session_ref, "writer-live").lease_id == writer.lease_id
            _assert_error(
                lambda: service.turn.status(live),
                "read_only_live_unavailable")
            _assert_error(
                lambda: service.session.close(live),
                "read_only_live_unavailable")
            after = service.queue.create(writer, "user_text", "after-close")
            assert after.accepted
            assert service.queue.remove(writer, after.item_id) is True
            assert service.event.snapshot(writer).cursor >= snap.cursor

            # 多 observer 并发 attach/close 独立；writer 始终不受影响。
            from concurrent.futures import ThreadPoolExecutor

            before_multi = set(runtime._attachments)

            def _open(_: int) -> SessionReadHandle:
                return service.session.read(ref)

            with ThreadPoolExecutor(max_workers=4) as pool:
                observers = list(pool.map(_open, range(4)))
            assert all(o.live and o.runtime_attached for o in observers)
            multi_ids = set(runtime._attachments) - before_multi
            assert len(multi_ids) == 4, multi_ids
            assert all(runtime.get_attachment(aid).role == "observer"
                       and runtime.get_attachment(aid).lease_id is None
                       for aid in multi_ids)
            for obs in observers:
                assert service.turn.status(obs).pending.page.depth == 2
                assert service.session.state(obs).runtime.available is True
            count_before_close = len(runtime._attachments)
            service.session.close(observers[0])
            assert len(runtime._attachments) == count_before_close - 1
            assert runtime.get_attachment(observer_pid) is None
            for obs in observers[1:]:
                assert service.turn.status(obs).pending.page.depth == 2
                assert service.session.state(obs).runtime.available is True
            assert runtime._closed is False
            assert service._host.acquire_writer(
                writer.session_ref, "writer-live").lease_id == writer.lease_id
            for obs in observers[1:]:
                service.session.close(obs)
            assert service._host.get(writer.session_ref) is runtime
            assert runtime._closed is False
            service.session.close(writer)
            assert service._host.list_sessions() == []
        finally:
            assembly_mod.assemble_session = orig_assemble
            _providers_mod.build_adapter = orig_adapter
            os.environ.pop("FAKE_KEY", None)
    print("✅ live observer：live 数据/零装配 spy/mutation read_only/"
          "多 observer 独立 close 不影响 writer/runtime")


def test_live_observer_no_runtime_child_and_file_boundary():
    """OUT-000729：无 runtime durable、子代理 child、File 边界。"""
    from deeparche.orch.session import FileSessionStore
    from deeparche.orch.sqlite_session import SqliteSessionStore
    import deeparche.product.orch.workspace_service as workspace_module

    with scoped_user_config(prefix="harness_live_child_home_"):
        work = _work("harness_live_child_")
        store = make_session_store(sessions_dir(work))
        try:
            write_event_session(
                store, "ses-main", "SYS",
                [{"role": "user", "content": "main-hi"}], checkpoint={})
            write_event_session(
                store, "ses-child", "SYS",
                [{"role": "user", "content": "child-hi"}],
                checkpoint={
                    "agent_type": "subagent",
                    "parent": "ses-main",
                    "root": "ses-main",
                    "lineage": ["ses-main"],
                })
        finally:
            store.close()

        acquire_calls: list = []
        orig_acquire = SqliteSessionStore.acquire_writer

        def _spy_acquire(self, *args, **kwargs):
            acquire_calls.append((args, kwargs))
            return orig_acquire(self, *args, **kwargs)

        factory_calls: list = []

        def _forbid_runtime(*args, **kwargs):
            factory_calls.append((args, kwargs))
            raise AssertionError("无 runtime 的 read 不得构造 runtime")

        SqliteSessionStore.acquire_writer = _spy_acquire
        try:
            service = HarnessService(work, runtime_factory=_forbid_runtime)
            main_ref = SessionRef(work, "ses-main", 0)
            child_ref = SessionRef(work, "ses-child", 0)
            for ref in (main_ref, child_ref):
                handle = service.session.read(ref)
                assert isinstance(handle, SessionReadHandle)
                assert handle.live is False
                assert handle.runtime_attached is False
                assert handle.session_ref.session_id == ref.session_id
                state = service.session.state(handle)
                assert state.runtime is None
                assert service.event.snapshot(handle).session_ref.session_id == (
                    ref.session_id)
                assert service.event.since(handle, 0, limit=50).items
                assert service.session.show(handle, limit=20).items
            child_handle = service.session.read(child_ref)
            child_state = service.session.state(child_handle)
            assert child_state.info.agent_kind == "subagent"
            assert service.session.get(child_ref).checkpoint.get(
                "parent") == "ses-main"
            _assert_error(
                lambda: service.turn.status(child_handle),
                "read_only_live_unavailable")
            _assert_error(
                lambda: service.cost.report(child_handle),
                "read_only_live_unavailable")
            assert factory_calls == []
            assert acquire_calls == []
            assert service._host.list_sessions() == []
        finally:
            SqliteSessionStore.acquire_writer = orig_acquire

        # 子代理 runtime 在 Host 注册后可 live observer；未注册仍 durable。
        counter = [0]
        service2 = HarnessService(
            work, runtime_factory=_fake_factory(counter))
        child_writer = service2.session.open(child_ref, owner_id="child-writer")
        assert counter[0] == 1
        live_child = service2.session.read(child_ref)
        assert live_child.live is True and live_child.runtime_attached is True
        assert counter[0] == 1
        assert service2.session.state(live_child).runtime is not None
        assert service2.session.state(live_child).info.agent_kind == "subagent"
        assert service2.event.snapshot(live_child).session_ref.session_id == (
            "ses-child")
        assert service2.turn.status(live_child).pending.page.depth == 1
        service2.session.close(live_child)
        assert service2._host.get(child_writer.session_ref) is not None
        service2.session.close(child_writer)
        after_close = service2.session.read(child_ref)
        assert after_close.live is False
        assert after_close.runtime_attached is False

        # File 后端：无 runtime durable 合同不变；Host 已注册 runtime 时 live。
        file_work = _work("harness_live_file_")
        file_sessions = sessions_dir(file_work)
        file_store = FileSessionStore(file_sessions)
        try:
            write_event_session(
                file_store, "ses-file", "SYS",
                [{"role": "user", "content": "file-live"}], checkpoint={})
        finally:
            file_store.close()
        orig_make_store = workspace_module.make_session_store
        workspace_module.make_session_store = (
            lambda path: FileSessionStore(path))
        try:
            file_service = HarnessService(
                file_work, runtime_factory=_forbid_runtime)
            file_ref = SessionRef(file_work, "ses-file", 0)
            file_durable = file_service.session.read(file_ref)
            assert file_durable.live is False
            assert file_service.session.state(
                file_durable).runtime is None
            assert file_service.event.snapshot(
                file_durable).state["transcript"]
            assert not (Path(file_sessions) / ".locks").exists()
            assert not (Path(file_sessions) / "ses-file" / "session.db").exists()

            file_counter = [0]
            file_live_service = HarnessService(
                file_work, runtime_factory=_fake_factory(file_counter))
            file_writer = file_live_service.session.open(
                file_ref, owner_id="file-writer")
            assert file_counter[0] == 1
            file_live = file_live_service.session.read(file_ref)
            assert file_live.live is True
            assert file_live.runtime_attached is True
            assert file_live_service.session.state(file_live).runtime is not None
            assert file_counter[0] == 1
            file_live_service.session.close(file_live)
            assert file_live_service._host.get(
                file_writer.session_ref) is not None
            file_live_service.session.close(file_writer)
            assert not (Path(file_sessions) / ".locks").exists()
            assert not (Path(file_sessions) / "ses-file" / "session.db").exists()
        finally:
            workspace_module.make_session_store = orig_make_store
    print("✅ 无 runtime durable(live=False/零 runtime/lease)；子代理 child "
          "Host 注册可 live 否则 durable；File 边界不变")


def test_live_observer_forged_and_error_paths():
    """OUT-000729：伪造 live 句柄/过期 generation/未支持方法 fail-visible。"""
    with scoped_user_config(prefix="harness_live_err_home_"):
        work = _work("harness_live_err_")
        _seed(work, "ses-live-err")
        counter = [0]
        service = HarnessService(
            work, runtime_factory=_fake_factory(counter))
        ref = SessionRef(work, "ses-live-err", 0)
        writer = service.session.open(ref, owner_id="err-writer")
        assert counter[0] == 1
        runtime = service._runtime(writer)
        live = service.session.read(ref)
        assert live.live and live.runtime_attached

        forged = SessionReadHandle(
            live.session_ref, mode="read_only",
            live=True, runtime_attached=True)
        assert id(forged) != id(live)
        partial = SessionReadHandle(
            live.session_ref, mode="read_only",
            live=False, runtime_attached=True)
        partial_exc = _assert_error(
            lambda: service.session.state(partial),
            "read_only_live_unavailable")
        assert partial_exc.details == {
            "method": "session.state", "live": False,
            "runtime_attached": True}
        forged_ops = [
            lambda: service.session.state(forged),
            lambda: service.event.snapshot(forged),
            lambda: service.event.history(forged),
            lambda: service.event.since(forged, 0),
            lambda: service.event.detail(forged, event_id="x"),
            lambda: service.session.show(forged),
            lambda: service.turn.status(forged),
            lambda: service.queue.list(forged),
            lambda: service.approval.list(forged),
            lambda: service.cost.report(forged),
            lambda: service.input.storage(forged),
            lambda: service.event.targets(forged),
            lambda: service.event.stream(forged, 0),
        ]
        for fn in forged_ops:
            _assert_error(fn, "read_only_live_unavailable")
        _assert_error(
            lambda: service.session.close(forged),
            "read_only_live_unavailable")
        assert runtime.get_attachment(
            writer.attachment.attachment_id) is not None
        assert service._host.get(writer.session_ref) is runtime
        assert service.turn.status(live).pending.page.depth == 1

        # 旧/错误 generation：fail-visible，不 attach observer。
        before = set(runtime._attachments)
        stale_ref = SessionRef(
            work, "ses-live-err",
            max(1, int(writer.session_ref.generation or 1) - 1))
        if stale_ref.generation:
            _assert_error(
                lambda: service.session.read(stale_ref),
                "stale_generation")
            assert set(runtime._attachments) == before

        _assert_error(
            lambda: service.session.get(live), "read_only_unsupported")
        _assert_error(
            lambda: service.session.read(live), "invalid_argument")
        _assert_error(
            lambda: service.attachment.list(live), "unsupported_capability")
        _assert_error(
            lambda: service.session.open(live), "read_only")
        _assert_error(
            lambda: service.session.resume(live), "read_only")

        # 关闭 live 后 observer attachment 移除；writer 仍可关闭。
        service.session.close(live)
        assert runtime.get_attachment(writer.attachment.attachment_id) is not None
        service.session.close(writer)
        assert service._host.list_sessions() == []

        # 已创建（pending）runtime 同样已在 Host 注册时可直接 live observer。
        pending = service.session.create(work, owner_id="pending-writer")
        pending_live = service.session.read(pending.session_ref)
        assert pending_live.live is True
        assert pending_live.runtime_attached is True
        assert service.turn.status(pending_live).pending.page.depth == 1
        service.session.close(pending_live)
        assert service._host.get(pending.session_ref) is not None
        service.session.close(pending)
        assert service._host.list_sessions() == []
    print("✅ 伪造 live/过期 generation/未支持方法 fail-visible；writer 不受影响")


def test_durable_readonly_cross_process_polling_reconnect_and_failures():
    """OUT-000730 L3：跨进程 WAL 轮询/cursor/中断重连/payload/错误/崩溃/性能。"""
    writer_script = r"""
import json, os, sqlite3, sys
from pathlib import Path
from deeparche.orch.sqlite_session import SqliteSessionStore

sessions_path, sid = sys.argv[1:3]
store = SqliteSessionStore(Path(sessions_path))
lease = store.acquire_writer(sid, "harness-poll-owner")
journal = store.open_journal(sid, lease=lease)
db_path = Path(sessions_path) / sid / "session.db"
conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
conn.execute("PRAGMA busy_timeout = 5000")
conn.execute("PRAGMA cache_size = 10")


def _insert(event_id, text):
    row = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 FROM events").fetchone()
    seq = int(row[0])
    payload = {"turn": {"role": "user", "parts": [
        {"type": "text", "text": text}]}}
    conn.execute(
        "INSERT INTO events(seq, event_id, kind, payload_json, created_at, "
        "turn_id) VALUES(?,?,?,?,?,?)",
        (seq, event_id, "turn", json.dumps(payload, ensure_ascii=False),
         "2026-12-16T00:00:00Z", ""))
    return seq


print(json.dumps({"pid": os.getpid(),
                  "latest_seq": int(journal.latest_seq() or 0)}),
      flush=True)
for line in sys.stdin:
    parts = line.strip().split()
    if not parts:
        continue
    cmd = parts[0]
    if cmd == "append":
        conn.execute("BEGIN IMMEDIATE")
        seq = _insert(parts[1], parts[2])
        conn.execute("COMMIT")
        print(json.dumps({"event_id": parts[1], "seq": seq}), flush=True)
    elif cmd == "append_big":
        conn.execute("BEGIN IMMEDIATE")
        seq = _insert(parts[1], "B" * 20000)
        conn.execute("COMMIT")
        print(json.dumps({"event_id": parts[1], "seq": seq}), flush=True)
    elif cmd == "begin_uncommitted":
        conn.execute("BEGIN IMMEDIATE")
        seq = _insert(parts[1], parts[2])
        print(json.dumps({"event_id": parts[1], "seq": seq}), flush=True)
    elif cmd == "begin_uncommitted_big":
        conn.execute("BEGIN IMMEDIATE")
        seq = _insert(parts[1], "X" * 200000)
        print(json.dumps({"event_id": parts[1], "seq": seq}), flush=True)
    elif cmd == "commit":
        conn.execute("COMMIT")
        print("committed", flush=True)
    elif cmd == "exit":
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
        journal.close()
        store.release_writer(sid, "harness-poll-owner")
        print("done", flush=True)
        break
"""
    import hashlib

    from deeparche.orch.sqlite_session import (
        SqliteEventJournal,
        SqliteSessionStore,
    )

    with scoped_user_config(prefix="harness_xpoll_home_"):
        work = _work("harness_xpoll_")
        sid = "ses-poll"
        seed_messages = []
        for i in range(60):
            seed_messages.append({"role": "user", "content": f"seed-q{i}"})
            seed_messages.append(
                {"role": "assistant", "content": f"seed-a{i}"})
        store = make_session_store(sessions_dir(work))
        try:
            write_event_session(
                store, sid, "SYS", seed_messages, checkpoint={})
        finally:
            store.close()
        session_dir = Path(sessions_dir(work)) / sid
        meta_path = session_dir / "session.meta.json"
        locks_dir = Path(sessions_dir(work)) / ".locks"

        env = dict(os.environ)
        env["PYTHONPATH"] = str(code_dir)
        env["PYTHONUTF8"] = "1"
        env["DACH_ALLOW_NEWER_PY"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [sys.executable, "-c", writer_script,
             str(sessions_dir(work)), sid],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env,
            creationflags=NO_WINDOW_FLAGS)

        def _send(cmd: str):
            proc.stdin.write(cmd + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline().strip()
            assert line, proc.stderr.read()
            if line in ("committed", "done"):
                return line
            return json.loads(line)

        try:
            ready_line = proc.stdout.readline().strip()
            assert ready_line, proc.stderr.read()
            ready = json.loads(ready_line)
            assert proc.poll() is None
            assert ready["latest_seq"] > 0
            meta_path.unlink()

            def _hashes() -> dict[str, str]:
                out = {}
                for name in ("session.db", "session.db-wal",
                             "session.meta.json"):
                    path = session_dir / name
                    if path.is_file():
                        out[name] = hashlib.sha256(
                            path.read_bytes()).hexdigest()
                return out

            def _lock_snapshot() -> dict[str, tuple[int, int]]:
                if not locks_dir.exists():
                    return {}
                out = {}
                for path in sorted(locks_dir.rglob("*")):
                    if path.is_file():
                        stat = path.stat()
                        out[str(path.relative_to(locks_dir)).replace(
                            os.sep, "/")] = (int(stat.st_size),
                                             int(stat.st_mtime_ns))
                return out

            before_hashes = _hashes()
            lock_before = _lock_snapshot()
            runtime_calls: list = []

            def _forbid_runtime(*args, **kwargs):
                runtime_calls.append((args, kwargs))
                raise AssertionError("只读轮询不得构造 runtime")

            service = HarnessService(work, runtime_factory=_forbid_runtime)
            ref = SessionRef(work, sid, 0)
            acquire_calls: list = []
            open_modes: list[tuple[bool, bool]] = []
            orig_acquire = SqliteSessionStore.acquire_writer
            orig_open = SqliteSessionStore.open_journal

            def _forbid_acquire(self, *args, **kwargs):
                acquire_calls.append((args, kwargs))
                raise AssertionError("reader 不得 acquire writer lease")

            def _trace_open(self, session_id, *, read_only=False, lease=None):
                open_modes.append((bool(read_only), lease is None))
                if not read_only or lease is not None:
                    raise AssertionError(
                        "reader 必须以 read_only=True/无 lease 打开 journal")
                return orig_open(
                    self, session_id, read_only=read_only, lease=lease)

            SqliteSessionStore.acquire_writer = _forbid_acquire
            SqliteSessionStore.open_journal = _trace_open
            try:
                handle = service.session.read(ref)
                assert handle.live is False
                assert handle.runtime_attached is False
                state = service.session.state(handle)
                assert state.runtime is None
                assert state.latest_seq == ready["latest_seq"]
                first = service.event.since(handle, 0, limit=500)
                assert isinstance(first, PageResult)
                assert isinstance(first.page, EventPageMeta)
                assert first.page.kind == "event"
                assert first.page.has_more is False
                assert first.page.next_cursor is None
                assert first.page.truncated is False
                assert first.page.snapshot_required is False
                cursor = first.items[-1].seq
                assert cursor == ready["latest_seq"]
                assert len(first.items) >= 120
                assert service.event.since(handle, cursor).items == ()
                assert not meta_path.exists()
                assert _hashes() == before_hashes
                assert _lock_snapshot() == lock_before

                # 未提交边界：reader 只看到 committed；不阻塞；不写盘。
                started = time.monotonic()
                pending = _send(
                    "begin_uncommitted evt-uncommitted UNCOMMITTED")
                assert isinstance(pending, dict)
                uncommitted_hashes = _hashes()
                assert service.event.since(handle, cursor).items == ()
                snapshot = service.event.snapshot(handle)
                shown = service.session.show(handle, limit=20)
                snap_rows = [
                    row for unit in snapshot.state["transcript"].items
                    for row in unit.records]
                assert "UNCOMMITTED" not in json.dumps(
                    snap_rows, ensure_ascii=False)
                assert "evt-uncommitted" not in {
                    row.get("event_id")
                    for unit in shown.items for row in unit.records}
                _assert_error(
                    lambda: service.event.detail(
                        handle, event_id="evt-uncommitted"),
                    "event_not_found")
                assert service.session.state(handle).latest_seq == (
                    ready["latest_seq"])
                assert time.monotonic() - started < 5.0
                assert _hashes() == uncommitted_hashes
                assert _lock_snapshot() == lock_before
                assert proc.poll() is None

                assert _send("commit") == "committed"
                delta = service.event.since(handle, cursor, limit=10)
                assert [ev.event_id for ev in delta.items] == [
                    "evt-uncommitted"]
                cursor = delta.items[-1].seq
                assert cursor == pending["seq"]
                detail = service.event.detail(
                    handle, event_id="evt-uncommitted")
                assert detail.seq == pending["seq"]
                assert detail.payload["turn"]["parts"][0]["text"] == (
                    "UNCOMMITTED")
                assert service.event.since(handle, cursor).items == ()
                assert service.session.state(handle).latest_seq == cursor
                assert not meta_path.exists()
                assert _lock_snapshot() == lock_before

                # 多次提交 + 小页轮询：无重复/无漏项；cursor 单调前进。
                loop_ids = ["evt-loop-1", "evt-loop-2", "evt-loop-3"]
                for event_id in loop_ids[:2]:
                    _send(f"append {event_id} {event_id}-text")
                seen: list[str] = []
                pages = 0
                while True:
                    batch = service.event.since(handle, cursor, limit=1)
                    seen.extend(ev.event_id for ev in batch.items)
                    if batch.items:
                        cursor = int(batch.items[-1].seq)
                    pages += 1
                    if not batch.page.has_more:
                        break
                assert pages == 2, pages
                assert seen == loop_ids[:2]
                assert service.event.since(handle, cursor).items == ()
                _send(f"append {loop_ids[2]} loop-3-text")
                last_delta = service.event.since(handle, cursor, limit=10)
                assert [ev.event_id for ev in last_delta.items] == [
                    loop_ids[2]]
                cursor = last_delta.items[-1].seq
                assert not meta_path.exists()

                # 跨进程 payload 边界：snapshot/show 完整；since/detail 完整。
                _send("append_big evt-big")
                big_delta = service.event.since(handle, cursor, limit=10)
                assert [ev.event_id for ev in big_delta.items] == ["evt-big"]
                cursor = big_delta.items[-1].seq
                big_text = big_delta.items[0].payload["turn"]["parts"][0][
                    "text"]
                assert big_text == "B" * 20000
                big_detail = service.event.detail(handle, event_id="evt-big")
                assert big_detail.payload["turn"]["parts"][0]["text"] == (
                    big_text)
                big_snap = service.event.snapshot(handle)
                big_shown = service.session.show(handle, limit=10)
                records = [
                    row for unit in big_snap.state["transcript"].items
                    for row in unit.records
                    if row.get("event_id") == "evt-big"]
                assert len(records) == 1
                assert "truncated" not in records[0]
                assert records[0]["payload"]["turn"]["parts"][0][
                    "text"] == big_text
                shown_big = [
                    row for unit in big_shown.items for row in unit.records
                    if row.get("event_id") == "evt-big"]
                assert len(shown_big) == 1
                assert shown_big[0]["payload"]["turn"]["parts"][0][
                    "text"] == big_text
                assert not meta_path.exists()
                assert _lock_snapshot() == lock_before

                # 并发轮询性能 + writer 不被阻塞（独立线程持续 state/show/since）。
                poll_timings: dict[str, list[float]] = {
                    "state": [], "show": [], "since": []}
                poll_errors: list[BaseException] = []
                stop_poll = threading.Event()

                def _reader_poll_loop() -> None:
                    try:
                        while not stop_poll.is_set():
                            for label, call in (
                                ("state",
                                 lambda: service.session.state(handle)),
                                ("show",
                                 lambda: service.session.show(handle, limit=20)),
                                ("since",
                                 lambda: service.event.since(
                                     handle, cursor, limit=100)),
                            ):
                                t0 = time.perf_counter()
                                call()
                                poll_timings[label].append(
                                    time.perf_counter() - t0)
                            time.sleep(0.002)
                    except BaseException as exc:  # noqa: BLE001
                        poll_errors.append(exc)

                poller = threading.Thread(target=_reader_poll_loop)
                poller.start()
                commit_times: list[float] = []
                try:
                    for i in range(10):
                        t0 = time.perf_counter()
                        _send(f"append evt-perf-{i} perf-{i}")
                        commit_times.append(time.perf_counter() - t0)
                        time.sleep(0.03)
                finally:
                    stop_poll.set()
                    poller.join(timeout=20.0)
                assert not poller.is_alive()
                assert not poll_errors, poll_errors
                assert proc.poll() is None
                assert all(len(v) > 0 for v in poll_timings.values())
                perf_delta = service.event.since(handle, cursor, limit=100)
                assert [ev.event_id for ev in perf_delta.items] == [
                    f"evt-perf-{i}" for i in range(10)]
                cursor = perf_delta.items[-1].seq

                def _stats(values: list[float]) -> tuple[float, float, float]:
                    ordered = sorted(values)
                    median = ordered[len(ordered) // 2]
                    p95 = ordered[min(len(ordered) - 1,
                                      int(len(ordered) * 0.95))]
                    return median, p95, ordered[-1]

                for label, values in poll_timings.items():
                    median, p95, worst = _stats(values)
                    assert p95 < 2.0, (label, median, p95, worst, len(values))
                    assert worst < 5.0, (label, median, p95, worst, len(values))
                assert max(commit_times) < 5.0, commit_times
                perf_summary = {
                    label: tuple(round(v * 1000.0, 3)
                                 for v in _stats(values))
                    for label, values in poll_timings.items()}
                print(f"   跨进程只读轮询耗时 ms (median/p95/max)="
                      f"{perf_summary}; writer commit max ms="
                      f"{round(max(commit_times) * 1000.0, 3)}; "
                      f"polls={sum(len(v) for v in poll_timings.values())}")

                # reader 单次中断：fail-visible session_corrupt；重试/重连成功。
                flaky_state = {"failed": False}
                orig_page_after = SqliteEventJournal.page_after

                def _flaky_page_after(self, seq, limit):
                    if not flaky_state["failed"]:
                        flaky_state["failed"] = True
                        raise RuntimeError("simulated reader interruption")
                    return orig_page_after(self, seq, limit)

                SqliteEventJournal.page_after = _flaky_page_after
                try:
                    _assert_error(
                        lambda: service.event.since(
                            handle, cursor, limit=10),
                        "session_corrupt")
                finally:
                    SqliteEventJournal.page_after = orig_page_after
                assert flaky_state["failed"] is True
                assert service.event.since(
                    handle, cursor, limit=10).items == ()
                assert proc.poll() is None
                assert _lock_snapshot() == lock_before

                # 重连：新 HarnessService + 新 read handle；旧 cursor 续接无重漏。
                saved_cursor = cursor
                _send("append evt-reconnect RECONNECTED")
                service2 = HarnessService(
                    work, runtime_factory=_forbid_runtime)
                handle2 = service2.session.read(ref)
                assert handle2.live is False
                assert handle2.runtime_attached is False
                reconnect_state = service2.session.state(handle2)
                assert reconnect_state.latest_seq == saved_cursor + 1
                resumed = service2.event.since(
                    handle2, saved_cursor, limit=10)
                assert [ev.event_id for ev in resumed.items] == [
                    "evt-reconnect"]
                resumed_cursor = resumed.items[-1].seq
                assert resumed_cursor == saved_cursor + 1
                assert service2.event.detail(
                    handle2, event_id="evt-reconnect").payload["turn"][
                        "parts"][0]["text"] == "RECONNECTED"
                assert service2.session.show(handle2, limit=10).items
                assert service.event.since(
                    handle, resumed_cursor, limit=10).items == ()
                assert not meta_path.exists()
                assert _lock_snapshot() == lock_before
                assert service._host.list_sessions() == []
                assert service2._host.list_sessions() == []
                assert runtime_calls == []
                assert acquire_calls == []
                assert open_modes
                assert all(read_only and no_lease
                           for read_only, no_lease in open_modes)

                # writer 崩溃（未提交大事务已落 WAL）：reader 连续可读且只读 committed。
                crash_pending = _send(
                    "begin_uncommitted_big evt-crash-crashed")
                assert isinstance(crash_pending, dict)
                proc.kill()
                proc.wait(timeout=20)
                assert proc.returncode != 0
                after_crash = service2.session.state(handle2)
                assert after_crash.runtime is None
                assert after_crash.latest_seq == resumed_cursor
                crash_delta = service2.event.since(
                    handle2, resumed_cursor, limit=500)
                assert crash_delta.items == ()
                _assert_error(
                    lambda: service2.event.detail(
                        handle2, event_id="evt-crash-crashed"),
                    "event_not_found")
                assert service2.event.since(
                    handle2, 0, limit=500).items[-1].seq == resumed_cursor
                assert service2.session.show(handle2, limit=10).items
                assert not meta_path.exists()
                crashed_handle = service2.session.read(ref)
                assert crashed_handle.live is False
                assert service2.session.state(
                    crashed_handle).latest_seq == resumed_cursor
                assert runtime_calls == []
                assert service._host.list_sessions() == []
                assert service2._host.list_sessions() == []
            finally:
                SqliteSessionStore.acquire_writer = orig_acquire
                SqliteSessionStore.open_journal = orig_open
        finally:
            if proc.poll() is None:
                try:
                    _send("exit")
                    proc.wait(timeout=10)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=10)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
    print("✅ 跨进程只读轮询/中断重连/cursor/payload/错误/崩溃边界 + 性能证据")


def test_durable_readonly_parent_child_writer_lease_isolation():
    """OUT-000730 L3：子代理 parent/child 只读不扰动各自 writer/lease。"""
    writer_script = r"""
import json, sys
from pathlib import Path
from deeparche.orch.sqlite_session import SqliteSessionStore

sessions_path, parent_sid, child_sid = sys.argv[1:4]
store = SqliteSessionStore(Path(sessions_path))
leases = {sid: store.acquire_writer(sid, "harness-parent-owner")
          for sid in (parent_sid, child_sid)}
journals = {sid: store.open_journal(sid, lease=leases[sid])
            for sid in (parent_sid, child_sid)}


def _append(sid, event_id, text):
    journal = journals[sid]
    seq = int(journal.latest_seq() or 0) + 1
    journal.append({
        "event_id": event_id, "seq": seq, "kind": "turn",
        "payload": {"turn": {"role": "user", "parts": [
            {"type": "text", "text": text}]}},
        "ts": "2026-12-16T00:00:00Z",
    })
    return seq


print(json.dumps({
    "parent_seq": int(journals[parent_sid].latest_seq() or 0),
    "child_seq": int(journals[child_sid].latest_seq() or 0),
}), flush=True)
for line in sys.stdin:
    parts = line.strip().split()
    if not parts:
        continue
    if parts[0] == "append":
        sid, event_id, text = parts[1], parts[2], parts[3]
        seq = _append(sid, event_id, text)
        print(json.dumps({
            "sid": sid, "event_id": event_id, "seq": seq}), flush=True)
    elif parts[0] == "exit":
        for journal in journals.values():
            journal.close()
        for sid in leases:
            store.release_writer(sid, "harness-parent-owner")
        print("done", flush=True)
        break
"""
    import hashlib

    from deeparche.orch.sqlite_session import SqliteSessionStore
    from deeparche.product.orch import assembly as assembly_mod

    with scoped_user_config(prefix="harness_xparent_home_"):
        work = _work("harness_xparent_")
        parent_sid = "ses-parent-ro"
        child_sid = "ses-child-ro"
        store = make_session_store(sessions_dir(work))
        try:
            write_event_session(
                store, parent_sid, "SYS",
                [{"role": "user", "content": "parent-seed"}],
                checkpoint={"agent": "code"})
            write_event_session(
                store, child_sid, "SYS",
                [{"role": "user", "content": "child-seed"}],
                checkpoint={
                    "agent": "builder",
                    "agent_type": "subagent",
                    "parent": parent_sid,
                    "root": parent_sid,
                    "lineage": [parent_sid],
                })
        finally:
            store.close()
        locks_dir = Path(sessions_dir(work)) / ".locks"

        env = dict(os.environ)
        env["PYTHONPATH"] = str(code_dir)
        env["PYTHONUTF8"] = "1"
        env["DACH_ALLOW_NEWER_PY"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [sys.executable, "-c", writer_script,
             str(sessions_dir(work)), parent_sid, child_sid],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env,
            creationflags=NO_WINDOW_FLAGS)

        def _send(cmd: str):
            proc.stdin.write(cmd + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline().strip()
            assert line, proc.stderr.read()
            return line if line == "done" else json.loads(line)

        try:
            ready_line = proc.stdout.readline().strip()
            assert ready_line, proc.stderr.read()
            ready = json.loads(ready_line)
            assert ready["parent_seq"] > 0 and ready["child_seq"] > 0
            assert proc.poll() is None

            def _lock_snapshot() -> dict[str, tuple[int, int]]:
                if not locks_dir.exists():
                    return {}
                out = {}
                for path in sorted(locks_dir.rglob("*")):
                    if path.is_file():
                        stat = path.stat()
                        out[str(path.relative_to(locks_dir)).replace(
                            os.sep, "/")] = (int(stat.st_size),
                                             int(stat.st_mtime_ns))
                return out

            lock_before = _lock_snapshot()
            assert any("ses-parent-ro" in key for key in lock_before)
            assert any("ses-child-ro" in key for key in lock_before)
            runtime_calls: list = []

            def _forbid_runtime(*args, **kwargs):
                runtime_calls.append((args, kwargs))
                raise AssertionError("子代理只读不得构造 runtime")

            service = HarnessService(work, runtime_factory=_forbid_runtime)
            acquire_calls: list = []
            open_modes: list[tuple[bool, bool]] = []
            orig_acquire = SqliteSessionStore.acquire_writer
            orig_open = SqliteSessionStore.open_journal

            def _forbid_acquire(self, *args, **kwargs):
                acquire_calls.append((args, kwargs))
                raise AssertionError("reader 不得 acquire writer lease")

            def _trace_open(self, session_id, *, read_only=False, lease=None):
                open_modes.append((bool(read_only), lease is None))
                if not read_only or lease is not None:
                    raise AssertionError(
                        "reader 必须以 read_only=True/无 lease 打开 journal")
                return orig_open(
                    self, session_id, read_only=read_only, lease=lease)

            orig_adapter = _providers_mod.build_adapter
            orig_assemble = assembly_mod.assemble_session
            adapter_calls = [0]
            assemble_calls = [0]

            def _adapter(**kwargs):
                adapter_calls[0] += 1
                return _FakeAdapter()

            def _assemble(*args, **kwargs):
                assemble_calls[0] += 1
                return orig_assemble(*args, **kwargs)

            _providers_mod.build_adapter = _adapter
            assembly_mod.assemble_session = _assemble
            SqliteSessionStore.acquire_writer = _forbid_acquire
            SqliteSessionStore.open_journal = _trace_open
            try:
                parent_ref = SessionRef(work, parent_sid, 0)
                child_ref = SessionRef(work, child_sid, 0)
                parent_handle = service.session.read(parent_ref)
                child_handle = service.session.read(child_ref)
                assert parent_handle.live is False
                assert child_handle.live is False
                assert parent_handle.runtime_attached is False
                assert child_handle.runtime_attached is False

                parent_state = service.session.state(parent_handle)
                child_state = service.session.state(child_handle)
                assert parent_state.runtime is None
                assert child_state.runtime is None
                assert child_state.info.agent_kind == "subagent"
                assert child_state.info.parent_session_id == parent_sid
                assert child_state.info.root_session_id == parent_sid
                assert child_state.info.depth == 1
                assert child_state.info.agent == "builder"
                assert parent_state.info.agent_kind == "primary"
                assert parent_state.info.parent_session_id == ""
                assert parent_state.latest_seq == ready["parent_seq"]
                assert child_state.latest_seq == ready["child_seq"]

                child_since = service.event.since(
                    child_handle, 0, limit=100)
                parent_since = service.event.since(
                    parent_handle, 0, limit=100)
                assert child_since.items
                assert all(ev.session_ref.session_id == child_sid
                           for ev in child_since.items)
                assert all(ev.session_ref.session_id == parent_sid
                           for ev in parent_since.items)
                child_ids = {ev.event_id for ev in child_since.items}
                parent_ids = {ev.event_id for ev in parent_since.items}
                assert "child-seed" not in parent_ids
                assert child_ids.isdisjoint(parent_ids)

                # 读取不触碰两个 writer 的 lease/lock 文件。
                assert _lock_snapshot() == lock_before
                assert service.session.show(
                    child_handle, limit=10).items
                assert service.event.snapshot(
                    parent_handle).state["transcript"]
                assert _lock_snapshot() == lock_before
                assert proc.poll() is None

                # parent/child writer 同时活跃并可继续写入；reader 互不串扰。
                parent_ack = _send(
                    f"append {parent_sid} evt-parent-new PARENT-NEW")
                child_ack = _send(
                    f"append {child_sid} evt-child-new CHILD-NEW")
                assert parent_ack["sid"] == parent_sid
                assert child_ack["sid"] == child_sid
                parent_delta = service.event.since(
                    parent_handle, parent_since.items[-1].seq, limit=10)
                child_delta = service.event.since(
                    child_handle, child_since.items[-1].seq, limit=10)
                assert [ev.event_id for ev in parent_delta.items] == [
                    "evt-parent-new"]
                assert [ev.event_id for ev in child_delta.items] == [
                    "evt-child-new"]
                assert service.session.state(
                    parent_handle).latest_seq == parent_ack["seq"]
                assert service.session.state(
                    child_handle).latest_seq == child_ack["seq"]
                child_snap_rows = [
                    row for unit in service.event.snapshot(
                        child_handle).state["transcript"].items
                    for row in unit.records]
                parent_snap_rows = [
                    row for unit in service.event.snapshot(
                        parent_handle).state["transcript"].items
                    for row in unit.records]
                assert "PARENT-NEW" not in json.dumps(child_snap_rows)
                assert "CHILD-NEW" not in json.dumps(parent_snap_rows)
                assert _lock_snapshot() == lock_before
                assert proc.poll() is None

                # 只读句柄关闭不释放 writer/lease；writer 仍可写入。
                _assert_error(
                    lambda: service.session.close(child_handle),
                    "read_only")
                assert _lock_snapshot() == lock_before
                assert proc.poll() is None
                child_ack2 = _send(
                    f"append {child_sid} evt-child-2 CHILD-2")
                child_delta2 = service.event.since(
                    child_handle, child_ack["seq"], limit=10)
                assert [ev.event_id for ev in child_delta2.items] == [
                    "evt-child-2"]
                assert service.session.state(
                    child_handle).latest_seq == child_ack2["seq"]
                assert service._host.list_sessions() == []
                assert runtime_calls == []
                assert acquire_calls == []
                assert adapter_calls[0] == 0
                assert assemble_calls[0] == 0
                assert open_modes
                assert all(read_only and no_lease
                           for read_only, no_lease in open_modes)
            finally:
                _providers_mod.build_adapter = orig_adapter
                assembly_mod.assemble_session = orig_assemble
                SqliteSessionStore.acquire_writer = orig_acquire
                SqliteSessionStore.open_journal = orig_open

            assert _send("exit") == "done"
            proc.wait(timeout=20)
            assert proc.returncode == 0, proc.stderr.read()
            # writer 退出后已发出的 parent/child read handle 仍稳定可读。
            assert service.session.state(
                parent_handle).latest_seq == parent_ack["seq"]
            assert service.session.state(
                child_handle).latest_seq == child_ack2["seq"]
            assert runtime_calls == []
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
    print("✅ 子代理 parent/child 只读：按 child id 读取；writer/lease 不受扰动")


def test_readonly_observer_no_writer_privilege_escalation():
    """OUT-000730：observer/read handle 不可升级为 writer；controller 转移 fail-closed。"""
    with scoped_user_config(prefix="harness_ro_escalate_home_"):
        work = _work("harness_ro_escalate_")
        sid = "ses-live-esc"
        _seed(work, sid)
        counter = [0]
        service = HarnessService(work, runtime_factory=_fake_factory(counter))
        ref = SessionRef(work, sid, 0)
        writer = service.session.open(ref, owner_id="esc-writer")
        runtime = service._runtime(writer)
        live = service.session.read(ref)
        assert live.live is True and live.runtime_attached is True
        observer_pid = next(
            pid for pid, att in runtime._attachments.items()
            if att.role == "observer")

        # read handle 不能发起 controller 转移/写操作。
        _assert_error(
            lambda: service.attachment.transfer_controller(
                live, writer.attachment.attachment_id),
            "read_only")

        # writer 把 controller 转移到原 observer attachment（保留旧 writer 为 observer）。
        promoted = service.attachment.transfer_controller(
            writer, observer_pid, keep_as_observer=True)
        assert promoted.attachment.attachment_id == observer_pid
        assert promoted.attachment.role == "controller"
        assert runtime.get_attachment(observer_pid).role == "controller"

        # live read handle 的底层 attachment 已非 observer ⇒ 所有读取 fail-closed。
        for fn in (
            lambda: service.session.state(live),
            lambda: service.event.snapshot(live),
            lambda: service.event.history(live),
            lambda: service.event.since(live, 0),
            lambda: service.turn.status(live),
            lambda: service.queue.list(live),
            lambda: service.cost.report(live),
        ):
            _assert_error(fn, "permission_denied")
        # mutation 仍先在只读句柄层统一 read_only（不触达 runtime/controller）。
        for fn in (
            lambda: service.queue.clear(live),
            lambda: service.session.save(live),
            lambda: service.turn.cancel(live),
            lambda: service.config.set(live, "k", "v"),
            lambda: service.workspace.use(work, handle=live),
        ):
            _assert_error(fn, "read_only")

        # close(live) 只丢弃该只读句柄登记；绝不 detach/promote controller。
        service.session.close(live)
        assert runtime.get_attachment(observer_pid) is not None
        assert runtime.get_attachment(observer_pid).role == "controller"
        assert service.turn.status(promoted).pending.page.depth == 1
        assert service.queue.create(
            promoted, "user_text", "ok").accepted
        # 已关闭 live 句柄 fail-visible。
        _assert_error(
            lambda: service.session.state(live),
            "read_only_live_unavailable")
        _assert_error(
            lambda: service.session.close(live),
            "read_only_live_unavailable")

        # 新的 read 得到独立 observer attachment，不接管 controller/writer lease。
        live2 = service.session.read(ref)
        assert live2 is not live
        assert live2.live is True and live2.runtime_attached is True
        assert service.session.state(live2).runtime is not None
        assert runtime.get_attachment(observer_pid).role == "controller"
        assert service._host.acquire_writer(
            promoted.session_ref, "esc-writer").lease_id == promoted.lease_id
        service.session.close(live2)
        assert runtime.get_attachment(observer_pid).role == "controller"
        service.session.close(promoted)
        assert service._host.list_sessions() == []
    print("✅ 只读 observer 句柄不可升级为 writer；controller 转移后 fail-closed")


def _assert_session_db_releasable(root: str, sid: str) -> None:
    """Windows 占用探测：session.db 可 rename（同目录回名）即未被占用。"""
    db = sessions_dir(root) / sid / "session.db"
    if not db.exists():
        return
    probe = db.with_name("session.db.release-probe")
    db.rename(probe)
    probe.rename(db)


def test_close_releases_writer_journal_for_delete():
    """R1：打开态 close/reload/rewrite 后 writer journal 释放，可删会话。

    只使用临时合成会话（scoped_user_config + scratch work dir）：
    - seed -> ProductRuntime(session_id) resume -> 切换 resume 第二个会话；
    - 旧 journal 关闭且 session.db 可 rename（Windows 占用证据）；
    - 工作区 reload 提交点关闭旧 journal；
    - close 幂等 -> HarnessService.session.delete 成功、目录无残留。
    """
    with scoped_user_config(prefix="harness_home_"):
        first = _work("harness_journal_delete_a_")
        second = _work("harness_journal_delete_b_")
        write_config(first, "deeparche.toml", _TOML, encoding="utf-8")
        write_config(second, "deeparche.toml", _TOML, encoding="utf-8")
        sid_a = _seed(first, "ses_journal_a")
        sid_b = _seed(first, "ses_journal_b")
        from deeparche.product.orch.workspaces import add_workspace
        add_workspace(second)
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche.product.api import ProductRuntime

            runtime = ProductRuntime(
                provider="fake", api_key="k", work_dir=first,
                session_id=sid_a, load_env=False, sandbox_mode="passthrough")
            journal_a = runtime.context.event_journal
            assert journal_a is not None and journal_a.session_id == sid_a

            # 会话切换：旧 journal 收口，新会话 journal 生效。
            runtime.resume(sid_b)
            journal_b = runtime.context.event_journal
            assert journal_b is not None and journal_b.session_id == sid_b
            assert journal_b is not journal_a
            assert getattr(journal_a, "_closed", False) is True
            _assert_session_db_releasable(first, sid_a)

            # 工作区 reload = 会话切换：旧装配 writer journal 在提交点收口。
            assert runtime.reload_workspace(second)["ok"] is True
            assert getattr(journal_b, "_closed", False) is True
            _assert_session_db_releasable(first, sid_b)

            runtime.close()
            runtime.close()                        # 重复 close 幂等
            journal_a.close()                      # 重复 close 幂等
            journal_b.close()

            # pending 新会话：首轮由平台 ensure 在装配 scope 之外挂载
            # writer journal——close 兜底收口后同样可删。
            pending = ProductRuntime(
                provider="fake", api_key="k", work_dir=first,
                load_env=False, sandbox_mode="passthrough")
            assert pending.context.event_journal is None
            pending.run("hello")
            pending_sid = pending.session_id
            pending_journal = pending.context.event_journal
            assert pending_journal is not None
            pending.close()
            assert getattr(pending_journal, "_closed", False) is True
            _assert_session_db_releasable(first, pending_sid)

            service = HarnessService(first)
            for sid in (sid_a, sid_b, pending_sid):
                deleted = service.session.delete(
                    SessionRef(first, sid, 0))
                assert deleted.deleted is True
                assert not (sessions_dir(first) / sid).exists(), \
                    f"删除后目录残留: {sid}"
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 打开态 close/reload：writer journal 释放；"
          "Windows session.db 可 rename/rmtree；session.delete 成功")


def test_delete_failure_visibility_busy_missing():
    """R2：delete 不静默吞 rmtree OSError；busy/missing 可诊断且不谎报。

    - 合成会话 open(writer journal)->close->delete 成功（回归）；
    - 占用仍打开（Windows）⇒ delete False + busy 告警 + 目录保留；
    - close 后 delete True + 目录消失；
    - 重复 delete ⇒ False + missing 告警（行为明确，不静默）。
    """
    with scoped_user_config(prefix="harness_delete_home_"):
        work = _work("harness_delete_visibility_")
        sid_ok = _seed(work, "ses_delete_ok")
        sid_busy = _seed(work, "ses_delete_busy")
        store = make_session_store(sessions_dir(work))
        journal_busy = None
        try:
            # open -> close -> delete 成功回归（writer journal 已释放）。
            journal_ok = store.open_journal(sid_ok)
            journal_ok.close()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                assert store.delete(sid_ok) is True
            assert not any("删除未完成" in str(w.message) for w in caught)
            assert not (sessions_dir(work) / sid_ok).exists()

            # 占用仍打开：delete 失败必须可见，且不得返回成功。
            journal_busy = store.open_journal(sid_busy)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                deleted = store.delete(sid_busy)
            if os.name == "nt":
                assert deleted is False, "占用时不得谎报删除成功"
                assert (sessions_dir(work) / sid_busy).exists(), \
                    "占用时目录应保留"
                text = " ".join(str(w.message) for w in caught)
                assert "busy" in text and sid_busy in text, text
                journal_busy.close()
                journal_busy = None
                assert store.delete(sid_busy) is True
                assert not (sessions_dir(work) / sid_busy).exists()
            else:
                # POSIX 允许删除打开中的文件；首次删除即完成，不得再
                # 断言第二次 delete 为 True（第二次必为 missing）。
                assert deleted is True
                assert not (sessions_dir(work) / sid_busy).exists()
                journal_busy.close()
                journal_busy = None

            # 不存在：行为明确（False + missing 告警），不静默。
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                assert store.delete(sid_busy) is False
            text = " ".join(str(w.message) for w in caught)
            assert "missing" in text and sid_busy in text, text
        finally:
            if journal_busy is not None:
                journal_busy.close()
            store.close()
    print("✅ delete 失败可见：busy/missing 告警 + 不谎报；"
          "open->close->delete 回归")


class _FinishGateQueue(_FakeQueue):
    """可控 finalize 阻塞：取消后 worker 仍停在 gate 直至显式释放。"""

    def __init__(self, runtime=None) -> None:
        super().__init__(runtime)
        self.started = threading.Event()
        self.finish_gate = threading.Event()

    def process_until(self, item_id, *, timeout=None, drain=False):
        self.processed.append((item_id, timeout, drain))
        runtime = self.runtime
        if runtime is not None and runtime.last_payload is not None:
            callback = runtime.last_payload.get("on_event")
            if callback is not None:
                for event in runtime.stream_events:
                    callback(event)
        self.started.set()
        if runtime is not None and runtime.stream_block:
            runtime.cancel_event.wait(5.0)
        self.finish_gate.wait(5.0)
        cancelled = bool(runtime is not None
                         and runtime.cancel_event.is_set())
        return SimpleNamespace(
            final_content="fake-cancelled" if cancelled else "fake-ok",
            reasoning_text="r", cancelled=cancelled,
            abort_reason=None, dropped=0)


class _FinishGateRuntime(_FakeRuntime):
    def __init__(self, ref, generation: int = 2) -> None:
        super().__init__(ref, generation)
        self.input_queue = _FinishGateQueue(self)


def test_fast_cancel_retiring_and_lifecycle_gate():
    """T3：快速取消 ack、retiring lease 保留、生命周期闸与 settle 后恢复。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_retire_")
        runtimes: list[_FinishGateRuntime] = []

        def _factory(ref: SessionRef, *, restore: bool = False):
            runtime = _FinishGateRuntime(ref, generation=2)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        _seed(work, "ses_retire")
        handle = service.session.open(
            SessionRef(work, "ses_retire", 0), owner_id="u-retire")
        runtime = runtimes[-1]
        stream = service.turn.stream(handle, "slow")
        assert stream.result is None
        t0 = time.perf_counter()
        stream.close()
        ack_ms = (time.perf_counter() - t0) * 1000.0
        assert ack_ms < 500.0, f"close 取消确认时延 {ack_ms:.1f}ms"
        assert runtime.cancelled == 1
        assert stream.cancelled is True
        assert stream.result is None
        status = service.turn.status(handle)
        assert status.driver == {
            "kind": "stream", "item_id": "in-1", "state": "retiring"}
        assert stream.retiring is True
        assert service.turn.wait_settled(handle, timeout=0.05) is False

        for label, fn in (
            ("stream", lambda: service.turn.stream(handle, "second")),
            ("run", lambda: service.turn.run(handle, "third")),
            ("drive", lambda: service.turn.drive(handle, "in-1")),
        ):
            exc = _assert_error(fn, "turn_busy")
            assert exc.details["state"] == "retiring", (label, exc.details)
            assert exc.details["reason"] == "retiring", (label, exc.details)
            assert exc.details["retiring"] is True, (label, exc.details)

        def _lifecycle_busy(method, fn):
            exc = _assert_error(fn, "turn_busy")
            assert exc.details.get("method") == method, exc.details
            assert exc.details["state"] == "retiring", exc.details
            assert exc.details["retiring"] is True, exc.details
            return exc

        _lifecycle_busy(
            "command.execute",
            lambda: service.command.execute(handle, "/run", emit=lambda *_a: None,
                                            confirm=lambda *_a: True,
                                            select=lambda *_a: None,
                                            render_history=lambda *_a: None))
        _lifecycle_busy("session.close", lambda: service.session.close(handle))
        _lifecycle_busy("session.fork", lambda: service.session.fork(handle))
        _lifecycle_busy(
            "session.revert_plan",
            lambda: service.session.revert_plan(
                handle, event_id="evt-1", scope="session"))
        _lifecycle_busy(
            "session.delete",
            lambda: service.session.delete(
                SessionRef(work, "ses_retire", 2)))
        _lifecycle_busy(
            "workspace.use",
            lambda: service.workspace.use(work, handle=handle))
        assert runtime.closed == 0, "retiring 期间不得提前关闭 runtime"

        runtime.input_queue.finish_gate.set()
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service.turn.status(handle).driver is None
        assert runtime.closed == 0
        assert stream.result is not None and stream.result.cancelled is True
        assert runtime.forked == [], "retiring 期间的 fork 不得产生副作用"
        assert runtime.reloaded == [], "retiring 期间的 workspace.use 不得生效"
        assert runtime.cancelled == 1
        out = service.command.execute(
            handle, "/run", emit=lambda *_a: None,
            confirm=lambda *_a: True, select=lambda *_a: None,
            render_history=lambda *_a: None)
        assert out.ok is True and out.request_run == "next-turn", out
        runtime.stream_events = [DisplayEvent(type=TYPE_TEXT, delta="ok")]
        s2 = service.turn.stream(handle, "after")
        events = list(s2)
        assert [ev.type for ev in events] == [TYPE_TEXT], events
        assert service.turn.status(handle).driver is None
        service.session.close(handle)
        assert runtime.closed == 1
    print("✅ T3 快速取消/retiring driver（第二 driver + 生命周期闸 fail-visible；"
          "settle 后恢复）")


def test_turn_run_cancel_is_sync_and_waits_finalize():
    """T3：turn.run 保持同步——取消快速传播但返回取消结果并等 finalize。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_run_retire_")
        runtimes: list[_FinishGateRuntime] = []

        def _factory(ref: SessionRef, *, restore: bool = False):
            runtime = _FinishGateRuntime(ref, generation=2)
            runtimes.append(runtime)
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        _seed(work, "ses_run_retire")
        handle = service.session.open(
            SessionRef(work, "ses_run_retire", 0), owner_id="u-run")
        runtime = runtimes[-1]
        box: dict = {}

        def _call():
            try:
                box["result"] = service.turn.run(handle, "sync")
            except BaseException as exc:               # noqa: BLE001
                box["error"] = exc

        thread = threading.Thread(target=_call, daemon=True)
        thread.start()
        assert runtime.input_queue.started.wait(5.0)
        t0 = time.perf_counter()
        service.turn.cancel(handle)
        cancel_ms = (time.perf_counter() - t0) * 1000.0
        assert cancel_ms < 500.0
        assert runtime.cancelled == 1
        assert service.turn.status(handle).driver["state"] == "retiring"
        assert service.turn.wait_settled(handle, timeout=0.05) is False
        assert thread.is_alive(), "run() 在 finalize 前不得返回"
        exc = _assert_error(lambda: service.session.close(handle), "turn_busy")
        assert exc.details["state"] == "retiring"
        runtime.input_queue.finish_gate.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert "error" not in box, box
        result = box["result"]
        assert result.cancelled is True, result
        assert service.turn.status(handle).driver is None
        service.session.close(handle)
    print("✅ T3 turn.run 同步取消（快速传播、等 finalize、返回取消结果）")


def test_harness_hanging_llm_fast_cancel():
    """T3：真实 Harness + 挂起伪 LLM：close ack <500ms、后台 finalize 取消结果。"""
    import time as _time
    from deeparche.core.types import StreamEvent as _SE

    class _HangLLM:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages, tools=None, capabilities=None):
            self.started.set()
            yield _SE(type="text", delta="partial")
            self.release.wait(timeout=10)
            yield _SE(type="done", content="late")

    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_hang_llm_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_hang_llm")
        llm = _HangLLM()
        from deeparche.product.api import ProductRuntime
        runtime = ProductRuntime(
            provider="fake", api_key="k", work_dir=work,
            session_id="ses_hang_llm", load_env=False,
            sandbox_mode="passthrough", llm=llm)
        service = HarnessService(
            work, runtime_factory=lambda ref, *, restore=False: runtime)
        handle = service.session.open(
            SessionRef(work, "ses_hang_llm", 0), owner_id="u-hang")
        stream = service.turn.stream(handle, "hang")
        first = next(stream)
        assert first is not None
        assert llm.started.wait(2.0)
        t0 = _time.perf_counter()
        stream.close()
        ack_ms = (_time.perf_counter() - t0) * 1000.0
        assert ack_ms < 500.0, f"stream.close ack {ack_ms:.1f}ms"
        assert stream.cancelled is True
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service.turn.status(handle).driver is None
        result = stream.result
        assert result is not None and result.cancelled is True
        assert result.final_content == "[已取消]", result.final_content
        ends = [ev for ev in runtime.context.events
                if ev.kind == "sys_turn_end"]
        assert ends and ends[-1].payload.get("status") == "cancelled", ends
        states = [ev.payload.get("status")
                  for ev in runtime.context.events
                  if ev.kind == "sys_session_state"]
        assert "completed" not in states, states
        assert not any("late" in str(turn)
                       for turn in runtime.context.turns), \
            "取消后不得持久化伪 completed 的 late 输出"
        llm.release.set()
        service.session.close(handle)
    print("✅ T3 真实 Harness 挂起 LLM 快速取消（ack<500ms；finalize 取消结果）")


def test_turn_drive_fast_cancel_retiring_and_settle():
    """T3：`_TurnDrive` 同样无界 join-free 快速取消、retiring 保留、settle 释放。"""
    with scoped_user_config(prefix="harness_home_"):
        work = _work("harness_drive_cancel_")
        write_config(work, "deeparche.toml",
                     _TOML.replace("tool_confirmation = false",
                                   "tool_confirmation = true"),
                     encoding="utf-8")
        _seed(work, "ses_drive_cancel")
        orig = _providers_mod.build_adapter

        class _ToolAdapter(_FakeAdapter):
            def chat_stream(self, messages, tools=None, capabilities=None,
                            format=None, **kwargs):
                yield {"type": "tool_call_done", "tool_call": {
                    "id": "tc-drive", "name": "shell_execute",
                    "arguments": '{"command": "echo drive-test"}'}}
                yield {"type": "done",
                       "usage": Usage(input_tokens=1, output_tokens=1)}

        _providers_mod.build_adapter = lambda **k: _ToolAdapter()
        os.environ["FAKE_KEY"] = "k"
        entered = threading.Event()
        release = threading.Event()
        try:
            from deeparche.product.api import ProductRuntime
            runtime = ProductRuntime(
                provider="fake", api_key="k", work_dir=work,
                session_id="ses_drive_cancel", load_env=False,
                sandbox_mode="passthrough")
            runtime.loop.safety_checker = \
                lambda name, resources: ("ask", "需审批")
            service = HarnessService(
                work, runtime_factory=lambda ref, *, restore=False: runtime)
            handle = service.session.open(
                SessionRef(work, "ses_drive_cancel", 0), owner_id="u-drive")

            def _blocking_approval(info):
                entered.set()
                release.wait(5.0)
                return "deny"

            created = service.queue.create(handle, "user_text", "drive-slow")
            assert created.accepted
            drive = service.turn.drive(
                handle, created.item_id, on_approval=_blocking_approval)
            first = next(drive.events)
            assert first is not None
            assert entered.wait(2.0)
            assert drive.result is None
            t0 = time.perf_counter()
            drive.close()
            ack_ms = (time.perf_counter() - t0) * 1000.0
            assert ack_ms < 500.0, f"drive.close ack {ack_ms:.1f}ms"
            assert drive.cancelled is True
            assert drive.retiring is True
            assert drive.result is None
            assert service.turn.status(handle).driver == {
                "kind": "drive", "item_id": created.item_id,
                "state": "retiring"}
            exc = _assert_error(
                lambda: service.turn.drive(handle, created.item_id), "turn_busy")
            assert exc.details.get("state") == "retiring"
            assert exc.details.get("retiring") is True
            release.set()
            assert service.turn.wait_settled(handle, timeout=5.0)
            assert service.turn.status(handle).driver is None
            res = drive.result
            assert res is not None and res.cancelled is True, res
            service.session.close(handle)
        finally:
            release.set()
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ T3 turn.drive 快速取消（_TurnDrive 无 join；retiring 保留；"
          "settle 后释放并返回取消结果）")


def test_live_feed_generic_ring_backpressure_close():
    """R1: generic LiveSessionFeed（seq/anchor/游标/ring/背压/close/独立）。"""
    from deeparche.orch.service.live_feed import (
        LIVE_FEED_RING_MAX_BYTES,
        LIVE_FEED_RING_MAX_EVENTS,
        LIVE_FEED_SUBSCRIBER_MAX_BYTES,
        LIVE_FEED_SUBSCRIBER_MAX_EVENTS,
        LiveFeedError,
        LiveSessionFeed,
    )

    assert LIVE_FEED_RING_MAX_EVENTS == 512
    assert LIVE_FEED_RING_MAX_BYTES == 2 * 1024 * 1024
    assert LIVE_FEED_SUBSCRIBER_MAX_EVENTS >= 1
    assert LIVE_FEED_SUBSCRIBER_MAX_BYTES >= 1

    def _expect_feed_error(fn, code):
        try:
            fn()
        except LiveFeedError as exc:
            assert exc.code == code, (exc.code, exc.details)
            return exc
        raise AssertionError(f"期望 LiveFeedError({code})，但未抛出")

    # 1) live_seq/durable anchor/include_ephemeral/replay
    feed = LiveSessionFeed("ses-generic", generation=5, ring_max_events=16)
    assert feed.session_id == "ses-generic" and feed.generation == 5
    sub = feed.subscribe(after_live_seq=0)
    for i in range(5):
        ev = feed.publish_ephemeral("text_delta", {"delta": f"d{i}"})
        assert ev.live_seq == i + 1 and ev.durable_anchor_seq == 0
    dur = feed.publish_durable(
        seq=10, kind="turn", payload={"turn": {"role": "assistant"}},
        event_id="evt-10", ts="t10")
    assert dur.live_seq == 6 and dur.event_seq == 10
    assert dur.event_id == "evt-10" and dur.ts == "t10"
    assert dur.ephemeral is False
    eph = feed.publish_ephemeral("reasoning_delta", {"delta": "r"})
    assert eph.live_seq == 7 and eph.durable_anchor_seq == 10
    stats = feed.stats()
    assert stats["latest_live_seq"] == 7
    assert stats["earliest_live_seq"] == 1
    assert stats["durable_anchor_seq"] == 10
    got = [sub.next_event() for _ in range(7)]
    assert [e.live_seq for e in got] == list(range(1, 8))
    assert got[5].ephemeral is False and got[5].event_seq == 10
    assert got[6].ephemeral is True and got[6].durable_anchor_seq == 10
    replay = feed.subscribe(after_live_seq=2)
    assert [replay.next_event().live_seq for _ in range(5)] == [
        3, 4, 5, 6, 7]
    dur_only = feed.subscribe(after_live_seq=0, include_ephemeral=False)
    first_dur = dur_only.next_event()
    assert first_dur.live_seq == 6 and first_dur.event_seq == 10
    feed.publish_durable(
        seq=11, kind="sys_turn_end", payload={"status": "completed"},
        event_id="evt-11", ts="t11")
    second_dur = dur_only.next_event()
    assert second_dur.live_seq == 8 and second_dur.event_seq == 11
    dur_only.close()
    replay.close()
    sub.close()
    assert feed.stats()["subscriber_count"] == 0
    feed.close("closed")

    # 2) 游标过期 / 未来游标 / 尾部追赶
    feed2 = LiveSessionFeed("ses-cursor", generation=2, ring_max_events=4)
    for i in range(6):
        feed2.publish_ephemeral("text_delta", {"delta": str(i)})
    assert feed2.earliest_live_seq == 3 and feed2.latest_live_seq == 6
    exc = _expect_feed_error(
        lambda: feed2.subscribe(after_live_seq=0), "resync_required")
    assert exc.details["reason"] == "cursor_expired"
    assert exc.details["after_live_seq"] == 0
    assert exc.details["earliest_live_seq"] == 3
    assert exc.details["latest_live_seq"] == 6
    assert exc.details["live_seq"] == 6
    assert exc.details["generation"] == 2
    assert exc.details["session_id"] == "ses-cursor"
    assert exc.details["resync_required"] is True
    exc = _expect_feed_error(
        lambda: feed2.subscribe(after_live_seq=1), "resync_required")
    assert exc.details["reason"] == "cursor_expired"
    replay2 = feed2.subscribe(after_live_seq=2)
    assert [replay2.next_event().live_seq for _ in range(4)] == [
        3, 4, 5, 6]
    tail = feed2.subscribe(after_live_seq=6)
    feed2.publish_ephemeral("text_delta", {"delta": "tail"})
    assert tail.next_event().live_seq == 7
    exc = _expect_feed_error(
        lambda: feed2.subscribe(after_live_seq=8), "resync_required")
    assert exc.details["reason"] == "cursor_gap"
    assert exc.details["after_live_seq"] == 8
    assert feed2.latest_live_seq == 7
    replay2.close()
    tail.close()
    feed2.close("closed")

    # 3) ring 字节预算（超大事件不入 ring ⇒ 旧游标需 resync）
    feed3 = LiveSessionFeed(
        "ses-bytes", generation=1, ring_max_events=32, ring_max_bytes=200)
    feed3.publish_ephemeral("text_delta", {"delta": "x" * 400})
    assert feed3.stats()["ring_count"] == 0
    assert feed3.earliest_live_seq == 2 and feed3.latest_live_seq == 1
    exc = _expect_feed_error(
        lambda: feed3.subscribe(after_live_seq=0), "resync_required")
    assert exc.details["reason"] == "cursor_expired"
    tail3 = feed3.subscribe(after_live_seq=1)
    feed3.publish_ephemeral("text_delta", {"delta": "ok"})
    assert tail3.next_event().live_seq == 2
    tail3.close()
    feed3.close("closed")

    # 4) 慢订阅背压：发布者永不等待；慢订阅标记 lagged/resync_required
    feed4 = LiveSessionFeed(
        "ses-bp", generation=1, ring_max_events=8,
        subscriber_max_events=2)
    slow = feed4.subscribe(after_live_seq=0)
    t0 = time.perf_counter()
    max_publish_s = 0.0
    for _ in range(1000):
        p0 = time.perf_counter()
        feed4.publish_ephemeral("text_delta", {"delta": "x" * 32})
        max_publish_s = max(max_publish_s, time.perf_counter() - p0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert feed4.latest_live_seq == 1000
    exc = _expect_feed_error(
        lambda: slow.next_event(), "resync_required")
    assert exc.details["reason"] == "slow_consumer"
    assert exc.details["lagged"] is True
    assert exc.details["resync_required"] is True
    assert exc.details["dropped_live_seq"] == 3
    assert exc.details["live_seq"] == 1000
    assert exc.details["latest_live_seq"] == 1000
    assert exc.details["earliest_live_seq"] == feed4.earliest_live_seq
    assert feed4.stats()["subscriber_count"] == 0
    assert elapsed_ms < 1000.0, elapsed_ms
    assert max_publish_s * 1000.0 < 100.0, max_publish_s
    print(f"收益测量 live_feed: 慢订阅未消费时发布 1000 events "
          f"total={elapsed_ms:.3f}ms max={max_publish_s * 1000.0:.3f}ms; "
          f"slow=resync_required(lagged)")
    feed4.close("closed")

    # 5) 多订阅独立；subscription close 只释放自身；flush/close 幂等
    feed5 = LiveSessionFeed("ses-independent", generation=1)
    a = feed5.subscribe(after_live_seq=0)
    b = feed5.subscribe(after_live_seq=0)
    feed5.publish_ephemeral("text_delta", {"delta": "one"})
    assert a.next_event().live_seq == b.next_event().live_seq == 1
    a.close()
    assert a.next_event() is None
    feed5.publish_ephemeral("text_delta", {"delta": "two"})
    assert b.next_event().payload == {"delta": "two"}
    assert feed5.stats()["subscriber_count"] == 1
    b.close()
    b.close()
    assert feed5.stats()["subscriber_count"] == 0
    feed5.flush()
    feed5.flush()
    feed5.close("closed")
    feed5.close("closed")
    assert feed5.closed and feed5.close_reason == "closed"

    # 6) 正常 close 先 drain 队列后结束；stale close 直接 stale_generation
    feed6 = LiveSessionFeed("ses-drain", generation=1)
    s = feed6.subscribe(after_live_seq=0)
    feed6.publish_ephemeral("text_delta", {"delta": "queued"})
    feed6.close("closed")
    assert feed6.stats()["ring_count"] == 0
    assert feed6.stats()["subscriber_count"] == 0
    ev = s.next_event()
    assert ev is not None and ev.live_seq == 1
    assert s.next_event() is None
    s.close()
    feed7 = LiveSessionFeed("ses-stale", generation=4)
    s2 = feed7.subscribe(after_live_seq=0)
    feed7.publish_ephemeral("text_delta", {"delta": "x"})
    feed7.close("stale_generation")
    feed7.close("closed")
    assert feed7.close_reason == "stale_generation"
    exc = _expect_feed_error(
        lambda: s2.next_event(), "stale_generation")
    assert exc.details["reason"] == "stale_generation"
    assert exc.details["generation"] == 4
    assert exc.details["session_id"] == "ses-stale"
    s2.close()
    print("✅ generic LiveSessionFeed（序号/锚点/ring 游标/字节预算/"
          "慢消费背压/多订阅独立/close 幂等）")


def test_event_follow_runtime_live_latency_benefit():
    """R1: root runtime 事件源发布 + event.follow 时延 vs 0.2s 轮询基线。"""
    from deeparche.orch.service import (
        TYPE_CONFIRM_REQUEST,
        TYPE_ERROR,
        TYPE_TOOL_CALL,
        TYPE_TOOL_RESULT,
    )
    from deeparche.product.api import ProductRuntime
    from deeparche.product.harness import LiveEvent

    class _LatencyAdapter(_FakeAdapter):
        def __init__(self) -> None:
            self.marker_yielded = 0.0
            self.gate = threading.Event()

        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            yield {"type": "reasoning", "delta": "latency-reasoning"}
            self.marker_yielded = time.perf_counter()
            yield {"type": "text", "delta": "latency-marker"}
            assert self.gate.wait(timeout=10.0)
            yield {"type": "text", "delta": " tail"}
            yield {"type": "done", "usage": Usage(input_tokens=1,
                                                  output_tokens=1)}

    with scoped_user_config(prefix="harness_live_latency_home_"):
        work = _work("harness_live_latency_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_latency")
        adapter = _LatencyAdapter()
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: adapter
        os.environ["FAKE_KEY"] = "k"
        service = None
        handle = None
        follower = None
        map_it = None
        ctx = None
        _on_commit = None
        try:
            runtime = ProductRuntime(
                provider="fake", api_key="k", work_dir=work,
                session_id="ses_latency", load_env=False,
                sandbox_mode="passthrough")
            service = HarnessService(
                work, runtime_factory=lambda ref, *, restore=False: runtime)
            handle = service.session.open(
                SessionRef(work, "ses_latency", 0), owner_id="u-latency")
            before_seq = service.session.state(
                handle.session_ref).latest_seq
            ctx = runtime.components.context
            commit: dict = {}

            def _record_commit(ev):
                if ev.kind != "turn":
                    return
                try:
                    data = ev.to_dict()
                except Exception:                       # noqa: BLE001
                    return
                turn = (data.get("payload") or {}).get("turn") or {}
                if turn.get("role") == "assistant":
                    commit.setdefault("assistant", time.perf_counter())

            _on_commit = _record_commit
            ctx._add_event_listener(_on_commit)
            live = service.session.read(handle.session_ref)
            assert live.live and live.runtime_attached
            follower = service.event.follow(live, after_live_seq=0)

            poll_ready = threading.Event()
            poll_box: dict = {}

            def _poll_once():
                gen = service.event.stream(
                    handle, cursor=before_seq, limit=100,
                    idle_timeout=5.0, poll_interval=0.2)
                poll_ready.set()
                try:
                    for page in gen:
                        for item in page.items:
                            if (item.kind == "turn"
                                    and ((item.payload or {}).get("turn")
                                         or {}).get("role") == "assistant"):
                                poll_box["seen"] = time.perf_counter()
                                poll_box["item"] = item
                                return
                finally:
                    gen.close()

            follower_events: list = []
            follower_errors: list = []
            follower_done = threading.Event()
            marker_box: dict = {}

            def _read_follow():
                try:
                    for ev in follower:
                        follower_events.append(ev)
                        if (ev.ephemeral and ev.kind == "reasoning_delta"
                                and ev.payload.get("delta")
                                == "latency-reasoning"):
                            marker_box["reasoning"] = ev
                        if (ev.ephemeral and ev.kind == "text_delta"
                                and "latency-marker"
                                in ev.payload.get("delta", "")
                                and "text" not in marker_box):
                            marker_box["text"] = ev
                            marker_box["recv"] = time.perf_counter()
                            adapter.gate.set()
                        if (ev.ephemeral and ev.kind == "turn_status"
                                and ev.payload.get("state") == "settled"):
                            break
                except BaseException as exc:            # noqa: BLE001
                    follower_errors.append(exc)
                finally:
                    follower_done.set()

            follow_thread = threading.Thread(
                target=_read_follow, daemon=True)
            poll_thread = threading.Thread(target=_poll_once, daemon=True)
            follow_thread.start()
            poll_thread.start()
            assert poll_ready.wait(2.0)
            result = service.turn.run(handle, "latency")
            assert result.final_content == "latency-marker tail", result
            assert follower_done.wait(5.0)
            poll_thread.join(timeout=5.0)
            follow_thread.join(timeout=5.0)
            assert not follower_errors, follower_errors
            assert "text" in marker_box and "recv" in marker_box
            assert "reasoning" in marker_box
            assert "assistant" in commit and "seen" in poll_box
            assert not poll_thread.is_alive()

            follow_latency_ms = (
                (marker_box["recv"] - adapter.marker_yielded) * 1000.0)
            poll_latency_ms = (
                (poll_box["seen"] - commit["assistant"]) * 1000.0)
            assert marker_box["recv"] < commit["assistant"], (
                "ephemeral marker 必须先于 durable assistant 提交可见")
            assert 0.0 <= follow_latency_ms < 200.0, follow_latency_ms
            assert 0.0 <= poll_latency_ms <= 1000.0, poll_latency_ms

            seqs = [e.live_seq for e in follower_events]
            assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
            ephem = [e for e in follower_events if e.ephemeral]
            durable = [e for e in follower_events if not e.ephemeral]
            assert ephem and durable
            assert all(e.event is None and isinstance(e.durable_anchor_seq, int)
                       and e.durable_anchor_seq >= 0 for e in ephem)
            anchors = [e.durable_anchor_seq for e in ephem]
            assert anchors == sorted(anchors)
            assert all(e.event is not None and e.durable_anchor_seq is None
                       for e in durable)
            dseqs = [e.event.seq for e in durable]
            assert dseqs == sorted(dseqs) and len(dseqs) == len(set(dseqs))
            assert dseqs and dseqs[0] > before_seq
            expected = [
                item.seq for item in service.event.since(
                    handle, before_seq, limit=500).items
                if item.seq <= dseqs[-1]
            ]
            assert dseqs == expected, (dseqs, expected)
            for ev in durable:
                detail = service.event.detail(
                    handle, event_id=ev.event.event_id)
                assert detail.seq == ev.event.seq
                assert detail.kind == ev.event.kind
                assert detail.payload == ev.event.payload
                assert detail.payload == ev.payload
                assert detail.ts == ev.event.ts
                assert detail.session_ref == ev.event.session_ref
            assert any(e.ephemeral and e.kind == "text_delta"
                       and "latency-marker" in e.payload.get("delta", "")
                       for e in follower_events)
            assert any(e.ephemeral and e.kind == "reasoning_delta"
                       for e in follower_events)
            states = [e.payload.get("state") for e in follower_events
                      if e.ephemeral and e.kind == "turn_status"]
            assert "running" in states and "settled" in states
            assert any(e.ephemeral and e.kind == "queue_state"
                       for e in follower_events)
            assert any(e.ephemeral and e.kind == "done"
                       for e in follower_events)
            assistant_events = [
                e for e in durable if e.kind == "turn"
                and (e.payload.get("turn") or {}).get("role") == "assistant"]
            assert assistant_events
            assert poll_box["item"].seq == assistant_events[0].event.seq

            # DTO 形状/冻结/其余 DisplayEvent 映射
            assert set(LiveEvent.__dataclass_fields__) == {
                "ephemeral", "live_seq", "kind", "payload",
                "event", "durable_anchor_seq"}
            frozen_ok = False
            try:
                marker_box["text"].live_seq = 99
            except Exception as exc:                    # noqa: BLE001
                frozen_ok = type(exc).__name__ == "FrozenInstanceError"
            assert frozen_ok, "LiveEvent 必须是冻结 DTO"

            tail = runtime._live_feed_current().latest_live_seq
            map_it = service.event.follow(handle, after_live_seq=tail)
            runtime._publish_display_event(DisplayEvent(
                type=TYPE_TOOL_CALL, tool_name="t", tool_call_id="c1",
                tool_arguments={"a": 1}))
            runtime._publish_display_event(DisplayEvent(
                type=TYPE_TOOL_RESULT, tool_name="t", tool_call_id="c1",
                tool_result="ok", tool_status="ok", duration_ms=7))
            runtime._publish_display_event(DisplayEvent(
                type=TYPE_CONFIRM_REQUEST, request_id="rq", tool_name="t",
                tool_call_id="c1", args_hash="h", reason="need",
                tool_arguments={"a": 1}))
            runtime._publish_display_event(DisplayEvent(
                type=TYPE_ERROR, delta="boom"))
            runtime._publish_display_event(DisplayEvent(
                type=TYPE_DONE, extra={"finish_reason": "stop",
                                       "abort_reason": ""}))
            mapped = [next(map_it) for _ in range(5)]
            assert [e.kind for e in mapped] == [
                "tool_progress", "tool_progress", "approval_request",
                "error", "done"]
            assert mapped[0].payload["phase"] == "call"
            assert mapped[0].payload["tool_arguments"] == {"a": 1}
            assert mapped[1].payload["phase"] == "result"
            assert mapped[1].payload["tool_result"] == "ok"
            assert mapped[2].payload["request_id"] == "rq"
            assert mapped[3].payload["message"] == "boom"
            assert mapped[4].payload["finish_reason"] == "stop"
            assert all(e.ephemeral and e.event is None for e in mapped)
            assert mapped[0].durable_anchor_seq > 0
            assert all(e.live_seq > tail for e in mapped)
            print(f"收益测量 event.follow: ephemeral marker latency="
                  f"{follow_latency_ms:.3f}ms vs 0.2s poll durable latency="
                  f"{poll_latency_ms:.3f}ms; events="
                  f"{len(follower_events)} (durable={len(durable)}, "
                  f"ephemeral={len(ephem)})")
        finally:
            adapter.gate.set()
            if map_it is not None:
                map_it.close()
            if follower is not None:
                follower.close()
            if ctx is not None and _on_commit is not None:
                ctx._remove_event_listener(_on_commit)
            if service is not None and handle is not None:
                try:
                    service.session.close(handle)
                except Exception:                       # noqa: BLE001
                    pass
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ event.follow：root runtime 事件源/durable 原 seq/ephemeral "
          "anchor/映射/时延 vs 0.2s 轮询基线")


def test_event_follow_reconnect_resync_stale_close():
    """R1: after_live_seq 重连/重放/resync/stale_generation/close 语义。"""
    with _real_harness("harness_follow_life_", "ses_follow_life") as (
            service, handle, runtime):

        def _collect(it):
            events: list = []
            errors: list = []

            def _reader():
                try:
                    for ev in it:
                        events.append(ev)
                        if (ev.ephemeral and ev.kind == "turn_status"
                                and ev.payload.get("state") == "settled"):
                            break
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            thread = threading.Thread(target=_reader, daemon=True)
            thread.start()
            return thread, events, errors

        live = service.session.read(handle.session_ref)
        assert live.live and live.runtime_attached
        it1 = service.event.follow(live, after_live_seq=0)
        t1, events1, errors1 = _collect(it1)
        service.turn.run(handle, "first")
        t1.join(timeout=5.0)
        assert t1.is_alive() is False
        assert not errors1, errors1
        assert events1
        last1 = events1[-1].live_seq
        assert [e.live_seq for e in events1] == sorted(
            set(e.live_seq for e in events1))
        it1.close()

        # after_live_seq=0 游标仍在 ring 内 ⇒ 从 live_seq=1 重放（非阻塞）
        it_replay = service.event.follow(live, after_live_seq=0)
        first_replay = next(it_replay)
        assert first_replay.live_seq == 1
        it_replay.close()

        # 从上次最后 live_seq 重连续接（无重复、无缺口）
        it2 = service.event.follow(live, after_live_seq=last1)
        t2, events2, errors2 = _collect(it2)
        service.turn.run(handle, "second")
        t2.join(timeout=5.0)
        assert t2.is_alive() is False
        assert not errors2, errors2
        assert events2
        assert events2[0].live_seq == last1 + 1
        last2 = events2[-1].live_seq
        it2.close()

        # 调用时游标/参数校验 fail-visible
        exc = _assert_error(
            lambda: service.event.follow(
                live, after_live_seq=last2 + 1000),
            "resync_required")
        assert exc.details.get("method") == "event.follow"
        assert exc.details.get("reason") == "cursor_gap"
        assert exc.details.get("after_live_seq") == last2 + 1000
        for value in (-1, True, "1"):
            _assert_error(
                lambda value=value: service.event.follow(
                    live, after_live_seq=value),
                "invalid_argument")
        _assert_error(
            lambda: service.event.follow(live, include_ephemeral="yes"),
            "invalid_argument")
        durable = SessionReadHandle(
            handle.session_ref, mode="read_only",
            live=False, runtime_attached=False)
        exc = _assert_error(
            lambda: service.event.follow(durable),
            "read_only_live_unavailable")
        assert exc.details.get("live") is False
        assert exc.details.get("runtime_attached") is False
        forged_feed = SessionReadHandle(
            handle.session_ref, mode="read_only",
            live=True, runtime_attached=False)
        exc = _assert_error(
            lambda: service.event.follow(forged_feed),
            "read_only_live_unavailable")
        assert exc.details.get("live") is True
        assert exc.details.get("runtime_attached") is False
        assert exc.details.get("feed_only") is True

        # T,T 句柄 close 只释放自身订阅/observer，writer runtime 继续
        live2 = service.session.read(handle.session_ref)
        tail2 = runtime._live_feed_current().latest_live_seq
        it_a = service.event.follow(live2, after_live_seq=tail2)
        it_b = service.event.follow(live2, after_live_seq=tail2)
        service.session.close(live2)
        for it in (it_a, it_b):
            try:
                next(it)
                raise AssertionError("close(live2) 后订阅应立即结束")
            except StopIteration:
                pass
            it.close()
        assert runtime._live_feed_current().closed is False
        assert service._host.get(handle.session_ref) is runtime
        assert runtime._closed is False
        _assert_error(
            lambda: service.event.follow(live2),
            "read_only_live_unavailable")
        assert service.turn.status(handle).driver is None

        # fork generation 切换 ⇒ 旧 feed 订阅与旧句柄 stale_generation
        tail3 = runtime._live_feed_current().latest_live_seq
        it_stale = service.event.follow(handle, after_live_seq=tail3)
        forked = service.session.fork(handle)
        exc = _assert_error(
            lambda: next(it_stale), "stale_generation")
        assert exc.details.get("reason") == "stale_generation"
        assert exc.details.get("method") == "event.follow"
        it_stale.close()

        # close 正常结束 ⇒ 订阅 StopIteration（队列空）
        it_close = service.event.follow(forked)
        service.session.close(forked)
        try:
            next(it_close)
            raise AssertionError("session.close 后订阅应 StopIteration")
        except StopIteration:
            pass
        it_close.close()
    print("✅ event.follow：重连/重放/resync_required/stale_generation/"
          "close 只释放自身订阅/正常结束 StopIteration")


def test_feed_live_read_handle_capability_matrix():
    """R1: three-tier T,F feed-live 内部路径 + 与 writer/runtime 隔离。"""
    with _real_harness("harness_feed_live_", "ses_feed_live") as (
            service, handle, runtime):
        from deeparche.orch.service import LiveSessionFeed

        sid = str(handle.session_ref.session_id)
        gen = int(runtime.session_ref.generation or 1)
        before_seq = service.session.state(handle.session_ref).latest_seq
        feed = LiveSessionFeed(sid, generation=gen)
        ref = SessionRef(handle.session_ref.work_dir, sid, gen)
        feed_handle = service._register_feed_only_read(ref, feed)
        assert set(SessionReadHandle.__dataclass_fields__) == {
            "session_ref", "mode", "live", "runtime_attached"}
        assert feed_handle.mode == "read_only"
        assert feed_handle.live is True
        assert feed_handle.runtime_attached is False
        assert feed_handle.session_ref.generation == gen

        # 有持久数据时 durable 方法可用；runtime 仍为 None（即使 writer 开）
        state = service.session.state(feed_handle)
        assert state.runtime is None
        assert state.latest_seq == before_seq
        show = service.session.show(feed_handle)
        assert isinstance(show, PageResult) and show.page is not None
        snap = service.event.snapshot(feed_handle)
        assert snap.cursor >= 1
        since = service.event.since(feed_handle, 0, limit=50)
        assert since.items
        hist = service.event.history(feed_handle)
        assert isinstance(hist, PageResult)
        first_ev = since.items[0]
        detail = service.event.detail(
            feed_handle, event_id=first_ev.event_id)
        assert detail.seq == first_ev.seq and detail.event_id == first_ev.event_id
        assert service._host.get(handle.session_ref) is runtime

        # event.follow over feed-live：ephemeral + durable 原 seq +
        # durable_anchor_seq 跟随最新已提交 EventLog seq
        follow_it = service.event.follow(feed_handle)
        feed.publish_ephemeral("text_delta", {"delta": "hello"})
        ev1 = next(follow_it)
        assert ev1.ephemeral is True and ev1.event is None
        assert ev1.kind == "text_delta" and ev1.payload == {"delta": "hello"}
        assert ev1.live_seq == 1 and ev1.durable_anchor_seq == 0
        feed.publish_durable(
            seq=77, kind="turn",
            payload={"turn": {"role": "assistant"}},
            event_id="evt-77", ts="t77")
        ev2 = next(follow_it)
        assert ev2.ephemeral is False and ev2.durable_anchor_seq is None
        assert ev2.event is not None
        assert ev2.event.seq == 77
        assert ev2.event.event_id == "evt-77"
        assert ev2.event.session_ref == feed_handle.session_ref
        assert ev2.event.kind == "turn"
        assert ev2.event.payload == {"turn": {"role": "assistant"}}
        assert ev2.live_seq == 2
        feed.publish_ephemeral("reasoning_delta", {"delta": "r"})
        ev3 = next(follow_it)
        assert ev3.live_seq == 3 and ev3.durable_anchor_seq == 77
        latest = ev3.live_seq

        # 订阅独立：iterator.close 只释放自身
        follow_it.close()
        it_one = service.event.follow(feed_handle, after_live_seq=latest)
        it_two = service.event.follow(feed_handle, after_live_seq=latest)
        it_one.close()
        try:
            next(it_one)
            raise AssertionError("close 后迭代器应 StopIteration")
        except StopIteration:
            pass
        feed.publish_ephemeral("warn", {"message": "only-second"})
        got = next(it_two)
        assert got.live_seq == latest + 1 and got.kind == "warn"

        # 2.5a：嵌套 payload 快照隔离（生产者/订阅者/多订阅/replay/LiveEvent）
        it_two.close()
        base_seq = feed.latest_live_seq
        snap_expected = {
            "nested": {"items": [1, 2, {"k": "v"}], "flags": [True]},
            "meta": {"name": "snap"},
        }
        snap_payload = {
            "nested": {"items": [1, 2, {"k": "v"}], "flags": [True]},
            "meta": {"name": "snap"},
        }
        feed.publish_ephemeral("text_delta", snap_payload)
        snap_payload["nested"]["items"].append("producer-after")
        snap_payload["nested"]["flags"].append(False)
        it_snap_a = service.event.follow(
            feed_handle, after_live_seq=base_seq)
        it_snap_b = service.event.follow(
            feed_handle, after_live_seq=base_seq)
        ev_snap_a = next(it_snap_a)
        assert isinstance(ev_snap_a.payload, dict)
        assert ev_snap_a.payload == snap_expected
        ev_snap_a.payload["nested"]["items"].append("subscriber-a")
        ev_snap_a.payload["nested"]["flags"].append("subscriber-a")
        ev_snap_a.payload["nested"]["items"][2]["k"] = "mutated-a"
        ev_snap_b = next(it_snap_b)
        assert ev_snap_b.payload == snap_expected
        it_snap_replay = service.event.follow(
            feed_handle, after_live_seq=base_seq)
        ev_snap_replay = next(it_snap_replay)
        assert ev_snap_replay.payload == snap_expected
        replay_sub = feed.subscribe(after_live_seq=base_seq)
        assert replay_sub.next_event().payload == snap_expected
        replay_sub.close()
        it_snap_a.close()
        it_snap_b.close()
        it_snap_replay.close()

        # runtime-only API（matrix 中 runtime-only 项）统一
        # read_only_live_unavailable，details 标明 live/runtime_attached/feed_only
        runtime_only = [
            ("startup", lambda: service.startup(feed_handle)),
            ("capabilities", lambda: service.capabilities(feed_handle)),
            ("turn.status", lambda: service.turn.status(feed_handle)),
            ("queue.list", lambda: service.queue.list(feed_handle)),
            ("queue.list_items", lambda: service.queue.list_items(feed_handle)),
            ("approval.list", lambda: service.approval.list(feed_handle)),
            ("config.source", lambda: service.config.source(feed_handle)),
            ("config.get", lambda: service.config.get(feed_handle, "k")),
            ("cost.report", lambda: service.cost.report(feed_handle)),
            ("input.storage", lambda: service.input.storage(feed_handle)),
            ("input_history.list",
             lambda: service.input_history.list(feed_handle)),
            ("event.targets", lambda: service.event.targets(feed_handle)),
            ("event.stream", lambda: service.event.stream(feed_handle, 0)),
            ("session.restore_info",
             lambda: service.session.restore_info(feed_handle)),
            ("session.branch_info",
             lambda: service.session.branch_info(feed_handle)),
        ]
        for name, fn in runtime_only:
            exc = _assert_error(fn, "read_only_live_unavailable")
            assert exc.details.get("method") == name, (name, exc.details)
            assert exc.details.get("live") is True, (name, exc.details)
            assert exc.details.get("runtime_attached") is False, (
                name, exc.details)
            assert exc.details.get("feed_only") is True, (name, exc.details)
        _assert_error(
            lambda: service.session.get(feed_handle),
            "read_only_unsupported")
        _assert_error(
            lambda: service.session.read(feed_handle),
            "invalid_argument")

        # mutation / controller-only 统一 read_only
        mutations = [
            ("turn.submit", lambda: service.turn.submit(feed_handle, "x")),
            ("turn.stream", lambda: service.turn.stream(feed_handle, "x")),
            ("turn.run", lambda: service.turn.run(feed_handle, "x")),
            ("turn.user_activity",
             lambda: service.turn.user_activity(feed_handle)),
            ("turn.boundary", lambda: service.turn.boundary(feed_handle)),
            ("queue.create",
             lambda: service.queue.create(feed_handle, "user_text", "x")),
            ("config.set",
             lambda: service.config.set(feed_handle, "k", "v")),
            ("session.rename",
             lambda: service.session.rename(feed_handle, "x")),
            ("command.execute",
             lambda: service.command.execute(feed_handle, "/x")),
        ]
        for name, fn in mutations:
            exc = _assert_error(fn, "read_only")
            assert "只读会话句柄不允许写操作" in exc.message, (
                name, exc.message)

        # 未注册/伪造 T,F 句柄 fail-visible
        forged = SessionReadHandle(
            ref, mode="read_only", live=True, runtime_attached=False)
        forged_ops = [
            lambda: service.session.state(forged),
            lambda: service.session.show(forged),
            lambda: service.event.snapshot(forged),
            lambda: service.event.since(forged, 0),
            lambda: service.event.history(forged),
            lambda: service.event.detail(forged, event_id="x"),
            lambda: service.event.follow(forged),
            lambda: service.event.stream(forged, 0),
        ]
        for op in forged_ops:
            exc = _assert_error(op, "read_only_live_unavailable")
            assert exc.details.get("live") is True
            assert exc.details.get("runtime_attached") is False
            assert exc.details.get("feed_only") is True
        _assert_error(
            lambda: service.queue.create(forged, "user_text", "x"),
            "read_only")
        _assert_error(
            lambda: service.session.close(forged),
            "read_only_live_unavailable")

        # feed-only handle close 只释放自身订阅；writer/runtime/feed 均不受影响
        service.session.close(feed_handle)
        for _ in range(2):
            try:
                next(it_two)
                raise AssertionError("session.close(feed_handle) 后应结束")
            except StopIteration:
                break
        it_two.close()
        assert feed.closed is False
        assert service._host.get(handle.session_ref) is runtime
        assert runtime._closed is False
        assert runtime.get_attachment(
            handle.attachment.attachment_id) is not None
        assert service.turn.status(handle).driver is None
        assert service.session.state(
            handle.session_ref).runtime is not None
        assert service.turn.run(handle, "after").final_content == "harness-ok"
        for op in (
            lambda: service.session.state(feed_handle),
            lambda: service.event.follow(feed_handle),
            lambda: service.session.show(feed_handle),
        ):
            exc = _assert_error(op, "read_only_live_unavailable")
            assert exc.details.get("feed_only") is True
        _assert_error(
            lambda: service.session.close(feed_handle),
            "read_only_live_unavailable")

        # feed stale_generation：迭代器与 API 均 fail-visible
        gen2 = gen + 1
        feed2 = LiveSessionFeed(sid, generation=gen2)
        handle2 = service._register_feed_only_read(
            SessionRef(handle.session_ref.work_dir, sid, gen2), feed2)
        feed2.publish_ephemeral("text_delta", {"delta": "stale"})
        it_stale = service.event.follow(handle2)
        feed2.close("stale_generation")
        exc = _assert_error(lambda: next(it_stale), "stale_generation")
        assert exc.details.get("reason") == "stale_generation"
        it_stale.close()
        for op in (
            lambda: service.session.state(handle2),
            lambda: service.event.follow(handle2),
            lambda: service.event.snapshot(handle2),
        ):
            exc = _assert_error(op, "stale_generation")
            assert exc.details.get("feed_only") is True
        # stale handle close 仍可清理自身登记/订阅；之后继续 fail-visible
        service.session.close(handle2)
        _assert_error(
            lambda: service.session.state(handle2),
            "read_only_live_unavailable")
        feed.close("closed")
        feed2.close("closed")
        service.session.close(handle)
    print("✅ three-tier T,F feed-live：durable 可读/runtime-only "
          "read_only_live_unavailable(feed_only)/mutation read_only/"
          "订阅隔离/close 不碰 writer/runtime/stale_generation")


def test_event_follow_real_slow_subscriber_never_blocks_turn():
    """R1: 真实 runtime 回合 + 未消费慢订阅：writer 不阻塞，慢者 resync。"""
    class _BurstAdapter(_FakeAdapter):
        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            for i in range(700):
                yield {"type": "text", "delta": "x"}
            yield {"type": "done", "usage": Usage(input_tokens=1,
                                                  output_tokens=1)}

    with scoped_user_config(prefix="harness_live_slow_home_"):
        work = _work("harness_live_slow_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_live_slow")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _BurstAdapter()
        os.environ["FAKE_KEY"] = "key"
        try:
            from deeparche.product.api import ProductRuntime
            runtime = ProductRuntime(
                provider="fake", api_key="key", work_dir=work,
                session_id="ses_live_slow", load_env=False,
                sandbox_mode="passthrough")
            service = HarnessService(
                work, runtime_factory=lambda ref, *, restore=False: runtime)
            handle = service.session.open(
                SessionRef(work, "ses_live_slow", 0), owner_id="slow")
            live = service.session.read(handle.session_ref)
            slow = service.event.follow(live)
            started = time.perf_counter()
            result = service.turn.run(handle, "burst")
            elapsed = time.perf_counter() - started
            assert result.final_content == "x" * 700, len(result.final_content)
            exc = _assert_error(
                lambda: next(slow), "resync_required")
            assert exc.details["reason"] == "slow_consumer"
            assert exc.details["lagged"] is True
            assert exc.details["after_live_seq"] == 0
            assert exc.details["live_seq"] >= 700
            assert exc.details["latest_live_seq"] == exc.details["live_seq"]
            assert elapsed < 3.0, elapsed
            print(f"收益测量 real-slow: 700-delta turn with stalled "
                  f"subscriber elapsed={elapsed * 1000.0:.1f}ms; "
                  f"slow=resync_required(lagged)")
            slow.close()
            service.session.close(handle)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ event.follow 真实慢订阅：writer 回合完成不阻塞；慢订阅 "
          "resync_required")


def test_live_feed_cancel_and_exception_ordering():
    """R1: P0 取消（retiring→settled）与异常回合的 feed 顺序/close。"""
    import time as _time
    from deeparche.core.types import StreamEvent as _SE

    class _HangLLM:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages, tools=None, capabilities=None):
            self.started.set()
            yield _SE(type="text", delta="partial")
            self.release.wait(timeout=10)
            yield _SE(type="done", delta="late")

    class _BoomAdapter(_FakeAdapter):
        def chat_stream(self, messages, tools=None, capabilities=None,
                        format=None, **kwargs):
            yield {"type": "text", "delta": "before-boom"}
            raise RuntimeError("boom")

    def _follow_until_settled(it):
        events: list = []
        errors: list = []

        def _reader():
            try:
                for ev in it:
                    events.append(ev)
                    if (ev.ephemeral and ev.kind == "turn_status"
                            and ev.payload.get("state") == "settled"):
                        break
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        return thread, events, errors

    # --- 取消（P0 语义） ---
    with scoped_user_config(prefix="harness_live_cancel_home_"):
        work = _work("harness_live_cancel_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_live_cancel")
        from deeparche.product.api import ProductRuntime
        llm = _HangLLM()
        runtime = ProductRuntime(
            provider="fake", api_key="key", work_dir=work,
            session_id="ses_live_cancel", load_env=False,
            sandbox_mode="passthrough", llm=llm)
        service = HarnessService(
            work, runtime_factory=lambda ref, *, restore=False: runtime)
        handle = service.session.open(
            SessionRef(work, "ses_live_cancel", 0), owner_id="live-cancel")
        it = service.event.follow(service.session.read(handle.session_ref))
        thread, events, errors = _follow_until_settled(it)
        stream = service.turn.stream(handle, "hang")
        first = next(stream)
        assert first is not None and llm.started.wait(2.0)
        # 确保挂起前 partial text 已产出（否则 cancel 可能在首个 delta 前截断）
        while getattr(first, "type", "") != TYPE_TEXT:
            first = next(stream)
        t0 = _time.perf_counter()
        stream.close()
        ack_ms = (_time.perf_counter() - t0) * 1000.0
        assert ack_ms < 500.0, ack_ms
        assert service.turn.wait_settled(handle, timeout=5.0)
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not errors, errors
        assert events
        states = [e.payload.get("state") for e in events
                  if e.ephemeral and e.kind == "turn_status"]
        assert states[0] == "running", states
        assert "retiring" in states and states[-1] == "settled", states
        assert states.index("retiring") < states.index("settled")
        retiring = [
            e for e in events if e.ephemeral and e.kind == "turn_status"
            and e.payload.get("state") == "retiring"]
        assert retiring and retiring[0].payload.get("cancelling") is True
        settled = [
            e for e in events if e.ephemeral and e.kind == "turn_status"
            and e.payload.get("state") == "settled"][-1]
        assert settled.payload.get("cancelled") is True, settled.payload
        kinds = [e.kind for e in events]
        assert "text_delta" in kinds and kinds.index("text_delta") < kinds.index("done")
        durable = [e for e in events if not e.ephemeral]
        ends = [e for e in durable if e.kind == "sys_turn_end"]
        assert ends and ends[-1].event.payload.get("status") == "cancelled"
        lseqs = [e.live_seq for e in events]
        assert lseqs == sorted(set(lseqs))
        llm.release.set()
        service.session.close(handle)
        for _ in range(100):
            try:
                next(it)
            except StopIteration:
                break
        else:
            raise AssertionError("handle close 后订阅应最终 StopIteration")
        it.close()

    # --- 异常回合 ---
    with scoped_user_config(prefix="harness_live_error_home_"):
        work = _work("harness_live_error_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        _seed(work, "ses_live_error")
        orig = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _BoomAdapter()
        os.environ["FAKE_KEY"] = "key"
        try:
            runtime = ProductRuntime(
                provider="fake", api_key="key", work_dir=work,
                session_id="ses_live_error", load_env=False,
                sandbox_mode="passthrough")
            service = HarnessService(
                work, runtime_factory=lambda ref, *, restore=False: runtime)
            handle = service.session.open(
                SessionRef(work, "ses_live_error", 0), owner_id="live-error")
            it = service.event.follow(handle)
            thread, events, errors = _follow_until_settled(it)
            service.turn.run(handle, "boom")
            thread.join(timeout=5.0)
            assert not thread.is_alive()
            assert not errors, errors
            ephem_kinds = [
                e.kind for e in events if e.ephemeral]
            assert "text_delta" in ephem_kinds
            assert "error" in ephem_kinds
            assert ephem_kinds.index("error") < ephem_kinds.index("done")
            states = [e.payload.get("state") for e in events
                      if e.ephemeral and e.kind == "turn_status"]
            assert states[0] == "running" and states[-1] == "settled"
            assert any(not e.ephemeral and e.kind == "sys_provider_error"
                       for e in events)
            lseqs = [e.live_seq for e in events]
            assert lseqs == sorted(set(lseqs))
            service.session.close(handle)
            for _ in range(100):
                try:
                    next(it)
                except StopIteration:
                    break
            else:
                raise AssertionError("handle close 后订阅应最终 StopIteration")
            it.close()
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ live feed 取消/异常回合：turn_status 顺序(retiring→settled)、"
          "error→done、durable 对照、close StopIteration")


# ============================================================
# R2（PLAN-000523）：共享 HarnessHost + 进程级只读入口 + child feed/meta
# ============================================================

_R2_AGENT_TOML = """[agent]
name = "child"
description = "R2 测试子代理"
mode = "all"
persistent = true
"""


@contextlib.contextmanager
def _r2_product_env(llm):
    """真实 ProductRuntime + 公开 HarnessHost + 共享/只读两个 service。"""
    with scoped_user_config(prefix="harness_r2_home_"):
        work = _work("harness_r2_")
        write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
        write_config(
            work, os.path.join("agents", "child", "agent.toml"),
            _R2_AGENT_TOML, encoding="utf-8")
        os.environ["FAKE_KEY"] = "k"
        from deeparche.product.api import ProductRuntime
        from deeparche.product.harness import HarnessHost

        orig_adapter = _providers_mod.build_adapter
        _providers_mod.build_adapter = lambda **k: _FakeAdapter()
        try:
            rt = ProductRuntime(
                provider="fake", api_key="k", work_dir=work,
                load_env=False, sandbox_mode="passthrough", llm=llm)
            host = HarnessHost()
            service_a = HarnessService(
                work, host=host,
                runtime_factory=lambda ref, *, restore=False: rt)
            handle = service_a.session.create(work, owner_id="r2-parent")

            def _forbid(*args, **kwargs):
                raise AssertionError("只读路径不得构造 runtime")

            service_b = HarnessService(
                work, host=host, runtime_factory=_forbid)
            try:
                yield SimpleNamespace(
                    work=work, rt=rt, host=host, service_a=service_a,
                    service_b=service_b, handle=handle)
            finally:
                try:
                    rt.close()
                except Exception:                          # noqa: BLE001
                    pass
        finally:
            _providers_mod.build_adapter = orig_adapter
            os.environ.pop("FAKE_KEY", None)


def test_r2_shared_host_public_three_tier_and_registry_contract():
    """R2：公开 HarnessHost 共享 Host 三档/隔离/精确键/并发/无公开列表。"""
    import deeparche.product.harness as hp
    from deeparche.orch.service import LiveSessionFeed
    from deeparche.product.harness import HarnessHost

    assert "HarnessHost" in hp.__all__
    assert hp.HarnessHost is HarnessHost
    assert "ProductRuntime" not in hp.__all__

    with scoped_user_config(prefix="harness_r2_shared_home_"):
        work = _work("harness_r2_shared_")
        other_work = _work("harness_r2_other_")
        sid = "ses-r2-shared"
        _seed(work, sid)
        counter = [0]
        shared = HarnessHost()
        service_a = HarnessService(
            work, host=shared, runtime_factory=_fake_factory(counter))
        forbid_calls: list = []

        def _forbid(*args, **kwargs):
            forbid_calls.append((args, kwargs))
            raise AssertionError("只读路径不得构造 runtime")

        service_b = HarnessService(
            work, host=shared, runtime_factory=_forbid)
        service_isolated = HarnessService(
            work, runtime_factory=_forbid)
        service_other_root = HarnessService(
            other_work, host=shared, runtime_factory=_forbid)

        # 1) 共享 Host 跨 service 看到同一 runtime observer（T,T），不建第二 runtime
        handle_a = service_a.session.open(
            SessionRef(work, sid, 0), owner_id="r2-a")
        assert counter[0] == 1
        live_b = service_b.session.read(SessionRef(work, sid, 0))
        assert (live_b.live, live_b.runtime_attached) == (True, True)
        assert counter[0] == 1 and forbid_calls == []
        assert service_b.session.state(live_b).runtime is not None
        # 未共享 Host 隔离回退 durable（F,F）
        durable_iso = service_isolated.session.read(SessionRef(work, sid, 0))
        assert (durable_iso.live, durable_iso.runtime_attached) == (False, False)
        # 跨 root 不猜测（即使同 session_id）
        _assert_error(
            lambda: service_other_root.session.read(
                SessionRef(other_work, sid, 0)),
            "session_not_found")

        # 2) feed registry 精确键（canonical root + session_id）：T,F 公开入口
        feed_sid = "ses-r2-feed"
        _seed(work, feed_sid)
        feed = LiveSessionFeed(feed_sid, generation=3)
        assert shared._register_live_feed(
            feed, work_dir=os.path.join(work, "."), owner="subagent") is True
        feed_ref = SessionRef(work, feed_sid, 0)
        feed_handle = service_b.session.read(feed_ref)
        assert (feed_handle.live, feed_handle.runtime_attached) == (True, False)
        assert feed_handle.mode == "read_only"
        assert feed_handle.session_ref.generation == 3
        assert set(SessionReadHandle.__dataclass_fields__) == {
            "session_ref", "mode", "live", "runtime_attached"}
        # 有持久数据时 durable 读可用；runtime 仍 None
        state = service_b.session.state(feed_handle)
        assert state.runtime is None and state.latest_seq >= 1
        assert service_b.session.show(feed_handle) is not None
        assert service_b.event.since(feed_handle, 0, limit=50).items
        # runtime-only 统一 read_only_live_unavailable（details 三标记）
        exc = _assert_error(
            lambda: service_b.turn.status(feed_handle),
            "read_only_live_unavailable")
        assert exc.details.get("live") is True
        assert exc.details.get("runtime_attached") is False
        assert exc.details.get("feed_only") is True
        # mutation 统一 read_only
        _assert_error(
            lambda: service_b.turn.submit(feed_handle, "x"), "read_only")
        # 不同 root / 不同 sid 均不命中（不枚举/不跨 root 猜测）
        _assert_error(
            lambda: service_other_root.session.read(
                SessionRef(other_work, feed_sid, 0)),
            "session_not_found")
        _assert_error(
            lambda: service_b.session.read(
                SessionRef(work, "ses-r2-missing", 0)),
            "session_not_found")
        # ref generation 与 active feed 不一致 ⇒ stale_generation
        _assert_error(
            lambda: service_b.session.read(SessionRef(work, feed_sid, 2)),
            "stale_generation")

        # 3) feed-only close 只释放自身订阅/句柄，不关 feed、不碰 registry
        it = service_b.event.follow(feed_handle)
        service_b.session.close(feed_handle)
        try:
            next(it)
            raise AssertionError("close 后迭代器应 StopIteration")
        except StopIteration:
            pass
        it.close()
        assert feed.closed is False
        feed_handle2 = service_b.session.read(feed_ref)
        assert (feed_handle2.live, feed_handle2.runtime_attached) == (True, False)
        service_b.session.close(feed_handle2)

        # 4) 不提供公开列表/枚举
        for banned in ("list_feeds", "list_live_feeds", "feeds", "live_feeds"):
            assert not hasattr(shared, banned), banned

        # 5) 注销/关闭自清理（无幽灵 feed）→ durable 回退
        assert shared._unregister_live_feed(feed) is True
        durable_after = service_b.session.read(feed_ref)
        assert (durable_after.live, durable_after.runtime_attached) == (
            False, False)
        feed.close("closed")
        feed2 = LiveSessionFeed("ses-r2-feed2", generation=1)
        assert shared._register_live_feed(
            feed2, work_dir=work, owner="subagent") is True
        feed2.close("closed")
        assert shared._lookup_live_feed(
            SessionRef(work, "ses-r2-feed2", 0)) is None

        # 6) 并发 register/lookup/unregister 安全 + 无残留
        feeds = [
            LiveSessionFeed(f"ses-r2-conc-{i}", generation=1)
            for i in range(4)
        ]
        errors: list = []

        def _worker(feed_obj):
            try:
                for _ in range(50):
                    shared._register_live_feed(
                        feed_obj, work_dir=work, owner="subagent")
                    got = shared._lookup_live_feed(
                        SessionRef(work, feed_obj.session_id, 0))
                    assert got is feed_obj
                    shared._unregister_live_feed(feed_obj)
            except Exception as worker_exc:                # noqa: BLE001
                errors.append(worker_exc)

        threads = [
            threading.Thread(target=_worker, args=(f,)) for f in feeds]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not errors, errors
        for f in feeds:
            shared._unregister_live_feed(f)
            f.close("closed")
            assert shared._lookup_live_feed(
                SessionRef(work, f.session_id, 0)) is None
        assert shared._live_feeds == {} and shared._live_feed_identity == {}

        service_b.session.close(live_b)
        service_a.session.close(handle_a)
    print("✅ R2 共享 HarnessHost：公开导出/跨 service (T,T) 复用/未共享隔离/"
          "feed (T,F) 精确键(canonical root+sid)/stale_generation/无公开列表/"
          "close 仅释放自身/并发注册查找注销无残留")


def test_r2_child_live_feed_start_meta_cancel_and_same_host_runtime():
    """R2：child 启动即 meta+feed；共享 Host T,F/同 Host runtime T,T；取消。"""
    from deeparche.core.types import StreamEvent as _SE

    class _HangLLM:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages, tools=None, capabilities=None):
            self.started.set()
            yield _SE(type="text", delta="child-live")
            self.release.wait(10)
            yield _SE(type="done", content="child-done")

    llm = _HangLLM()
    with _r2_product_env(llm) as env:
        work = env.work
        rt = env.rt
        host = env.host
        service_b = env.service_b
        mgr = rt._subagent_mgr
        assert mgr is not None
        tid = mgr.run_subagent_background("R2 子任务", "child", persistent=True)
        sid = ""
        deadline = time.time() + 5
        while time.time() < deadline:
            sid = str(mgr._bg_sids.get(tid, "") or "")
            if sid and sid in mgr._active:
                break
            time.sleep(0.02)
        assert sid, "child 未分配 sid/未登记 active"
        child_ref = SessionRef(work, sid, 0)

        # 共享 Host 只读入口：运行中 child 经 service_b 可见 (T,F)
        ch = None
        deadline = time.time() + 5
        while time.time() < deadline:
            ch = service_b.session.read(child_ref)
            if ch.live:
                break
            time.sleep(0.02)
        assert ch is not None and ch.live is True
        assert ch.runtime_attached is False
        assert ch.mode == "read_only"
        assert ch.session_ref.session_id == sid

        # 启动最小 durable meta/index 已在 feed 注册前可解析（fresh running）
        detail = service_b.session.get(child_ref)
        cp = detail.checkpoint
        assert cp.get("status") == "running", cp
        assert cp.get("agent_type") == "subagent", cp
        assert cp.get("agent") == "child", cp
        assert cp.get("parent") == rt.session_id, cp
        assert cp.get("root") == rt.session_id, cp
        assert list(cp.get("lineage") or []) == [rt.session_id], cp
        state = service_b.session.state(ch)
        assert state.runtime is None and state.info.agent_kind == "subagent"
        assert state.latest_seq >= 1
        since = service_b.event.since(ch, 0, limit=100)
        kinds = [item.kind for item in since.items]
        assert kinds and kinds[0] == "sys_subagent_start", kinds
        assert since.items[0].seq == 1
        assert any(item.kind == "turn" for item in since.items), kinds
        # 有持久数据：durable state/show/snapshot 可用；runtime-only/mutation 拒绝
        assert service_b.session.show(ch) is not None
        assert service_b.event.snapshot(ch).cursor >= 1
        exc = _assert_error(
            lambda: service_b.turn.status(ch), "read_only_live_unavailable")
        assert exc.details.get("live") is True
        assert exc.details.get("runtime_attached") is False
        assert exc.details.get("feed_only") is True
        _assert_error(lambda: service_b.turn.submit(ch, "x"), "read_only")
        _assert_error(
            lambda: service_b.session.get(ch), "read_only_unsupported")

        # 同 Host 已打开 child ProductRuntime 时仍 (T,T)（observer 优先），
        # 关闭该 runtime 后 child feed 仍注册 → 回到 (T,F)
        counter = [0]
        service_c = HarnessService(
            work, host=host, runtime_factory=_fake_factory(counter))
        child_writer = service_c.session.open(
            child_ref, owner_id="r2-child-runtime")
        assert counter[0] == 1
        live_tt = service_c.session.read(child_ref)
        assert (live_tt.live, live_tt.runtime_attached) == (True, True)
        service_c.session.close(live_tt)
        service_c.session.close(child_writer)
        live_tf = service_b.session.read(child_ref)
        assert (live_tf.live, live_tf.runtime_attached) == (True, False)

        # live follow：durable sys_subagent_start + running + text_delta（流式中）
        it = service_b.event.follow(live_tf)
        assert llm.started.wait(timeout=5), "child LLM 未启动"
        seen: list = []
        text_ev = None
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                ev = next(it)
            except StopIteration:
                break
            seen.append(ev)
            if ev.kind == "text_delta" and ev.payload.get("delta") == "child-live":
                text_ev = ev
                break
        assert text_ev is not None, [e.kind for e in seen]
        seen_kinds = [e.kind for e in seen]
        assert "sys_subagent_start" in seen_kinds, seen_kinds
        assert any(e.ephemeral and e.kind == "turn_status"
                   and e.payload.get("state") == "running"
                   for e in seen), [(e.kind, e.payload) for e in seen]
        assert text_ev.ephemeral is True
        # 同一时刻 durable 尚未提交 assistant 文本（live 领先 durable 流式）
        dur_now = service_b.event.since(ch, 0, limit=200)
        assert not any(
            item.kind == "turn"
            and (item.payload.get("turn") or {}).get("role") == "assistant"
            for item in dur_now.items), [item.kind for item in dur_now.items]
        print("收益测量 child-live: text_delta 在 durable assistant 提交前"
              f"已由 follow 观测（live_seq={text_ev.live_seq}, "
              f"durable_latest_seq={dur_now.items[-1].seq if dur_now.items else 0}, "
              f"durable_items={len(dur_now.items)}）")

        # 取消：retiring ephemeral 先到；释放后 settled cancelled；feed 注销
        assert mgr.cancel_background(tid) is True
        retiring = None
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                ev = next(it)
            except StopIteration:
                break
            if (ev.ephemeral and ev.kind == "turn_status"
                    and ev.payload.get("state") == "retiring"):
                retiring = ev
                break
        assert retiring is not None, "取消应先发布 retiring ephemeral"
        assert retiring.payload.get("cancelling") is True
        llm.release.set()
        deadline = time.time() + 10
        while time.time() < deadline:
            if sid not in mgr._active:
                break
            time.sleep(0.02)
        assert sid not in mgr._active, "取消后 active 未收口"
        saved = service_b.session.get(child_ref)
        assert saved.checkpoint.get("status") == "cancelled", saved.checkpoint
        assert saved.checkpoint.get("status") not in ("ok", "completed")
        rest: list = []
        try:
            while True:
                ev = next(it)
                rest.append(ev)
                if (ev.ephemeral and ev.kind == "turn_status"
                        and ev.payload.get("state") == "settled"):
                    break
        except StopIteration:
            pass
        assert any(
            e.ephemeral and e.kind == "turn_status"
            and e.payload.get("state") == "settled"
            and e.payload.get("cancelled") is True
            for e in rest), [(e.kind, e.payload) for e in rest]
        it.close()
        # feed 关闭/注销 → session.read 回退 durable (F,F)，durable 可续读
        after = service_b.session.read(child_ref)
        assert (after.live, after.runtime_attached) == (False, False)
        assert host._lookup_live_feed(child_ref) is None
        since_after = service_b.event.since(after, 0, limit=200)
        after_kinds = [item.kind for item in since_after.items]
        assert "sys_subagent_start" in after_kinds, after_kinds
        assert "sys_turn_end" in after_kinds, after_kinds
        assert service_b.session.state(after).latest_seq >= 1
        assert service_b.session.show(after) is not None
        service_b.session.close(ch)
        service_b.session.close(live_tf)
    print("✅ R2 child：启动最小 meta/index+feed 注册；共享 Host (T,F)+同 Host "
          "runtime (T,T) 优先；event.follow running/text/retiring/settled；"
          "取消 cancelled 非 completed；close 注销后 durable 回退可续读")


def test_r2_child_turn_status_monotonic_settled_once():
    """REPORT-001058 2.3/R2：child feed 经 Host event.follow 观测
    running→retiring→settled 单调，重复取消/cancel_all/cancel_subagent 不重复
    退休/不倒退；settled 恰好一次且与 durable/roster 同为 cancelled。"""
    from deeparche.core.types import StreamEvent as _SE

    class _HangLLM:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages, tools=None, capabilities=None):
            self.started.set()
            yield _SE(type="text", delta="t2-child-live")
            self.release.wait(10)
            yield _SE(type="done", content="t2-child-done")

    llm = _HangLLM()
    with _r2_product_env(llm) as env:
        work = env.work
        rt = env.rt
        service_b = env.service_b
        mgr = rt._subagent_mgr
        assert mgr is not None
        tid = mgr.run_subagent_background("T2 单调", "child",
                                          persistent=True)
        sid = ""
        deadline = time.time() + 5
        while time.time() < deadline:
            sid = str(mgr._bg_sids.get(tid, "") or "")
            if sid and sid in mgr._active:
                break
            time.sleep(0.02)
        assert sid and sid in mgr._active, "child 未登记 active"
        child_ref = SessionRef(work, sid, 0)
        ch = None
        deadline = time.time() + 5
        while time.time() < deadline:
            ch = service_b.session.read(child_ref)
            if ch.live:
                break
            time.sleep(0.02)
        assert ch is not None and ch.live is True, "child live feed 不可见"
        it = service_b.event.follow(ch)
        assert llm.started.wait(timeout=5), "child LLM 未启动"
        payloads: list = []

        def _collect_until(state: str, timeout: float = 5.0) -> None:
            end = time.time() + timeout
            while time.time() < end:
                try:
                    ev = next(it)
                except StopIteration:
                    break
                if ev.ephemeral and ev.kind == "turn_status":
                    payloads.append(dict(ev.payload))
                    if ev.payload.get("state") == state:
                        break

        _collect_until("running")
        assert payloads and payloads[-1].get("state") == "running", payloads
        assert mgr.cancel_background(tid) is True
        assert mgr.cancel_subagent(sid) is True
        assert mgr.cancel_subagent(sid) is True
        assert mgr.cancel_all_subagents() >= 1
        _collect_until("retiring")
        assert [p.get("state") for p in payloads] == ["running", "retiring"], \
            payloads
        assert payloads[-1].get("cancelling") is True, payloads
        llm.release.set()
        deadline = time.time() + 10
        while time.time() < deadline and sid in mgr._active:
            time.sleep(0.02)
        assert sid not in mgr._active, "取消后 active 未收口"
        _collect_until("settled", timeout=10.0)
        states = [p.get("state") for p in payloads]
        assert states == ["running", "retiring", "settled"], payloads
        settled = [p for p in payloads if p.get("state") == "settled"]
        assert len(settled) == 1, payloads
        assert settled[0].get("status") == "cancelled", settled
        assert settled[0].get("cancelled") is True, settled
        assert states.count("retiring") == 1 and states.count("running") == 1
        saved = service_b.session.get(child_ref)
        assert saved.checkpoint.get("status") == "cancelled", saved.checkpoint
        assert saved.checkpoint.get("status") not in ("ok", "completed")
        assert mgr._load_roster()["entries"][sid]["status"] == "cancelled"
        it.close()
        service_b.session.close(ch)
    print("✅ R2/T2 child turn_status：Host follow 观测单调 running→retiring→"
          "settled，重复取消不重复退休，settled 唯一且 durable/roster cancelled")


def test_r2_shared_host_root_runtime_feed_register_unregister():
    """R2：root runtime feed 绑定共享 Host 注册/关闭注销（无幽灵 feed）。"""
    from deeparche.core.types import StreamEvent as _SE

    class _QuickLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield _SE(type="text", delta="ok")
            yield _SE(type="done", content="ok")

    with _r2_product_env(_QuickLLM()) as env:
        rt = env.rt
        host = env.host
        service_a = env.service_a
        service_b = env.service_b
        handle = env.handle
        result = service_a.turn.run(handle, "hi")
        assert result.final_content == "ok"
        ref = rt.session_ref
        feed = host._lookup_live_feed(ref)
        assert feed is not None and feed.closed is False
        # 共享 Host：同 Host 另一 service 仍为 runtime observer (T,T)
        obs = service_b.session.read(ref)
        assert (obs.live, obs.runtime_attached) == (True, True)
        service_b.session.close(obs)
        # runtime.close → feed 关闭并从 registry 注销；后续 durable (F,F)
        service_a.session.close(handle)
        assert feed.closed is True
        assert host._lookup_live_feed(ref) is None
        assert ref not in host._live_feeds
        durable = service_b.session.read(ref)
        assert (durable.live, durable.runtime_attached) == (False, False)
        assert service_b.session.state(durable).runtime is None
    print("✅ R2 root runtime feed：共享 Host 注册/observer 优先/关闭注销/"
          "durable 回退（无幽灵 feed）")


def test_live_feed_full_ring_replay_and_budget_boundaries():
    """2.1: 合法满 ring 重放/字节边界/自定义小 ring/重放后慢消费 lag。"""
    from deeparche.orch.service.live_feed import (
        LIVE_FEED_RING_MAX_EVENTS,
        LiveFeedError,
        LiveSessionFeed,
    )

    def _expect_feed_error(fn, code):
        try:
            fn()
        except LiveFeedError as exc:
            assert exc.code == code, (exc.code, exc.details)
            return exc
        raise AssertionError(f"期望 LiveFeedError({code})，但未抛出")

    # 1) 默认 512 满 ring 混合事件：after_live_seq=0 完整重放
    full = LiveSessionFeed("ses-full-ring", generation=1)
    assert LIVE_FEED_RING_MAX_EVENTS == 512
    for i in range(LIVE_FEED_RING_MAX_EVENTS):
        if i % 2:
            full.publish_ephemeral("text_delta", {"delta": f"e{i}"})
        else:
            full.publish_durable(
                seq=i + 1, kind="turn", payload={"i": i},
                event_id=f"evt-{i}", ts=f"t{i}")
    assert full.stats()["ring_count"] == 512
    assert full.latest_live_seq == 512
    assert full.earliest_live_seq == 1
    replay_full = full.subscribe(after_live_seq=0)
    got_full = [replay_full.next_event() for _ in range(512)]
    assert [e.live_seq for e in got_full] == list(range(1, 513))
    assert got_full[1].ephemeral is True
    assert got_full[2].ephemeral is False
    assert got_full[2].event_seq == 3
    replay_full.close()

    # 2) 满 ring 合法重放后下一事件仍受订阅预算约束 → 慢消费 lag/resync
    slow_full = full.subscribe(after_live_seq=0)
    full.publish_ephemeral("text_delta", {"delta": "after-full"})
    assert full.latest_live_seq == 513
    exc = _expect_feed_error(
        lambda: slow_full.next_event(), "resync_required")
    assert exc.details["reason"] == "slow_consumer"
    assert exc.details["lagged"] is True
    assert exc.details["dropped_live_seq"] == 513
    assert exc.details["after_live_seq"] == 0
    assert full.stats()["earliest_live_seq"] == 2
    slow_full.close()
    assert slow_full.next_event() is None

    # 3) 消费完满额重放后，下一条事件正常交付（队列恢复预算）
    replay_next = full.subscribe(after_live_seq=1)
    got_next = [replay_next.next_event() for _ in range(512)]
    assert [e.live_seq for e in got_next] == list(range(2, 514))
    full.publish_ephemeral("text_delta", {"delta": "after-drain"})
    assert replay_next.next_event().live_seq == 514
    replay_next.close()
    full.close("closed")

    # 4) 自定义小 ring/订阅上限：恰好上限接受、多一条拒绝、重放后慢消费
    small_ok = LiveSessionFeed(
        "ses-small-ok", generation=1, ring_max_events=5,
        subscriber_max_events=4)
    for i in range(4):
        small_ok.publish_ephemeral("text_delta", {"delta": str(i)})
    assert small_ok.stats()["ring_count"] == 4
    sub_ok = small_ok.subscribe(after_live_seq=0)
    assert [sub_ok.next_event().live_seq for _ in range(4)] == [1, 2, 3, 4]
    sub_ok.close()
    small_ok.close("closed")

    small_slow = LiveSessionFeed(
        "ses-small-slow", generation=1, ring_max_events=4,
        subscriber_max_events=4)
    for i in range(4):
        small_slow.publish_ephemeral("text_delta", {"delta": str(i)})
    sub_small = small_slow.subscribe(after_live_seq=0)
    assert [sub_small.next_event().live_seq for _ in range(4)] == [1, 2, 3, 4]
    sub_small.close()
    sub_small_slow = small_slow.subscribe(after_live_seq=0)
    small_slow.publish_ephemeral("text_delta", {"delta": "5"})
    exc = _expect_feed_error(
        lambda: sub_small_slow.next_event(), "resync_required")
    assert exc.details["reason"] == "slow_consumer"
    assert exc.details["lagged"] is True
    assert exc.details["dropped_live_seq"] == 5
    sub_small_slow.close()
    small_slow.close("closed")

    small_over = LiveSessionFeed(
        "ses-small-over", generation=1, ring_max_events=5,
        subscriber_max_events=4)
    for i in range(5):
        small_over.publish_ephemeral("text_delta", {"delta": str(i)})
    exc = _expect_feed_error(
        lambda: small_over.subscribe(after_live_seq=0), "resync_required")
    assert exc.details["reason"] == "replay_exceeds_subscriber_budget"
    assert exc.details["after_live_seq"] == 0
    assert exc.details["earliest_live_seq"] == 1
    assert exc.details["latest_live_seq"] == 5
    small_over.close("closed")

    # 5) 字节预算恰好上限接受；多 1 字节拒绝
    probe = LiveSessionFeed(
        "ses-byte-probe", generation=1, ring_max_events=8,
        ring_max_bytes=4096, subscriber_max_events=8,
        subscriber_max_bytes=4096)
    probe.publish_ephemeral("text_delta", {"delta": "z" * 10})
    ev_bytes = probe.stats()["ring_bytes"]
    assert ev_bytes > 0
    probe.close("closed")
    byte_ok = LiveSessionFeed(
        "ses-byte-ok", generation=1, ring_max_events=8,
        ring_max_bytes=ev_bytes, subscriber_max_events=8,
        subscriber_max_bytes=ev_bytes)
    byte_ok.publish_ephemeral("text_delta", {"delta": "z" * 10})
    assert byte_ok.stats()["ring_bytes"] == ev_bytes
    byte_sub = byte_ok.subscribe(after_live_seq=0)
    assert byte_sub.next_event().payload == {"delta": "z" * 10}
    byte_sub.close()
    byte_ok.close("closed")
    byte_over = LiveSessionFeed(
        "ses-byte-over", generation=1, ring_max_events=8,
        ring_max_bytes=ev_bytes, subscriber_max_events=8,
        subscriber_max_bytes=ev_bytes - 1)
    byte_over.publish_ephemeral("text_delta", {"delta": "z" * 10})
    assert byte_over.stats()["ring_count"] == 1
    exc = _expect_feed_error(
        lambda: byte_over.subscribe(after_live_seq=0), "resync_required")
    assert exc.details["reason"] == "replay_exceeds_subscriber_budget"
    byte_over.close("closed")
    print("✅ 2.1 满 ring 重放：512 混合完整重放/合法满额字节/自定义小 ring/"
          "多一条与多一字节拒绝/重放后下一事件慢消费 lag")


def test_live_feed_payload_snapshot_isolation_and_cost():
    """2.5a: 发布/交付/LiveEvent 深拷贝快照隔离、不可拷贝与大 payload 边界。"""
    from deeparche.orch.service.live_feed import (
        LIVE_FEED_RING_MAX_BYTES,
        LiveFeedError,
        LiveSessionFeed,
    )

    def _expect_feed_error(fn, code):
        try:
            fn()
        except LiveFeedError as exc:
            assert exc.code == code, (exc.code, exc.details)
            return exc
        raise AssertionError(f"期望 LiveFeedError({code})，但未抛出")

    expected = {
        "nested": {"items": [1, {"k": "v"}], "flags": [True]},
        "meta": {"name": "snap"},
    }
    feed = LiveSessionFeed("ses-snapshot", generation=1, ring_max_events=8)
    sub_a = feed.subscribe(after_live_seq=0)
    sub_b = feed.subscribe(after_live_seq=0)
    payload = {
        "nested": {"items": [1, {"k": "v"}], "flags": [True]},
        "meta": {"name": "snap"},
    }
    ev_pub = feed.publish_ephemeral("text_delta", payload)
    assert isinstance(ev_pub.payload, dict)
    payload["nested"]["items"].append("producer-original")
    payload["nested"]["flags"].append(False)
    ev_pub.payload["nested"]["items"].append("producer-returned")
    got_a = sub_a.next_event()
    got_b = sub_b.next_event()
    assert got_a.payload == expected
    assert got_b.payload == expected
    got_a.payload["nested"]["items"][1]["k"] = "mutated-a"
    got_a.payload["nested"]["items"].append("mutated-a")
    assert got_b.payload == expected
    replay_a = feed.subscribe(after_live_seq=0)
    replay_b = feed.subscribe(after_live_seq=0)
    replay_ev_a = replay_a.next_event()
    assert replay_ev_a.payload == expected
    replay_ev_a.payload["nested"]["items"].append("replay-mutated")
    assert replay_b.next_event().payload == expected

    dur_payload = {"turn": {"parts": [{"text": "hi"}]}}
    feed.publish_durable(
        seq=9, kind="turn", payload=dur_payload, event_id="e9", ts="t9")
    dur_payload["turn"]["parts"][0]["text"] = "changed"
    dur_a = sub_a.next_event()
    dur_b = sub_b.next_event()
    assert dur_a.payload == {"turn": {"parts": [{"text": "hi"}]}}
    assert dur_b.payload == {"turn": {"parts": [{"text": "hi"}]}}
    dur_a.payload["turn"]["parts"].append("dur-mutated")
    assert dur_b.payload == {"turn": {"parts": [{"text": "hi"}]}}
    replay_a.close()
    replay_b.close()
    sub_a.close()
    sub_b.close()
    feed.close("closed")

    class _Uncopyable:
        def __deepcopy__(self, memo):
            raise TypeError("no-deepcopy")

    nc_feed = LiveSessionFeed("ses-nocopy", generation=1)
    nc_sub = nc_feed.subscribe(after_live_seq=0)
    try:
        nc_feed.publish_ephemeral(
            "text_delta", {"bad": _Uncopyable()})
        raise AssertionError("不可拷贝 payload 必须 fail-visible")
    except TypeError as exc:
        assert "深拷贝" in str(exc), str(exc)
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(f"不可拷贝 payload 异常类型不明确: {exc!r}")
    assert nc_feed.latest_live_seq == 0
    assert nc_feed.stats()["ring_count"] == 0
    nc_feed.publish_ephemeral("text_delta", {"ok": 1})
    assert nc_sub.next_event().payload == {"ok": 1}
    nc_sub.close()
    nc_feed.close("closed")

    big = LiveSessionFeed("ses-bigpayload", generation=1)
    big_sub = big.subscribe(after_live_seq=0)
    big_payload = {"blob": "x" * LIVE_FEED_RING_MAX_BYTES}
    ev_big = big.publish_ephemeral("text_delta", big_payload)
    assert isinstance(ev_big.payload, dict)
    assert len(ev_big.payload["blob"]) == LIVE_FEED_RING_MAX_BYTES
    assert big.stats()["ring_count"] == 0
    assert big.stats()["ring_bytes"] == 0
    assert big.earliest_live_seq == 2
    assert big.latest_live_seq == 1
    exc = _expect_feed_error(lambda: big_sub.next_event(), "resync_required")
    assert exc.details["reason"] == "slow_consumer"
    assert exc.details["lagged"] is True
    assert exc.details["dropped_live_seq"] == 1
    exc = _expect_feed_error(
        lambda: big.subscribe(after_live_seq=0), "resync_required")
    assert exc.details["reason"] == "cursor_expired"
    big_sub.close()
    big.close("closed")

    c_feed = LiveSessionFeed(
        "ses-copy-cost", generation=1, ring_max_events=512,
        subscriber_max_events=512)
    c_sub = c_feed.subscribe(after_live_seq=0)
    nested = {
        "n": {"items": [1, 2, {"k": "v"}]},
        "flags": [True, False],
        "text": "x" * 64,
    }
    t0 = time.perf_counter()
    for _ in range(256):
        c_feed.publish_ephemeral("text_delta", nested)
    publish_ms = (time.perf_counter() - t0) * 1000.0
    t1 = time.perf_counter()
    for _ in range(256):
        got = c_sub.next_event()
        assert got.payload["n"]["items"][2]["k"] == "v"
    deliver_ms = (time.perf_counter() - t1) * 1000.0
    print(f"收益测量 live_feed payload deepcopy: 256 nested events "
          f"publish(含输入+返回快照)={publish_ms:.3f}ms "
          f"delivery(每订阅快照)={deliver_ms:.3f}ms")
    c_sub.close()
    c_feed.close("closed")
    print("✅ 2.5a payload 深拷贝：生产者/订阅者/多订阅/replay/durable 隔离/"
          "不可拷贝 fail-visible/超大 payload 可见裁剪与慢消费/成本记录")


def test_live_feed_subscription_close_terminal_semantics():
    """2.5b: 显式 close 清 terminal/队列后 next_event None；未 close 仍报错。"""
    from deeparche.orch.service.live_feed import (
        LiveFeedError,
        LiveSessionFeed,
    )

    def _expect_feed_error(fn, code):
        try:
            fn()
        except LiveFeedError as exc:
            assert exc.code == code, (exc.code, exc.details)
            return exc
        raise AssertionError(f"期望 LiveFeedError({code})，但未抛出")

    # 1) 排队事件显式 close：清队列、next None、delivered_live_seq 不变
    feed = LiveSessionFeed("ses-close-queue", generation=1)
    sub = feed.subscribe(after_live_seq=0)
    feed.publish_ephemeral("text_delta", {"delta": "1"})
    feed.publish_ephemeral("text_delta", {"delta": "2"})
    assert sub.delivered_live_seq == 0
    sub.close()
    assert sub.closed is True
    assert sub.next_event() is None
    assert sub.delivered_live_seq == 0
    assert feed.stats()["subscriber_count"] == 0
    sub.close()
    assert sub.next_event() is None
    feed.close("closed")

    # 2) 未 close 的慢消费 terminal error 仍抛出；显式 close 后返回 None
    lag_feed = LiveSessionFeed(
        "ses-close-lag", generation=1, ring_max_events=8,
        subscriber_max_events=1)
    lag_sub = lag_feed.subscribe(after_live_seq=0)
    lag_feed.publish_ephemeral("text_delta", {"delta": "a"})
    lag_feed.publish_ephemeral("text_delta", {"delta": "b"})
    for _ in range(2):
        exc = _expect_feed_error(
            lambda: lag_sub.next_event(), "resync_required")
        assert exc.details["reason"] == "slow_consumer"
        assert exc.details["lagged"] is True
        assert exc.details["dropped_live_seq"] == 2
    lag_sub.close()
    assert lag_sub.next_event() is None
    assert lag_sub.delivered_live_seq == 0
    lag_feed.close("closed")

    # 3) 未 close 的 stale_generation 仍抛出；显式 close 后返回 None
    stale_feed = LiveSessionFeed("ses-close-stale", generation=3)
    stale_sub = stale_feed.subscribe(after_live_seq=0)
    stale_feed.publish_ephemeral("text_delta", {"delta": "x"})
    stale_feed.close("stale_generation")
    exc = _expect_feed_error(
        lambda: stale_sub.next_event(), "stale_generation")
    assert exc.details["reason"] == "stale_generation"
    stale_sub.close()
    assert stale_sub.next_event() is None
    assert stale_sub.delivered_live_seq == 0

    # 4) 正常 feed close 仍先 drain 队列再 None；close 前后 delivered 语义
    drain_feed = LiveSessionFeed("ses-close-drain", generation=1)
    drain_sub = drain_feed.subscribe(after_live_seq=0)
    drain_feed.publish_ephemeral("text_delta", {"delta": "queued"})
    drain_feed.close("closed")
    ev = drain_sub.next_event()
    assert ev is not None and ev.live_seq == 1
    assert drain_sub.delivered_live_seq == 1
    assert drain_sub.next_event() is None
    drain_sub.close()
    drain_sub.close()
    assert drain_sub.next_event() is None
    assert drain_sub.delivered_live_seq == 1
    print("✅ 2.5b 订阅 close：显式 close 清 terminal/队列后 None/"
          "未 close 慢消费与 stale 仍可见/正常 drain 与 delivered_live_seq "
          "不变/幂等")


class _CancelGateQueue(_FakeQueue):
    """Worker 停在 finish_gate；取消结果读本 turn token 的 flag（非共享）。"""

    def __init__(self, runtime=None) -> None:
        super().__init__(runtime)
        self.started = threading.Event()
        self.finish_gate = threading.Event()

    def process_until(self, item_id, *, timeout=None, drain=False):
        self.processed.append((item_id, timeout, drain))
        runtime = self.runtime
        payload = runtime.last_payload if runtime is not None else None
        if payload is not None:
            callback = payload.get("on_event")
            if callback is not None:
                for event in runtime.stream_events:
                    callback(event)
        self.started.set()
        self.finish_gate.wait(5.0)
        flag = (payload or {}).get("_turn_cancel_flag")
        cancelled = bool(flag is not None and flag.is_set())
        return SimpleNamespace(
            final_content="fake-cancelled" if cancelled else "fake-ok",
            reasoning_text="r", cancelled=cancelled,
            abort_reason=None, dropped=0)


class _CancelGateClaimQueue(_CancelGateQueue):
    """turn.drive 可控阻塞队列（claim_head/process_claimed 最小桩）。"""

    def __init__(self, runtime=None) -> None:
        super().__init__(runtime)
        self.in_flight_item = None
        self.claimed: list[str] = []

    def claim_head(self, item_id):
        self.claimed.append(str(item_id))
        payload = dict(
            (self.runtime.last_payload or {}) if self.runtime else {})
        return SimpleNamespace(
            accepted=True, item_id=str(item_id),
            ts="2026-12-29T00:00:00Z", kind="user_text",
            error="", reason="",
            _item=SimpleNamespace(payload=payload))

    def abandon_claim(self, claim):
        return None

    def process_claimed(self, claim, *, drain=False):
        payload = claim._item.payload
        if self.runtime is not None:
            self.runtime.last_payload = payload
        self.started.set()
        self.finish_gate.wait(5.0)
        flag = payload.get("_turn_cancel_flag")
        cancelled = bool(flag is not None and flag.is_set())
        return SimpleNamespace(
            final_content="fake-cancelled" if cancelled else "fake-ok",
            reasoning_text="r", cancelled=cancelled,
            abort_reason=None, dropped=0)


class _CancelGateRuntime(_FakeRuntime):
    """可控 runtime.cancel（阻塞/hook/背景任务模拟）+ 可控 worker gate。"""

    def __init__(self, ref, generation: int = 2, *,
                 queue_cls=_CancelGateQueue) -> None:
        super().__init__(ref, generation)
        self.input_queue = queue_cls(self)
        self.cancel_entered = threading.Event()
        self.cancel_release = threading.Event()
        self.cancel_blocks = False
        self.cancel_hook = None
        self.background_on_cancel = False
        self.background_running = False
        self.background_release = threading.Event()

    def cancel(self):
        self.cancelled += 1
        hook = self.cancel_hook
        if hook is not None:
            hook()
        if self.background_on_cancel:
            self.background_running = True

            def _background() -> None:
                self.background_release.wait(5.0)
                self.background_running = False

            threading.Thread(target=_background, daemon=True).start()
        self.cancel_entered.set()
        if self.cancel_blocks:
            self.cancel_release.wait(5.0)
        self.cancel_event.set()


def _cancel_gate_service(work: str, queue_cls=_CancelGateQueue):
    runtimes: list[_CancelGateRuntime] = []

    def _factory(ref: SessionRef, *, restore: bool = False):
        runtime = _CancelGateRuntime(
            ref, generation=2, queue_cls=queue_cls)
        runtimes.append(runtime)
        return runtime

    return HarnessService(work, runtime_factory=_factory), runtimes


def _open_cancel_gate(work: str, sid: str, queue_cls=_CancelGateQueue):
    service, runtimes = _cancel_gate_service(work, queue_cls)
    _seed(work, sid)
    handle = service.session.open(
        SessionRef(work, sid, 0), owner_id=f"u-{sid}")
    return service, handle, runtimes[-1]


def test_driver_gate_token_cancel_race_stream_and_drive():
    """REPORT-001063：旧 token 定向取消期间释放/新 driver 不误取消/误等。"""
    with scoped_user_config(prefix="harness_gate_race_home_"):
        for label, use_drive in (("stream", False), ("drive", True)):
            work = _work(f"harness_gate_race_{label}_")
            queue_cls = _CancelGateClaimQueue if use_drive else _CancelGateQueue
            service, handle, runtime = _open_cancel_gate(
                work, f"ses_gate_{label}", queue_cls)
            runtime.cancel_blocks = True
            if use_drive:
                created = service.queue.create(handle, "user_text", "old")
                assert created.accepted
                handle_obj = service.turn.drive(handle, created.item_id)
            else:
                handle_obj = service.turn.stream(handle, "old")
            assert runtime.input_queue.started.wait(5.0)
            assert service.turn.status(handle).driver is not None
            old_token = service._driver_leases[
                service._driver_key(runtime)]["token"]
            close_thread = threading.Thread(
                target=handle_obj.close, daemon=True)
            close_thread.start()
            assert runtime.cancel_entered.wait(5.0), label
            assert service.turn.status(handle).driver["state"] == "retiring"
            # 旧 worker 在 runtime.cancel 仍阻塞时释放旧 token
            runtime.input_queue.finish_gate.set()
            assert service.turn.wait_settled(handle, timeout=5.0), label
            assert service.turn.status(handle).driver is None
            # 新 driver acquire 必须被 per-runtime gate 阻挡到 cancel 完成
            runtime.input_queue.finish_gate.clear()
            runtime.input_queue.started.clear()
            box: dict = {}

            def _start_new() -> None:
                try:
                    box["stream"] = service.turn.stream(handle, "new")
                except BaseException as exc:              # noqa: BLE001
                    box["error"] = exc

            new_thread = threading.Thread(target=_start_new, daemon=True)
            new_thread.start()
            time.sleep(0.05)
            assert new_thread.is_alive(), (
                f"{label}: 旧取消未完成前新 driver 不得 acquire")
            assert service.turn.status(handle).driver is None
            runtime.cancel_release.set()
            close_thread.join(timeout=5.0)
            assert not close_thread.is_alive(), label
            new_thread.join(timeout=5.0)
            assert not new_thread.is_alive(), label
            assert "error" not in box, box
            new_stream = box["stream"]
            assert runtime.input_queue.started.wait(5.0), label
            status = service.turn.status(handle).driver
            assert status is not None and status["state"] == "running", status
            new_token = service._driver_leases[
                service._driver_key(runtime)]["token"]
            assert new_token != old_token
            assert runtime.cancelled == 1, (label, runtime.cancelled)
            runtime.input_queue.finish_gate.set()
            assert list(new_stream) == []
            assert new_stream.result is not None
            assert new_stream.result.cancelled is False, new_stream.result
            assert service.turn.wait_settled(handle, timeout=5.0)
            assert service._driver_gates == {}, service._driver_gates
            service.session.close(handle)
    print("✅ REPORT-001063 根修：stream.close/_TurnDrive.close 旧 token 取消"
          "竞态（gate 阻塞新 acquire；新 driver 不误取消/不误等；无泄漏）")


def test_driver_gate_turn_cancel_holder_and_no_holder_race():
    """token=None turn.cancel：有 holder 竞态 + 无 holder 仍 runtime.cancel。"""
    with scoped_user_config(prefix="harness_gate_turn_home_"):
        # A) holder 存在：旧取消期间旧 token 释放，新 driver 不误取消
        work = _work("harness_gate_turn_holder_")
        service, handle, runtime = _open_cancel_gate(
            work, "ses_gate_turn_holder")
        runtime.cancel_blocks = True
        old_stream = service.turn.stream(handle, "old")
        assert runtime.input_queue.started.wait(5.0)
        cancel_thread = threading.Thread(
            target=lambda: service.turn.cancel(handle), daemon=True)
        cancel_thread.start()
        assert runtime.cancel_entered.wait(5.0)
        assert service.turn.status(handle).driver["state"] == "retiring"
        runtime.input_queue.finish_gate.set()
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service.turn.status(handle).driver is None
        runtime.input_queue.finish_gate.clear()
        runtime.input_queue.started.clear()
        box: dict = {}

        def _start_new() -> None:
            try:
                box["stream"] = service.turn.stream(handle, "new")
            except BaseException as exc:                  # noqa: BLE001
                box["error"] = exc

        new_thread = threading.Thread(target=_start_new, daemon=True)
        new_thread.start()
        time.sleep(0.05)
        assert new_thread.is_alive(), "turn.cancel 未完成前新 driver 不得 acquire"
        assert service.turn.status(handle).driver is None
        runtime.cancel_release.set()
        cancel_thread.join(timeout=5.0)
        assert not cancel_thread.is_alive()
        new_thread.join(timeout=5.0)
        assert not new_thread.is_alive()
        assert "error" not in box, box
        new_stream = box["stream"]
        assert runtime.input_queue.started.wait(5.0)
        assert service.turn.status(handle).driver["state"] == "running"
        assert runtime.cancelled == 1
        runtime.input_queue.finish_gate.set()
        assert list(new_stream) == []
        assert new_stream.result is not None
        assert new_stream.result.cancelled is False
        old_stream.close()
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service._driver_gates == {}
        service.session.close(handle)

    with scoped_user_config(prefix="harness_gate_none_home_"):
        # B) 无 holder：turn.cancel 仍在 gate 内调 runtime.cancel，新 driver 等 gate
        work = _work("harness_gate_turn_none_")
        service, handle, runtime = _open_cancel_gate(
            work, "ses_gate_turn_none")
        runtime.cancel_blocks = True
        assert service.turn.status(handle).driver is None
        cancel_thread = threading.Thread(
            target=lambda: service.turn.cancel(handle), daemon=True)
        cancel_thread.start()
        assert runtime.cancel_entered.wait(5.0)
        assert runtime.cancelled == 1, "无 holder token=None 仍须调 runtime.cancel"
        runtime.input_queue.finish_gate.clear()
        runtime.input_queue.started.clear()
        box = {}

        def _start_new() -> None:
            try:
                box["stream"] = service.turn.stream(handle, "new")
            except BaseException as exc:                  # noqa: BLE001
                box["error"] = exc

        new_thread = threading.Thread(target=_start_new, daemon=True)
        new_thread.start()
        time.sleep(0.05)
        assert new_thread.is_alive(), "无 holder 取消未完成前新 driver 不得 acquire"
        assert service.turn.status(handle).driver is None
        runtime.cancel_release.set()
        cancel_thread.join(timeout=5.0)
        assert not cancel_thread.is_alive()
        new_thread.join(timeout=5.0)
        assert not new_thread.is_alive()
        assert "error" not in box, box
        new_stream = box["stream"]
        assert runtime.input_queue.started.wait(5.0)
        assert runtime.cancelled == 1
        runtime.input_queue.finish_gate.set()
        assert list(new_stream) == []
        assert new_stream.result is not None
        assert new_stream.result.cancelled is False
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service._driver_gates == {}
        service.session.close(handle)
    print("✅ token=None turn.cancel：有 holder 竞态不误伤新 driver；"
          "无 holder 仍 gate 内 runtime.cancel 且新 driver 等 gate")


def test_driver_gate_isolation_lifecycle_reentry_and_cleanup():
    """per-runtime gate 隔离/生命周期串行化/无回入/清理。"""
    with scoped_user_config(prefix="harness_gate_iso_home_"):
        work = _work("harness_gate_iso_")
        runtimes: dict[str, _CancelGateRuntime] = {}

        def _factory(ref: SessionRef, *, restore: bool = False):
            runtime = _CancelGateRuntime(ref, generation=2)
            runtimes[str(ref.session_id)] = runtime
            return runtime

        service = HarnessService(work, runtime_factory=_factory)
        _seed(work, "ses_gate_a")
        _seed(work, "ses_gate_b")
        handle_a = service.session.open(
            SessionRef(work, "ses_gate_a", 0), owner_id="u-a")
        handle_b = service.session.open(
            SessionRef(work, "ses_gate_b", 0), owner_id="u-b")
        runtime_a = runtimes["ses_gate_a"]
        runtime_b = runtimes["ses_gate_b"]
        runtime_b.input_queue.finish_gate.set()
        runtime_a.cancel_blocks = True
        stream_a = service.turn.stream(handle_a, "slow-a")
        assert runtime_a.input_queue.started.wait(5.0)
        cancel_thread = threading.Thread(
            target=lambda: service.turn.cancel(handle_a), daemon=True)
        cancel_thread.start()
        assert runtime_a.cancel_entered.wait(5.0)

        # 隔离：A 慢取消不阻塞 B acquire/run
        t0 = time.perf_counter()
        result_b = service.turn.run(handle_b, "fast-b")
        elapsed_b = (time.perf_counter() - t0) * 1000.0
        assert result_b.final_content == "fake-ok"
        assert elapsed_b < 1000.0, elapsed_b
        assert runtime_b.cancelled == 0

        # A 生命周期 guard/mutation 在 cancel 未完成时保持 turn_busy(retiring)
        exc = _assert_error(
            lambda: service.session.close(handle_a), "turn_busy")
        assert exc.details.get("method") == "session.close", exc.details
        assert exc.details.get("state") == "retiring", exc.details
        assert exc.details.get("retiring") is True, exc.details
        assert runtime_a.closed == 0
        assert service._host.get(handle_a.session_ref) is runtime_a
        exc = _assert_error(
            lambda: service.session.fork(handle_a), "turn_busy")
        assert exc.details.get("method") == "session.fork", exc.details
        assert runtime_a.forked == []
        exc = _assert_error(
            lambda: service.workspace.use(work, handle=handle_a),
            "turn_busy")
        assert exc.details.get("method") == "workspace.use", exc.details
        assert runtime_a.reloaded == []

        # 旧 worker 释放后，cancel 仍阻塞时生命周期 mutation 不得关闭 runtime
        runtime_a.input_queue.finish_gate.set()
        assert service.turn.wait_settled(handle_a, timeout=5.0)
        close_box: dict = {}

        def _close_a() -> None:
            try:
                service.session.close(handle_a)
            except BaseException as exc:                  # noqa: BLE001
                close_box["error"] = exc

        close_thread = threading.Thread(target=_close_a, daemon=True)
        close_thread.start()
        time.sleep(0.05)
        assert close_thread.is_alive(), (
            "runtime.cancel 完成前不得把 driver 视为空闲而关闭 runtime")
        assert runtime_a.closed == 0
        runtime_a.cancel_release.set()
        cancel_thread.join(timeout=5.0)
        assert not cancel_thread.is_alive()
        close_thread.join(timeout=5.0)
        assert not close_thread.is_alive()
        assert "error" not in close_box, close_box
        assert runtime_a.closed == 1
        stream_a.close()

        # 无回入：runtime.cancel 内重入 _driver_lock（状态投影）不死锁
        runtime_b.cancel_hook = lambda: service.turn.status(handle_b)
        assert service.turn.cancel_and_wait(handle_b, timeout=1.0) is True
        assert runtime_b.cancelled == 1
        assert service._driver_gates == {}
        service.session.close(handle_b)
        assert runtime_b.closed == 1
        assert service._driver_gates == {}

    with scoped_user_config(prefix="harness_gate_conc_home_"):
        # 并发 gate 使用：串行、无重复创建/无泄漏/无死锁
        work = _work("harness_gate_conc_")
        service, handle, runtime = _open_cancel_gate(
            work, "ses_gate_conc")
        runtime.cancel_hook = lambda: service.turn.status(handle)
        results: list[bool] = []

        def _worker() -> None:
            results.append(service.turn.cancel_and_wait(handle, timeout=2.0))

        threads = [threading.Thread(target=_worker, daemon=True)
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
            assert not thread.is_alive()
        assert results == [True] * 8, results
        assert runtime.cancelled == 8, runtime.cancelled
        assert service._driver_gates == {}, service._driver_gates
        service.session.close(handle)
    print("✅ per-runtime gate：A 慢取消不阻塞 B acquire；生命周期在 cancel "
          "完成前 fail-visible/不放行；runtime.cancel 重入 _driver_lock 不死锁；"
          "并发无泄漏")


def test_cancel_and_wait_semantics_a_timeout_and_validation():
    """cancel_and_wait：controller-only/校验/无活跃语义 A/False/True。"""
    with scoped_user_config(prefix="harness_cw_home_"):
        work = _work("harness_cw_")
        service, handle, runtime = _open_cancel_gate(work, "ses_cw")
        ref = SessionRef(work, "ses_cw", 0)

        # timeout 校验同 wait_settled（bool/负值/非数字 invalid_argument）
        for bad in (True, False, -1, -0.5, "1", object()):
            exc = _assert_error(
                lambda b=bad: service.turn.cancel_and_wait(
                    handle, timeout=b), "invalid_argument")
            assert "timeout" in exc.message, exc.message

        # controller-only / 只读 / observer / 伪造句柄 fail-visible
        live = service.session.read(ref)
        _assert_error(
            lambda: service.turn.cancel_and_wait(live), "read_only")
        durable = SessionReadHandle(ref)
        _assert_error(
            lambda: service.turn.cancel_and_wait(durable), "read_only")
        observer = service.attachment.attach(handle, "observer")
        observer_handle = SessionHandle(
            session_ref=handle.session_ref, attachment=observer,
            owner_id=handle.owner_id, lease_id=handle.lease_id)
        _assert_error(
            lambda: service.turn.cancel_and_wait(observer_handle),
            "permission_denied")
        _assert_error(
            lambda: service.turn.cancel_and_wait(SimpleNamespace()),
            "invalid_argument")

        # 无活跃语义 A：gate 内 runtime.cancel 清后台；True；不等后台任务
        assert service.turn.status(handle).driver is None
        runtime.background_on_cancel = True
        t0 = time.perf_counter()
        assert service.turn.cancel_and_wait(handle, timeout=0.0) is True
        assert (time.perf_counter() - t0) < 1.0
        assert runtime.cancelled == 1
        assert runtime.background_running is True, "wait 只等 driver 不等后台"
        runtime.background_release.set()
        assert service.turn.status(handle).driver is None
        assert service._driver_gates == {}

        # 有 holder：timeout 到期 False（仍 retiring 不伪造）
        runtime.background_on_cancel = False
        runtime.input_queue.finish_gate.clear()
        runtime.input_queue.started.clear()
        stream = service.turn.stream(handle, "slow")
        assert runtime.input_queue.started.wait(5.0)
        assert service.turn.cancel_and_wait(handle, timeout=0.05) is False
        assert runtime.cancelled == 2
        status = service.turn.status(handle)
        assert status.driver == {
            "kind": "stream", "item_id": "in-1", "state": "retiring"}
        assert stream.result is None
        assert service.turn.wait_settled(handle, timeout=0.05) is False
        exc = _assert_error(
            lambda: service.session.close(handle), "turn_busy")
        assert exc.details.get("state") == "retiring"
        assert runtime.closed == 0

        # 等待该 token settle -> True；成功后生命周期闸放行
        box: dict = {}

        def _wait_settle() -> None:
            try:
                box["ok"] = service.turn.cancel_and_wait(
                    handle, timeout=5.0)
            except BaseException as exc:                  # noqa: BLE001
                box["error"] = exc

        wait_thread = threading.Thread(target=_wait_settle, daemon=True)
        wait_thread.start()
        time.sleep(0.05)
        assert wait_thread.is_alive(), "holder 未 settle 前 cancel_and_wait 不得返回"
        assert service.turn.status(handle).driver["state"] == "retiring"
        runtime.input_queue.finish_gate.set()
        wait_thread.join(timeout=5.0)
        assert not wait_thread.is_alive()
        assert "error" not in box, box
        assert box.get("ok") is True, box
        assert runtime.cancelled == 3, runtime.cancelled
        assert service.turn.status(handle).driver is None
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert stream.result is not None and stream.result.cancelled is True
        assert service._driver_gates == {}
        service.session.close(handle)
        assert runtime.closed == 1
    print("✅ cancel_and_wait：controller-only/timeout 校验/无活跃语义 A"
          "（runtime.cancel + True + 不等后台）/timeout False 仍 retiring/"
          "settle True 且生命周期放行")


def test_cancel_and_wait_token_scope_new_driver_not_cancelled_or_waited():
    """cancel_and_wait token-scoped：旧 token settle 后新 driver 不被误等/取消。"""
    with scoped_user_config(prefix="harness_cw_token_home_"):
        work = _work("harness_cw_token_")
        service, handle, runtime = _open_cancel_gate(
            work, "ses_cw_token")
        old_stream = service.turn.stream(handle, "old")
        assert runtime.input_queue.started.wait(5.0)
        key = service._driver_key(runtime)
        old_token = service._driver_leases[key]["token"]
        waiter_entered = threading.Event()
        waiter_release = threading.Event()

        def _blocking_waiter() -> None:
            waiter_entered.set()
            waiter_release.wait(5.0)

        # spinner waiter：cancel_and_wait 释放 gate 后、wait token 前停住
        service._bind_driver_waiter(runtime, old_token, _blocking_waiter)
        box: dict = {}

        def _cancel_wait() -> None:
            try:
                box["ok"] = service.turn.cancel_and_wait(
                    handle, timeout=5.0)
            except BaseException as exc:                  # noqa: BLE001
                box["error"] = exc

        wait_thread = threading.Thread(target=_cancel_wait, daemon=True)
        wait_thread.start()
        assert waiter_entered.wait(5.0), (
            "waiter 必须在释放 gate 后调用（此处不应仍持 gate）")
        assert runtime.cancelled == 1

        # 旧 worker 释放旧 token；新 driver 立即 acquire（gate 未被 waiter 持有）
        runtime.input_queue.finish_gate.set()
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service.turn.status(handle).driver is None
        runtime.input_queue.finish_gate.clear()
        runtime.input_queue.started.clear()
        new_stream = service.turn.stream(handle, "new")
        assert runtime.input_queue.started.wait(5.0)
        new_token = service._driver_leases[key]["token"]
        assert new_token != old_token
        status = service.turn.status(handle).driver
        assert status is not None and status["state"] == "running", status

        # 释放 waiter：cancel_and_wait 立即按旧 token 判 settle -> True，
        # 不等待/不取消新 driver
        waiter_release.set()
        wait_thread.join(timeout=5.0)
        assert not wait_thread.is_alive()
        assert "error" not in box, box
        assert box.get("ok") is True, box
        assert runtime.cancelled == 1, runtime.cancelled
        status = service.turn.status(handle).driver
        assert status is not None and status["state"] == "running", status
        assert service._driver_leases[key]["token"] == new_token
        assert new_stream.result is None and new_stream.cancelled is False

        runtime.input_queue.finish_gate.set()
        assert list(new_stream) == []
        assert new_stream.result is not None
        assert new_stream.result.cancelled is False
        old_stream.close()
        assert service.turn.wait_settled(handle, timeout=5.0)
        assert service._driver_gates == {}
        service.session.close(handle)
    print("✅ cancel_and_wait token-scoped：释放 gate 后 waiter；旧 token "
          "settle 而新 driver 运行中仍立即 True，不误等/不误取消新 driver")


def test_ephemeral_from_event_display_and_raw_stream_event_parity():
    """OUT-000896：DisplayEvent/raw StreamEvent 共用唯一 ephemeral 映射。"""
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.orch.service import (
        TYPE_COMPACTION,
        TYPE_CONFIRM_REQUEST,
        TYPE_ERROR,
        TYPE_REASONING,
        TYPE_REASONING_END,
        TYPE_TOOL_CALL,
        TYPE_TOOL_RESULT,
        TYPE_WARN,
    )
    from deeparche.orch.service.events import ephemeral_from_event

    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_TEXT, delta="hi", first_chunk=True)) == (
            "text_delta", {"delta": "hi", "first_chunk": True})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_TEXT, delta="hi", first_chunk=False)) == (
            "text_delta", {"delta": "hi", "first_chunk": False})
    assert ephemeral_from_event(_SE(type="text", delta="hi")) == (
        "text_delta", {"delta": "hi"})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_REASONING, delta="think")) == (
            "reasoning_delta", {"delta": "think"})
    assert ephemeral_from_event(_SE(type="reasoning", delta="think")) == (
        "reasoning_delta", {"delta": "think"})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_REASONING_END)) == ("reasoning_end", {})
    assert ephemeral_from_event(_SE(type="reasoning_end")) is None

    raw_args = {"a": 1}
    expected_call = ("tool_progress", {
        "phase": "call", "tool_name": "read", "tool_call_id": "c1",
        "tool_arguments": {"a": 1},
    })
    raw_call = _SE(
        type="tool_call", tool_name="read", tool_call_id="c1",
        tool_arguments=raw_args,
        tool_call={"id": "legacy", "name": "wrong",
                   "arguments": {"legacy": True}})
    mapped_raw_call = ephemeral_from_event(raw_call)
    assert mapped_raw_call == expected_call
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_TOOL_CALL, tool_name="read", tool_call_id="c1",
        tool_arguments=raw_args)) == expected_call
    raw_args["a"] = 2
    assert mapped_raw_call[1]["tool_arguments"] == {"a": 1}
    assert ephemeral_from_event(_SE(
        type="tool_call", tool_name="read", tool_call_id="c1",
        tool_arguments="not-a-dict")) == (
            "tool_progress", {
                "phase": "call", "tool_name": "read",
                "tool_call_id": "c1", "tool_arguments": {}})

    expected_result = ("tool_progress", {
        "phase": "result", "tool_name": "read", "tool_call_id": "c1",
        "tool_result": "ok", "tool_status": "ok", "error_code": "",
        "duration_ms": 12,
    })
    assert ephemeral_from_event(_SE(
        type="tool_result", tool_name="read", tool_call_id="c1",
        tool_result="ok", tool_status="ok", duration_ms=12)) == expected_result
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_TOOL_RESULT, tool_name="read", tool_call_id="c1",
        tool_result="ok", tool_status="ok", duration_ms=12)) == expected_result
    assert ephemeral_from_event(_SE(
        type="tool_result", tool_name="read", tool_call_id="c1",
        tool_result="ok", tool_status="ok",
        duration_ms=None))[1]["duration_ms"] is None

    expected_confirm = ("approval_request", {
        "request_id": "rq", "tool_name": "read", "tool_call_id": "c1",
        "args_hash": "h", "reason": "need", "tool_arguments": {"a": 1},
    })
    assert ephemeral_from_event(_SE(
        type="confirm_request", request_id="rq", tool_name="read",
        tool_call_id="c1", args_hash="h", reason="need",
        tool_arguments={"a": 1})) == expected_confirm
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_CONFIRM_REQUEST, request_id="rq", tool_name="read",
        tool_call_id="c1", args_hash="h", reason="need",
        tool_arguments={"a": 1})) == expected_confirm

    assert ephemeral_from_event(_SE(
        type="compaction", delta="end", extra={"summary": "s"})) == (
            "compaction", {"stage": "end", "extra": {"summary": "s"}})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_COMPACTION, delta="end", extra={"summary": "s"})) == (
            "compaction", {"stage": "end", "extra": {"summary": "s"}})
    assert ephemeral_from_event(_SE(
        type="warn", delta="careful", extra={"k": 1})) == (
            "warn", {"message": "careful", "extra": {"k": 1}})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_WARN, delta="careful", extra={"k": 1})) == (
            "warn", {"message": "careful", "extra": {"k": 1}})
    assert ephemeral_from_event(_SE(type="error", delta="boom")) == (
        "error", {"message": "boom"})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_ERROR, delta="boom")) == ("error", {"message": "boom"})

    assert ephemeral_from_event(_SE(
        type="done", finish_reason="stop",
        extra={"abort_reason": ""})) == (
            "done", {"finish_reason": "stop", "abort_reason": ""})
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_DONE, extra={"finish_reason": "stop",
                               "abort_reason": ""})) == (
            "done", {"finish_reason": "stop", "abort_reason": ""})
    assert ephemeral_from_event(_SE(
        type="done", finish_reason="stop",
        extra={"abort_reason": "llm_error"})) == (
            "done", {"finish_reason": "stop", "abort_reason": "llm_error"})
    assert ephemeral_from_event(_SE(
        type="done", finish_reason="stop",
        extra={"finish_reason": "length"})) == (
            "done", {"finish_reason": "length", "abort_reason": ""})

    expected_step = ("step_ready", {
        "step_id": "evt:0", "step_index": 0,
        "assistant_event_id": "evt", "turn_id": None,
    })
    assert ephemeral_from_event(_SE(
        type="step_ready",
        extra={"step_id": "evt:0", "step_index": 0,
               "assistant_event_id": "evt", "turn_id": None})) == (
            expected_step)
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_STEP_READY, step_id="evt:0", step_index=0,
        assistant_event_id="evt", turn_id=None)) == expected_step
    expected_step_turn = ("step_ready", {
        "step_id": "evt:1", "step_index": 1,
        "assistant_event_id": "evt", "turn_id": "evt",
    })
    assert ephemeral_from_event(_SE(
        type="step_ready",
        extra={"step_id": "evt:1", "step_index": 1,
               "assistant_event_id": "evt", "turn_id": "evt"})) == (
            expected_step_turn)
    assert ephemeral_from_event(DisplayEvent(
        type=TYPE_STEP_READY, step_id="evt:1", step_index=1,
        assistant_event_id="evt", turn_id="evt")) == expected_step_turn

    for ev in (
        _SE(type="usage"), _SE(type="tool_result_rewrite"),
        _SE(type="unknown"), DisplayEvent(type="usage"),
        DisplayEvent(type="tool_result_rewrite"),
        DisplayEvent(type="unknown"),
    ):
        assert ephemeral_from_event(ev) is None
    print("✅ ephemeral_from_event：DisplayEvent/raw StreamEvent 双形态一致"
          "（text first_chunk 区分/tool_call 直接字段/tool_result duration_ms/"
          "confirm/compaction/warn/error/done extra 优先/step_ready 回退/未知"
          "返回 None）")


def test_r2_child_live_feed_tool_progress_call_result_mapping():
    """OUT-000896：child event.follow 收到完整 tool_progress call/result。"""
    from deeparche.core.types import StreamEvent as _SE
    from deeparche.orch.service import TYPE_TOOL_CALL, TYPE_TOOL_RESULT
    from deeparche.orch.service.events import ephemeral_from_event

    class _ToolLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                self.started.set()
                yield _SE(type="text", delta="child-before-tool")
                yield _SE(type="tool_call", tool_call={
                    "id": "call_r2_read", "name": "read",
                    "arguments": {"path": "child_read_fixture.txt"}})
                yield _SE(type="done",
                          usage=Usage(input_tokens=1, output_tokens=1))
                return
            self.release.wait(10)
            yield _SE(type="text", delta="child-after-tool")
            yield _SE(type="done", content="child-after-tool",
                      finish_reason="stop")

    llm = _ToolLLM()
    with _r2_product_env(llm) as env:
        work = env.work
        rt = env.rt
        service_b = env.service_b
        Path(work, "child_read_fixture.txt").write_text(
            "child-tool-ok", encoding="utf-8")
        mgr = rt._subagent_mgr
        assert mgr is not None
        tid = mgr.run_subagent_background(
            "读取 child_read_fixture.txt", "child", persistent=True)
        sid = ""
        deadline = time.time() + 5
        while time.time() < deadline:
            sid = str(mgr._bg_sids.get(tid, "") or "")
            if sid and sid in mgr._active:
                break
            time.sleep(0.02)
        assert sid, "child 未分配 sid/未登记 active"
        child_ref = SessionRef(work, sid, 0)
        ch = None
        deadline = time.time() + 5
        while time.time() < deadline:
            ch = service_b.session.read(child_ref)
            if ch.live:
                break
            time.sleep(0.02)
        assert ch is not None and ch.live is True, "child live feed 不可见"
        assert ch.runtime_attached is False
        it = service_b.event.follow(ch)
        seen: list = []
        try:
            assert llm.started.wait(timeout=5), "child LLM 未启动"
            deadline = time.time() + 10
            try:
                while time.time() < deadline:
                    ev = next(it)
                    seen.append(ev)
                    if (ev.ephemeral and ev.kind == "tool_progress"
                            and ev.payload.get("phase") == "result"):
                        break
            except StopIteration:
                pass
        finally:
            llm.release.set()
        calls = [
            e for e in seen
            if e.ephemeral and e.kind == "tool_progress"
            and e.payload.get("phase") == "call"]
        results = [
            e for e in seen
            if e.ephemeral and e.kind == "tool_progress"
            and e.payload.get("phase") == "result"]
        assert calls, [(e.kind, e.payload) for e in seen]
        assert results, [(e.kind, e.payload) for e in seen]
        call_payload = calls[0].payload
        result_payload = results[0].payload
        assert call_payload["tool_call_id"] == "call_r2_read", call_payload
        assert call_payload["tool_name"] == "read", call_payload
        assert call_payload["tool_arguments"] == {
            "path": "child_read_fixture.txt"}, call_payload
        assert call_payload["tool_call_id"]
        assert call_payload["tool_name"]
        assert call_payload["tool_arguments"]
        assert result_payload["tool_call_id"] == \
            call_payload["tool_call_id"], (call_payload, result_payload)
        assert result_payload["tool_name"] == "read", result_payload
        assert "duration_ms" in result_payload, result_payload
        assert (result_payload["duration_ms"] is None
                or isinstance(result_payload["duration_ms"], int)), \
            result_payload
        assert result_payload["tool_result"], result_payload
        assert ephemeral_from_event(DisplayEvent(
            type=TYPE_TOOL_CALL, tool_name=call_payload["tool_name"],
            tool_call_id=call_payload["tool_call_id"],
            tool_arguments=call_payload["tool_arguments"])) == (
                "tool_progress", call_payload)
        assert ephemeral_from_event(DisplayEvent(
            type=TYPE_TOOL_RESULT, tool_name=result_payload["tool_name"],
            tool_call_id=result_payload["tool_call_id"],
            tool_result=result_payload["tool_result"],
            tool_status=result_payload["tool_status"],
            error_code=result_payload["error_code"],
            duration_ms=result_payload["duration_ms"])) == (
                "tool_progress", result_payload)
        deadline = time.time() + 10
        while time.time() < deadline and sid in mgr._active:
            time.sleep(0.02)
        assert sid not in mgr._active, "child 收口超时"
        try:
            while True:
                ev = next(it)
                if (ev.ephemeral and ev.kind == "turn_status"
                        and ev.payload.get("state") == "settled"):
                    break
        except StopIteration:
            pass
        it.close()
        service_b.session.close(ch)
        print("✅ R2 child event.follow：tool_progress phase=call 字段完整"
              "（tool_call_id/tool_name/tool_arguments）与 phase=result "
              f"tool_call_id 配对、result duration_ms="
              f"{result_payload['duration_ms']}、与父映射一致")


def main() -> int:
    tests = [
        test_public_surface_and_boundaries,
        test_workspace_namespace,
        test_session_catalog,
        test_session_workspace_pagination_and_count_states,
        test_open_resume_close_and_attachment,
        test_workspace_use_reload_and_rekey,
        test_create_pending_fork_stream,
        test_runtime_wrappers_delegate,
        test_turn_stream_and_command_outcome,
        test_queue_crud_and_in_flight,
        test_turn_stream_accepted_and_driver_lease,
        test_turn_drive_fifo_and_command,
        test_turn_drive_atomic_claim_race,
        test_turn_run_on_event_real,
        test_queue_drive_scoped_per_runtime,
        test_turn_submit_then_stream_no_duplicate,
        test_queue_owned_by_session_on_new,
        test_new_cancel_keeps_session_and_queue,
        test_session_switch_paths_share_queue_ownership,
        test_command_audit_survives_workspace_switch,
        test_submit_drive_events_and_queue_create_attachments,
        test_queue_slot_cleanup_stream_guard_and_reload_contract,
        test_startup_capabilities_projection,
        test_real_runtime_roundtrip,
        test_command_candidates_workspace_no_session_scan,
        test_real_create_materialize_fork_stream,
        test_fork_title_result_gated_between_plan_and_commit_no_stale,
        test_session_config_snapshot_open_resume,
        test_startup_pricing_live_after_session_resume,
        test_session_resume_syncs_model_anchors,
        test_cli_resume_syncs_model_anchors,
        test_startup_pricing_live_fallback_unpriced,
        test_injected_runtime_factory_receives_restore,
        test_channel_runtime_host_open_resume_restore,
        test_session_restore_info_active_sync_and_model_fallback,
        test_thinking_projection_single_source,
        test_agent_active_sync_on_model_switch,
        test_provider_model_reject_non_dialogue_protocol,
        test_agent_switch_persists_checkpoint,
        test_real_turn_stream_and_command_session_change,
        test_turn_stream_user_ts_live_resume_single_source,
        test_real_workspace_use,
        test_bootstrap_readonly_single_source,
        test_no_channel_tools_surface_and_media_default,
        test_attachment_default_path_and_auto_media,
        test_approval_transport_publish_wait,
        test_approval_local_audit_single_source,
        test_agents_live_options_projection,
        test_agents_options_apply_directory_settings,
        test_media_build_public_surface,
        test_unsupported_are_explicit,
        test_run_turn_meta_generation_ms_same_source,
        test_session_state_and_show_history_parity,
        test_session_state_live_projection_and_no_runtime_creation,
        test_queue_and_status_pagination_contract,
        test_approval_pagination_merge_and_direct_get,
        test_config_backups_pagination_and_control_snapshots,
        test_event_detail_and_complete_display_records,
        test_durable_readonly_view_capability_matrix,
        test_durable_readonly_cross_process_writer_and_child_session,
        test_durable_readonly_failures_and_file_backend,
        test_live_observer_read_handle_capability_matrix,
        test_live_observer_no_runtime_child_and_file_boundary,
        test_live_observer_forged_and_error_paths,
        test_durable_readonly_cross_process_polling_reconnect_and_failures,
        test_durable_readonly_parent_child_writer_lease_isolation,
        test_readonly_observer_no_writer_privilege_escalation,
        test_close_releases_writer_journal_for_delete,
        test_delete_failure_visibility_busy_missing,
        test_fast_cancel_retiring_and_lifecycle_gate,
        test_turn_run_cancel_is_sync_and_waits_finalize,
        test_harness_hanging_llm_fast_cancel,
        test_turn_drive_fast_cancel_retiring_and_settle,
        test_driver_gate_token_cancel_race_stream_and_drive,
        test_driver_gate_turn_cancel_holder_and_no_holder_race,
        test_driver_gate_isolation_lifecycle_reentry_and_cleanup,
        test_cancel_and_wait_semantics_a_timeout_and_validation,
        test_cancel_and_wait_token_scope_new_driver_not_cancelled_or_waited,
        test_live_feed_generic_ring_backpressure_close,
        test_event_follow_runtime_live_latency_benefit,
        test_event_follow_reconnect_resync_stale_close,
        test_feed_live_read_handle_capability_matrix,
        test_event_follow_real_slow_subscriber_never_blocks_turn,
        test_live_feed_cancel_and_exception_ordering,
        test_live_feed_full_ring_replay_and_budget_boundaries,
        test_live_feed_payload_snapshot_isolation_and_cost,
        test_live_feed_subscription_close_terminal_semantics,
        test_r2_shared_host_public_three_tier_and_registry_contract,
        test_r2_child_live_feed_start_meta_cancel_and_same_host_runtime,
        test_r2_child_turn_status_monotonic_settled_once,
        test_r2_shared_host_root_runtime_feed_register_unregister,
        test_ephemeral_from_event_display_and_raw_stream_event_parity,
        test_r2_child_live_feed_tool_progress_call_result_mapping,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nHarness 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\nHarness 测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    setup_stdout()
    sys.exit(main())