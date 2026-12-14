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
from deeparche.core.types import Usage  # noqa: E402
from deeparche.product.harness import (  # noqa: E402
    UNSUPPORTED_CAPABILITIES,
    Attachment,
    CapabilitiesInfo,
    CommandOutcome,
    ConfigPathInfo,
    EventBatch,
    EventEnvelope,
    HarnessError,
    HarnessService,
    HistoryPage,
    QueueItemInfo,
    SessionHandle,
    SessionRef,
    Snapshot,
    StartupInfo,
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
from deeparche.orch.event_journal import load_events  # noqa: E402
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

    def queue_pending(self, attachment_id):
        return [{"item_id": "in-1", "kind": "user_text",
                 "text": "q", "source": "api"}]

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

    def approvals(self, attachment_id):
        return [{"request_id": "r1", "kind": "tool"}]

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
        envelopes = [EventEnvelope(
            session_ref=self.session_ref, seq=int(e["seq"]),
            event_id=str(e.get("event_id") or f"evt-{e['seq']}"),
            kind=str(e.get("kind") or "turn"),
            payload=dict(e.get("payload") or {}),
            ts=str(e.get("ts") or "")) for e in rows]
        next_cursor = (envelopes[-1].seq if envelopes else int(after_seq))
        return EventBatch(events=envelopes, next_cursor=next_cursor,
                          truncated=False, snapshot_required=False,
                          has_more=False)

    def event_targets(self, limit=100, before_seq=None):
        self.target_args = (limit, before_seq)
        return {"rows": [("evt-1", "evt-1 user: hi", "seq 1 · user")],
                "has_more": False, "next_before_seq": None}

    def history_page(self, attachment_id, *, cursor=None, direction="before",
                     limit=None):
        return HistoryPage(self.session_ref, 3, None, None, False,
                           records=[])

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

    def config_backups(self, *, target="deeparche"):
        return [{"name": "b1"}]

    def config_restore(self, name, *, target="deeparche"):
        return {"target": target, "name": name, "restored": True}

    def cost_summary(self, *, context_window=None):
        return "sum"

    def cost_full(self, *, context_window=None):
        return "full"

    def cost_report(self):
        return SimpleNamespace(to_dict=lambda: {"schema": 1})

    def cost_steps(self, limit=50, turn_id=None, before_step_id=None,
                   owner="main", event_id=None, step_id=None):
        self.cost_steps_args = (limit, turn_id, before_step_id, owner,
                                event_id, step_id)
        return {"schema": 1, "session_id": self.session_id, "owner": owner,
                "steps": [], "partial": None, "diagnostics": [],
                "next_before_step_id": None, "has_more": False,
                "source": ("hot_context" if event_id is not None else
                           "history")}

    def input_history(self, *, limit=None):
        return ["h1", "h2"][:limit] if limit else ["h1", "h2"]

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

        paths = {info.root for info in service.workspace.list()}
        assert {root, other} <= paths

        info = service.workspace.get(root)
        assert info.trusted is True and info.active is True
        assert info.session_count == 0

        updated = service.workspace.update(root, "alpha")
        assert updated.alias == "alpha"
        assert updated.name and updated.source in ("user", "local")
        assert service.workspace.resolve("alpha").root == root
        _assert_error(
            lambda: service.workspace.update(other, "alpha"),
            "workspace_alias_conflict")

        _seed(root, "sess-ws", [{"role": "user", "content": "x"}])
        rows = service.workspace.sessions("alpha", view="all")
        assert [row.session_id for row in rows] == ["sess-ws"]
        tree = {row.workspace.root: row for row in service.workspace.tree()}
        assert tree[root].sessions[0].session_id == "sess-ws"
        assert tree[root].workspace.session_count == 1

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
        assert root not in {i.root for i in service.workspace.list()}
        assert os.path.isdir(root), "delete 只摘登记，不删目录"
    print("✅ Workspace API（登记/别名/会话/树/信任/未登记路径/范围外）")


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
        assert {row.session_id for row in page.sessions} == {
            "ses_main1", "ses_sub111"}
        assert page.total_known == 2
        assert [row.session_id for row in
                service.session.list(work, view="main").sessions] == [
                    "ses_main1"]
        assert [row.session_id for row in
                service.session.list(work, view="subagent").sessions] == [
                    "ses_sub111"]
        _assert_error(
            lambda: service.session.list(work, view="bogus"),
            "invalid_argument")

        detail = service.session.show(
            SessionRef(work, "ses_main1", 0), limit=1)
        assert detail.session_ref.session_id == "ses_main1"
        assert detail.info is not None and detail.info.message_count == 2
        assert detail.messages and detail.page and len(detail.page) == 1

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
        assert service.turn.status(handle).depth == 1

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
        seqs = [ev.seq for batch in batches for ev in batch.events]
        assert seqs == [1, 2, 3]
        assert [batch.next_cursor for batch in batches] == [2, 3]
        assert len(list(service.event.stream(
            handle, 0, limit=2, max_batches=1))) == 1
        iterator = service.event.stream(handle, 0)
        assert next(iterator).events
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
        assert status.depth == 1 and status.pending[0]["item_id"] == "in-1"
        assert service.queue.update(handle, "in-1", "edited") is True
        assert service.queue.remove(handle, "in-1") is True
        assert service.queue.clear(handle) == 1
        result = service.turn.run(handle, "go")
        assert result.final_content == "fake-ok"
        service.turn.cancel(handle)

        snap = service.event.snapshot(handle)
        assert snap.cursor == 3
        assert service.event.since(handle, 0).next_cursor == 0
        assert service.event.history(handle).cursor == 3
        targets = service.event.targets(handle, limit=0)
        assert targets["rows"][0][0] == "evt-1"
        assert targets["has_more"] is False
        runtime = service._runtime(handle)
        assert runtime.target_args == (0, None)
        _assert_error(
            lambda: service.event.targets(handle, limit="x"),
            "invalid_argument")

        rows = service.approval.list(handle)
        assert rows[0]["request_id"] == "r1"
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
        assert service.config.sections(handle) == ("providers",)
        assert service.config.keys(handle) == ("providers.fake",)
        service.config.set(handle, "a.b", 1)
        assert service.config.unset(handle, "a.b")["removed"] is True
        assert service.config.backups(handle)[0]["name"] == "b1"
        assert service.config.restore(handle, "b1")["restored"] is True

        assert service.cost.summary(handle) == "sum"
        assert service.cost.full(handle) == "full"
        assert service.cost.report(handle) == {"schema": 1}
        steps = service.cost.steps(
            handle, turn_id="t1", before_step_id="x:0", limit=7,
            owner="subagent:sa-1")
        assert steps["schema"] == 1 and steps["owner"] == "subagent:sa-1"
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
        assert service.input_history.list(handle) == ("h1", "h2")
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

        # R1：list 保持 legacy dict 行（CLI 消费者）；list_items/get 同 DTO
        rows = service.queue.list(handle)
        assert isinstance(rows, tuple) and isinstance(rows[0], dict), rows
        assert rows[0]["item_id"] == created.item_id
        assert rows[0]["ts"] == info.ts
        assert rows[0]["enqueued_at"] == info.enqueued_at
        typed = service.queue.list_items(handle)
        assert isinstance(typed, tuple) and len(typed) == 1, typed
        assert isinstance(typed[0], QueueItemInfo), typed
        assert typed[0] == info, (typed[0], info)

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
            runtime = _FakeRuntime(ref, generation=2)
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
            "kind": "stream", "item_id": "in-1"}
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
        assert service.queue.list_items(handle)[0].ts == one.ts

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
        assert status.depth == 1 and status.pending[0]["item_id"] == (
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
            assert status.depth == 1, status
            assert status.in_flight["item_id"] == submitted.item_id
            gate.set()
            events = list(stream)
            assert events, "stream 自己的条目必须产出事件"
            assert service.turn.status(handle).depth == 0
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
        assert service.turn.status(handle).depth == 3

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
        assert status.depth == 0 and status.in_flight is None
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
        assert service.turn.status(handle).depth == 1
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
        assert service.turn.status(handle).depth == 1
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
        events, _torn = load_events(sessions_dir(work), sid)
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
    legacy queue.list 行形状逐字不变。"""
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
        assert typed and typed[0] == info, (typed, info)
        # K：legacy list 行形状保持（CLI 消费者）
        legacy = service.queue.list(handle)
        assert isinstance(legacy[0], dict)
        assert set(legacy[0]) == {
            "item_id", "kind", "text", "source", "enqueued_at", "ts"}, (
                legacy[0])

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
          "→drive；失败回滚；QueueItemInfo 附件/媒体；legacy list 不变")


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
enabled = false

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
enabled = false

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
            assert isinstance(batch, EventBatch)
            page = service.event.history(handle)
            assert isinstance(page, HistoryPage)

            cmd = service.command.execute(handle, "/cost")
            assert cmd.ok is True and cmd.output
            candidates = service.command.candidates(handle, "/mo")
            assert candidates["mode"] == "command"
            assert any("/model" in row["value"]
                       for row in candidates["candidates"])

            accepted = service.turn.submit(handle, "queued")
            assert accepted.accepted is True
            status = service.turn.status(handle)
            assert status.depth == 1
            assert service.queue.update(
                handle, accepted.item_id, "edited") is True
            assert service.queue.remove(handle, accepted.item_id) is True
            assert service.queue.clear(handle) == 0

            assert service.config.source(handle)["layer"] in {
                "local", "user", "none"}
            assert service.config.keys(handle)
            assert service.turn.status(handle).in_flight is None

            assert service.cost.summary(handle)
            assert service.cost.full(handle)
            assert service.cost.report(handle)["schema"] == 1
            runtime = service._runtime(handle)
            harness_steps = service.cost.steps(handle)
            assert harness_steps == runtime.cost_steps(), harness_steps
            assert harness_steps["schema"] == 1
            assert any(s["state"] == "completed"
                       for s in harness_steps["steps"]), harness_steps
            json.dumps(harness_steps)

            service.input_history.record(handle, "history-item")
            assert "history-item" in service.input_history.list(handle)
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
            seqs = [ev.seq for batch in batches for ev in batch.events]
            assert seqs and seqs == sorted(set(seqs)), "stream 顺序/去重"

            forked = service.session.fork(handle)
            forked_sid = forked.session_ref.session_id
            assert forked_sid and forked_sid != sid
            assert forked_sid in _seed_session_ids(work)
            assert sid in _seed_session_ids(work), "fork 保留原会话"
            branch = service.turn.run(forked, "branch")
            assert branch.final_content == "harness-ok"
            forked_seqs = [ev.seq for batch in service.event.stream(
                forked, 0, limit=100) for ev in batch.events]
            assert forked_seqs and forked_seqs == sorted(set(forked_seqs))

            _assert_error(lambda: service.turn.status(handle),
                          "session_not_open")
            service.session.close(handle)
            service.session.close(forked)
        finally:
            _providers_mod.build_adapter = orig
            os.environ.pop("FAKE_KEY", None)
    print("✅ 真实 pending（create→首轮物化→fork→stream）")


def test_session_restore_info_active_sync_and_model_fallback():
    """PLAN-000418 R1-R2：同会话切换后 restore_info.active 同步；
    saved model 不在供应商模型集 -> 可见 fallback（不冒充 restored）。"""
    toml = """\
[approval]
enabled = false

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
enabled = false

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
enabled = false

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
            assert any(row["step_id"] == step_ev.step_id
                       and row["state"] == "completed"
                       for row in steps_page["steps"]), steps_page

            # 热窗口单事件查询：source=hot_context；与历史页同一 step 行。
            hot = service.cost.steps(
                handle, event_id=step_ev.assistant_event_id)
            assert hot["source"] == "hot_context", hot
            hot_row = next(row for row in hot["steps"]
                           if row["step_id"] == step_ev.step_id)
            history_row = next(row for row in steps_page["steps"]
                               if row["step_id"] == step_ev.step_id)
            assert hot_row == history_row, (hot_row, history_row)
            exact = service.cost.steps(handle, step_id=step_ev.step_id)
            assert [row["step_id"] for row in exact["steps"]] == [
                step_ev.step_id], exact
            miss = service.cost.steps(handle, event_id="evt-not-in-window")
            assert miss["steps"] == [] and miss["source"] == "hot_context"
            assert [d["kind"] for d in miss["diagnostics"]] == [
                "not_in_hot_context"], miss

            # done.cost.entries 契约：当前轮 entries 与热 step 一致。
            done_ev = next(event for event in events
                           if event.type == TYPE_DONE)
            assert done_ev.cost is not None, done_ev
            entry = next(entry for entry in done_ev.cost.entries
                         if entry.entry_id == step_ev.step_id)
            assert entry.event_id == step_ev.assistant_event_id, entry
            assert entry.step_index == step_ev.step_index, entry
            assert entry.usage.to_dict() == hot_row["usage"], entry
            assert (entry.total.to_dict() if entry.total else None) == \
                hot_row["total"], entry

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
            step_ids = {row["step_id"]
                        for row in service.cost.steps(handle)["steps"]}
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
        names = [a.name for a in service.agents.options()]
        assert "code" in names, names
        assert service.agents.options(work_dir=work) == service.agents.options()

        anchor = Path(work) / ".deeparche" / "agents" / "live_probe"
        anchor.mkdir(parents=True)
        (anchor / "agent.toml").write_text(
            '[agent]\ndescription = "live probe"\nmode = "all"\n',
            encoding="utf-8")
        live = service.agents.options()
        assert any(a.name == "live_probe"
                   and a.description == "live probe" for a in live), live

        import shutil
        shutil.rmtree(anchor)
        after = [a.name for a in service.agents.options()]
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
        base = [a.name for a in service.agents.options()]
        assert "code" in base, base
        assert "cfg_extra" not in base and "cfg_only" not in base, base

        # 无参调用不热读磁盘 deeparche.toml（否则 replace 会清空锚定）。
        (Path(work) / "deeparche.toml").write_text(
            '[agents]\ndirectories = ["only_agents"]\n'
            'directories_mode = "replace"\n',
            encoding="utf-8")
        still = [a.name for a in service.agents.options()]
        assert "code" in still and "cfg_only" not in still, still

        # extend：默认锚定 + 额外扫描根（相对 work_dir 解析）。
        extend_cfg = {"agents": {"directories": ["extra_agents"]}}
        ext = service.agents.options(toml_config=extend_cfg)
        rows = [(a.name, a.description) for a in ext]
        assert "code" in [name for name, _ in rows], rows
        assert ("cfg_extra", "extra live") in rows, rows
        assert "cfg_only" not in [name for name, _ in rows], rows

        # replace：不追加默认锚点（code 不出现），只扫声明目录。
        replace_cfg = {"agents": {
            "directories": ["only_agents"],
            "directories_mode": "replace"}}
        rep = service.agents.options(toml_config=replace_cfg)
        assert [(a.name, a.description) for a in rep] == [
            ("cfg_only", "only live")], rep

        # 已配置目录内新增/删除 live（同一配置快照，不 refresh/不写盘）。
        added = Path(work) / "extra_agents" / "cfg_extra_new"
        added.mkdir()
        (added / "agent.toml").write_text(
            '[agent]\ndescription = "new live"\nmode = "all"\n',
            encoding="utf-8")
        live_names = [a.name for a in service.agents.options(
            toml_config=extend_cfg)]
        assert "cfg_extra_new" in live_names, live_names
        import shutil
        shutil.rmtree(extra)
        removed = [a.name for a in service.agents.options(
            toml_config=extend_cfg)]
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


def main() -> int:
    tests = [
        test_public_surface_and_boundaries,
        test_workspace_namespace,
        test_session_catalog,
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
        test_session_config_snapshot_open_resume,
        test_startup_pricing_live_after_session_resume,
        test_startup_pricing_live_fallback_unpriced,
        test_injected_runtime_factory_receives_restore,
        test_channel_runtime_host_open_resume_restore,
        test_session_restore_info_active_sync_and_model_fallback,
        test_thinking_projection_single_source,
        test_agent_active_sync_on_model_switch,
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