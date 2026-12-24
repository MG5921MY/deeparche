#!/usr/bin/env python3
"""E7 多会话 readiness（test-only）：句柄显式性、按 handle 路由、多实例缺口。

本文件不实现多会话 UI/registry，也不改产品代码；它把 DEC-000126 D7 的
readiness 契约固化为可执行检查：

1. harness 会话业务公共面显式要求 `SessionHandle`，没有“当前全局会话”；
2. event/queue/approval/config/cost 按 handle 路由到各自 runtime；
3. 同 Host 单 writer lease；跨 Host 当前无互斥（多实例 writer lease 缺口）；
4. CLI `CliControl` 单 handle 是适配器限制，不是 harness 契约限制。

运行：python code/deeparche/tests/test_harness_session_handles.py
"""

import inspect
import sys
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config,
    scratch_path,
    setup_stdout,
)
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402

from deeparche.product.api.display import (  # noqa: E402
    AttachConflict,
    Attachment,
    EventEnvelope,
    SessionRef,
    Snapshot,
)
from deeparche.product.cli.control import CliControl  # noqa: E402
from deeparche.product.harness import (  # noqa: E402
    ApprovalRequestSpec,
    ApprovalTicketInfo,
    CostPageMeta,
    EventPageMeta,
    HarnessError,
    HarnessService,
    PageResult,
    SessionHandle,
)
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402


# 会话业务面：第一个位置参数必须是 handle。
_HANDLE_FIRST = {
    "turn": ("submit", "stream", "run", "status", "user_activity",
             "boundary", "cancel"),
    "event": ("snapshot", "since", "history", "stream"),
    "queue": ("list", "update", "remove", "clear"),
    "approval": ("list", "get", "decide"),
    "config": ("source", "get", "list", "sections", "keys", "set", "unset",
               "backups", "restore"),
    "cost": ("summary", "full", "report", "turns", "steps"),
    "input": ("attach", "drop", "storage", "cleanup"),
    "input_history": ("list", "record", "clear"),
    "attachment": ("attach", "get", "detach", "transfer_controller"),
    "command": ("execute", "candidates"),
}

_SESSION_HANDLE_METHODS = (
    "save", "close", "revert_plan", "revert_commit", "revert_undo",
    "branch_info", "fork",
)

# 无 handle 的公共面：不是会话业务，或显式不支持（必须逐个登记）。
_HANDLE_FREE = {
    "media": ("build", "capabilities"),
    "agents": ("options",),
    "approval": ("publish", "wait", "audit_local"),
}

_UNSUPPORTED = ("list", "storage", "cleanup")


def _work(prefix: str = "harness_ready_") -> str:
    return scratch_path(prefix)


def _assert_error(fn, code: str) -> HarnessError:
    try:
        fn()
    except HarnessError as exc:
        assert exc.code == code, f"期望 {code}，实际 {exc.code}: {exc}"
        return exc
    raise AssertionError(f"期望 HarnessError({code})，但未抛出")


def _params(fn) -> dict:
    return dict(inspect.signature(fn).parameters)


def _first_param(fn) -> inspect.Parameter:
    params = list(inspect.signature(fn).parameters.values())
    assert params, "方法没有参数"
    return params[0]


# ============================================================
# Fake runtime：只用于验证 handle 路由（不复制产品业务）
# ============================================================

class _FakeRuntime:
    """每个 session 一份的 fake runtime；返回值带 tag 以证明路由。"""

    def __init__(self, ref: SessionRef, tag: str) -> None:
        self.work_dir = ref.work_dir
        self.session_id = ref.session_id
        self.generation = int(ref.generation or 1)
        self.tag = tag
        self.auto_continue = False
        self.input_queue = SimpleNamespace(in_flight_item=None)
        self.cancelled = False
        self.closed = 0
        self._attachments: dict[str, Attachment] = {}
        self._att_seq = 0

    @property
    def session_ref(self) -> SessionRef:
        return SessionRef(self.work_dir, self.session_id, self.generation)

    def attach(self, role: str = "controller",
               after_seq: int = 0) -> Attachment:
        if role == "controller" and any(
                a.role == "controller" for a in self._attachments.values()):
            raise AttachConflict("controller 已存在")
        self._att_seq += 1
        att = Attachment(
            attachment_id=f"{self.tag}-att-{self._att_seq}",
            session_ref=self.session_ref,
            role=role,
            cursor=int(after_seq),
        )
        self._attachments[att.attachment_id] = att
        return att

    def get_attachment(self, attachment_id: str):
        return self._attachments.get(str(attachment_id))

    def detach(self, attachment_id: str) -> None:
        self._attachments.pop(str(attachment_id), None)

    def detach_all(self) -> None:
        self._attachments.clear()

    def close(self) -> None:
        self.closed += 1

    # ---- queue ----

    def queue_page(self, attachment_id: str, *, limit: int = 50,
                   cursor: str | None = None) -> dict:
        return {"items": [{"item_id": "q", "kind": "user_text", "text": "q",
                           "source": self.tag}],
                "next_cursor": None, "has_more": False, "depth": 1}

    def queue_update(self, attachment_id: str, item_id: str, text: str) -> bool:
        return item_id == "q" and bool(text)

    def queue_remove(self, attachment_id: str, item_id: str) -> bool:
        return item_id == "q"

    def queue_clear(self, attachment_id: str) -> int:
        return 1

    # ---- approval ----

    def approvals(self, attachment_id: str, *, limit: int = 50,
                  cursor: str | None = None) -> dict:
        return {"items": [{"request_id": f"req-{self.tag}", "kind": "tool",
                           "tag": self.tag}],
                "next_cursor": None, "has_more": False}

    def approval_get(self, attachment_id: str,
                     request_id: str) -> dict | None:
        if str(request_id) == f"req-{self.tag}":
            return {"request_id": request_id, "kind": "tool",
                    "tag": self.tag}
        return None

    def decide_approval(self, attachment_id: str, request_id: str, word: str,
                        *, agent_id: str = "") -> dict:
        return {"request_id": request_id, "decision": word,
                "tag": self.tag, "agent_id": agent_id}

    # ---- event ----

    def events_since(self, attachment_id: str, after_seq: int,
                     limit: int | None = None
                     ) -> PageResult[EventEnvelope, EventPageMeta]:
        if int(after_seq) >= 1:
            return PageResult(
                items=(),
                page=EventPageMeta(
                    kind="event", has_more=False, next_cursor=None))
        env = EventEnvelope(
            session_ref=self.session_ref,
            seq=1,
            event_id=f"evt-{self.tag}",
            kind=f"tag-{self.tag}",
            payload={"tag": self.tag},
            ts="",
        )
        return PageResult(
            items=(env,),
            page=EventPageMeta(
                kind="event", has_more=False, next_cursor=None))

    def session_snapshot(self, attachment_id: str) -> Snapshot:
        return Snapshot(self.session_ref, 1, {"tag": self.tag}, "")

    def history_page(self, attachment_id: str, *, cursor=None,
                     direction="backward", limit=None):
        from deeparche.orch.transcript import TranscriptRecord
        from deeparche.product.orch.transcript_view import (
            InteractionWindowPage, WindowInteractionUnit)
        record = TranscriptRecord(
            event_id=f"tag-{self.tag}", ts="", kind="turn", role="user",
            payload={"tag": self.tag}, visible=True)
        unit = WindowInteractionUnit(
            records=(record,), start_seq=1, end_seq=1)
        return InteractionWindowPage(
            units=(unit,), start_seq=1, end_seq=1, has_more=False,
            before_cursor=None, after_cursor=None, view_epoch=0)

    # ---- config ----

    def config_source(self) -> dict:
        return {"layer": "local", "tag": self.tag}

    def config_get(self, key: str, *, target: str = "deeparche") -> dict:
        return {"key": key, "target": target, "tag": self.tag}

    def config_list(self, section: str = "",
                    *, target: str = "deeparche") -> dict:
        return {"section": section, "target": target, "tag": self.tag}

    def config_sections(self, *, target: str = "deeparche") -> list[str]:
        return [f"sec-{self.tag}"]

    def config_keys(self, *, target: str = "deeparche") -> list[str]:
        return [f"key-{self.tag}"]

    def config_set(self, key: str, value, *,
                   target: str = "deeparche") -> dict:
        return {"key": key, "value": value, "target": target,
                "tag": self.tag}

    def config_unset(self, key: str, *, target: str = "deeparche") -> dict:
        return {"key": key, "target": target, "tag": self.tag}

    def config_backups(self, *, target: str = "deeparche",
                       limit: int = 50, cursor: str | None = None) -> dict:
        return {"items": [{"name": f"bk-{self.tag}"}],
                "next_cursor": None, "has_more": False}

    def config_restore(self, name: str, *,
                       target: str = "deeparche") -> dict:
        return {"name": name, "target": target, "tag": self.tag}

    # ---- cost ----

    def cost_summary(self, *, context_window=None) -> str:
        return f"cost-{self.tag}"

    def cost_full(self, *, context_window=None) -> str:
        return f"full-{self.tag}"

    def cost_report(self, *, include_turn_rows=False, verify=False):
        from deeparche.product.harness import CostReportInfo
        return CostReportInfo(session_id=self.session_id)

    def cost_turns(self, limit=50, before_turn_id=None, owner="main"):
        return PageResult(
            items=(),
            page=CostPageMeta(
                kind="entity", has_more=False, next_cursor=None,
                session_id=self.session_id, owner=owner, source="derived"))

    def cost_steps(self, limit=50, turn_id=None, before_step_id=None,
                   owner="main", event_id=None, step_id=None):
        return PageResult(
            items=(),
            page=CostPageMeta(
                kind="entity", has_more=False, next_cursor=None,
                schema=1, session_id=self.session_id, owner=owner,
                source=("hot_context" if event_id is not None
                        else "history")))

    # ---- turn 辅助 ----

    def notify_user_activity(self, *, reason: str = "") -> list[str]:
        return [f"activity-{self.tag}"]

    def flush_boundary(self) -> list[tuple[str, str]]:
        return [("background", f"boundary-{self.tag}")]

    def cancel(self) -> None:
        self.cancelled = True

    # ---- input history ----

    def input_history(self, *, limit=None) -> list[str]:
        return [f"hist-{self.tag}"][:limit] if limit else [f"hist-{self.tag}"]

    @property
    def input_history_bound(self) -> int:
        return 200

    def record_input_history(self, text: str) -> None:
        self.recorded = str(text)

    def clear_input_history(self) -> None:
        self.cleared = True

    # ---- command ----

    def command_context(self, *, emit=None, confirm=None, select=None,
                        render_history=None, **_kwargs):
        return SimpleNamespace(
            emit=emit or (lambda text, level="info": None),
            request_run=None,
            last_command_result=None,
        )

    def execute_command(self, attachment_id: str, text: str, *,
                        ctx=None, emit=None) -> bool:
        ctx = ctx if ctx is not None else self.command_context(emit=emit)
        ctx.last_command_result = SimpleNamespace(
            status="ok", code="", message="")
        return True

    def command_candidates(self, attachment_id: str, text: str,
                           cursor=None) -> dict:
        return {"mode": "command", "tag": self.tag}


class _Factory:
    """runtime_factory：pending 时生成内部 ID，其余沿用 SessionRef。"""

    def __init__(self) -> None:
        self._seq = 0
        self.runtimes: list[_FakeRuntime] = []

    def __call__(self, ref: SessionRef, *,
                 restore: bool = False) -> _FakeRuntime:
        sid = str(ref.session_id or "")
        if not sid:
            self._seq += 1
            sid = f"pending-{self._seq}"
        runtime = _FakeRuntime(
            SessionRef(ref.work_dir, sid, ref.generation or 1), tag=sid)
        self.runtimes.append(runtime)
        return runtime


# ============================================================
# 1. 公共面：会话业务显式 handle；无“当前全局会话”
# ============================================================

def test_session_scoped_surface_requires_handle():
    with scoped_user_config(prefix="harness_ready_home_"):
        service = HarnessService(_work("harness_ready_surface_"))

        for api_name, methods in _HANDLE_FIRST.items():
            api = getattr(service, api_name)
            for method in methods:
                fn = getattr(api, method)
                first = _first_param(fn)
                assert first.name == "handle", (
                    f"{api_name}.{method} 首参不是 handle: {first.name}")
                assert "SessionHandle" in str(first.annotation), (
                    f"{api_name}.{method} 首参缺少 SessionHandle 注解: "
                    f"{first.annotation}")

        for method in _SESSION_HANDLE_METHODS:
            first = _first_param(getattr(service.session, method))
            assert first.name == "handle", (
                f"session.{method} 首参不是 handle: {first.name}")
            assert "SessionHandle" in str(first.annotation)

        for method in ("startup", "capabilities"):
            first = _first_param(getattr(service, method))
            assert first.name == "handle"
            assert "SessionHandle" in str(first.annotation)

        # workspace.use：可选 handle（不给只切 facade 默认工作区）。
        params = _params(service.workspace.use)
        assert "handle" in params
        assert params["handle"].default is None

        # open/resume/create：输入是引用/工作区，输出显式 SessionHandle。
        for method in ("open", "resume"):
            fn = getattr(service.session, method)
            assert "handle" not in _params(fn)
            assert "SessionHandle" in str(inspect.signature(fn).return_annotation)
        create_sig = inspect.signature(service.session.create)
        assert "handle" not in create_sig.parameters
        assert "SessionHandle" in str(create_sig.return_annotation)

    print("✅ 会话业务公共面显式要求 SessionHandle（无当前全局会话入参）")


def test_handle_free_surface_is_explicit():
    with scoped_user_config(prefix="harness_ready_home_"):
        service = HarnessService(_work("harness_ready_free_"))

        for api_name, methods in _HANDLE_FREE.items():
            api = getattr(service, api_name)
            for method in methods:
                params = _params(getattr(api, method))
                assert "handle" not in params, (
                    f"{api_name}.{method} 不应要求 handle（无会话业务）")

        # approval transport 的会话身份以数据携带（session_id），
        # 不是隐式“当前会话”；总线仍按 work_dir 定位。
        assert "session_id" in ApprovalRequestSpec.__dataclass_fields__
        assert "session_id" in ApprovalTicketInfo.__dataclass_fields__
        audit_params = _params(service.approval.audit_local)
        assert "handle" not in audit_params
        assert "session_id" in audit_params

        # 显式范围外：无底层能力，不得伪造。
        for method in _UNSUPPORTED:
            _assert_error(
                lambda m=method: getattr(service.attachment, m)(None),
                "unsupported_capability")

        # HarnessService 没有当前会话字段；work_dir 是 facade 默认工作区
        # （允许显式传入），不是当前 session。
        public = {name for name in vars(service) if not name.startswith("_")}
        banned = {"handle", "session_handle", "session_id",
                  "current_session", "current_handle"}
        assert not (public & banned), f"出现隐式当前会话字段: {public & banned}"
        assert "work_dir" in public

        # SessionHandle 只含稳定 DTO/标识，不暴露 runtime。
        fields = set(SessionHandle.__dataclass_fields__)
        assert {"session_ref", "attachment", "owner_id", "lease_id",
                "created"} <= fields
        assert "runtime" not in fields

    print("✅ 无 handle 的公共面逐个登记；会话身份不用隐式全局状态")


# ============================================================
# 2. event/queue/approval/config/cost 按 handle 路由
# ============================================================

def test_two_sessions_route_by_handle():
    with scoped_user_config(prefix="harness_ready_home_"):
        work = _work("harness_ready_multi_")
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        a = service.session.create(work, owner_id="ready")
        b = service.session.create(work, owner_id="ready")
        ta = a.session_ref.session_id
        tb = b.session_ref.session_id
        assert ta != tb
        assert len(factory.runtimes) == 2
        assert factory.runtimes[0] is not factory.runtimes[1]

        assert service.queue.list(a).items[0].source == ta
        assert service.queue.update(a, "q", "x") is True
        assert service.queue.remove(a, "q") is True
        assert service.queue.clear(a) == 1

        assert service.approval.list(a).items[0]["tag"] == ta
        assert service.approval.get(a, f"req-{ta}")["tag"] == ta
        assert service.approval.decide(a, f"req-{ta}", "approve")["tag"] == ta

        assert service.config.source(a)["tag"] == ta
        assert service.config.get(a, "k")["tag"] == ta
        assert service.config.list(a, "s")["tag"] == ta
        assert service.config.sections(a).items == (f"sec-{ta}",)
        assert service.config.keys(a).items == (f"key-{ta}",)
        assert service.config.set(a, "k", "v")["tag"] == ta
        assert service.config.unset(a, "k")["tag"] == ta
        assert service.config.backups(a).items[0]["name"] == f"bk-{ta}"
        assert service.config.backups(b).items[0]["name"] == f"bk-{tb}"
        assert service.config.restore(a, "bk")["tag"] == ta

        assert service.cost.summary(a) == f"cost-{ta}"
        assert service.cost.full(a) == f"full-{ta}"
        assert service.cost.report(a).session_id == ta
        assert service.cost.turns(a).page.session_id == ta
        assert service.cost.steps(a).page.session_id == ta

        batch = service.event.since(a, 0)
        assert isinstance(batch, PageResult)
        assert isinstance(batch.page, EventPageMeta)
        assert batch.items[0].kind == f"tag-{ta}"
        assert service.event.snapshot(a).state["tag"] == ta
        assert service.event.history(
            a).items[0].records[0]["payload"]["tag"] == ta
        streamed = list(service.event.stream(a, 0))
        assert all(isinstance(row, PageResult) for row in streamed)
        assert all(isinstance(row.page, EventPageMeta) for row in streamed)
        assert [row.items[0].kind for row in streamed] == [f"tag-{ta}"]

        assert service.turn.status(a).pending.page.depth == 1
        assert service.turn.user_activity(a) == (f"activity-{ta}",)
        assert service.turn.boundary(a) == (("background", f"boundary-{ta}"),)
        service.turn.cancel(a)
        assert factory.runtimes[0].cancelled is True

        assert service.input_history.list(a).items == (f"hist-{ta}",)
        service.input_history.record(a, "x")
        service.input_history.clear(a)
        assert factory.runtimes[0].recorded == "x"
        assert factory.runtimes[0].cleared is True

        assert service.command.candidates(a, "/x")["tag"] == ta
        assert service.command.execute(a, "/x").ok is True

        observer = service.attachment.attach(a, "observer")
        assert service.attachment.get(a, observer.attachment_id).role == "observer"
        service.attachment.detach(a, observer.attachment_id)

        # 同一批 API 在 b 上必须命中 b 的 runtime。
        assert service.queue.list(b).items[0].source == tb
        assert service.approval.list(b).items[0]["tag"] == tb
        assert service.config.get(b, "k")["tag"] == tb
        assert service.cost.summary(b) == f"cost-{tb}"
        assert service.event.since(b, 0).items[0].kind == f"tag-{tb}"
        assert service.input_history.list(b).items == (f"hist-{tb}",)
        assert service.command.candidates(b, "/x")["tag"] == tb
        assert factory.runtimes[0].tag != factory.runtimes[1].tag

        service.session.close(a)
        service.session.close(b)

    print("✅ 两会话并发：event/queue/approval/config/cost 按 handle 路由")


# ============================================================
# 3. writer lease：同 Host 单持有；跨 Host 多实例缺口可见
# ============================================================

def test_writer_lease_scope_and_multi_instance_gap():
    with scoped_user_config(prefix="harness_ready_home_"):
        work = _work("harness_ready_lease_")
        store = make_session_store(sessions_dir(work))
        sid = "ses-ready"
        write_event_session(
            store, sid, "SYS", [{"role": "user", "content": "hi"}],
            checkpoint={})
        ref = SessionRef(work, sid, 0)

        first = HarnessService(work, runtime_factory=_Factory())
        second = HarnessService(work, runtime_factory=_Factory())
        handle1 = first.session.open(ref, owner_id="instance-a")
        assert handle1.attachment.role == "controller"
        assert handle1.lease_id

        # 同一 Host：第二个 owner 被 writer lease 拒绝。
        _assert_error(
            lambda: first.session.open(ref, owner_id="instance-b"),
            "writer_held")

        # 第二个 Host（同进程内模拟第二实例的 registry）当前可同时持有
        # writer lease：这是多实例 writer lease/generation 的缺口。
        # 未来跨进程 lease 落地后，本断言必须改为 writer_held。
        handle2 = second.session.open(ref, owner_id="instance-b")
        assert handle2.lease_id
        assert handle2.lease_id != handle1.lease_id
        assert (handle1.session_ref.session_id
                == handle2.session_ref.session_id == sid)
        assert first._host is not second._host  # noqa: SLF001 —— readiness 证据

        first.session.close(handle1)
        # 另一 Host 的 lease 不受影响，其 handle 仍可调用。
        assert second.queue.list(handle2).items[0].source == sid
        second.session.close(handle2)

    print("✅ writer lease 同 Host 单持有；跨 Host 多实例缺口已登记")


# ============================================================
# 4. CLI 单 handle 是适配器限制
# ============================================================

def test_cli_control_single_handle_is_adapter_limit():
    with scoped_user_config(prefix="harness_ready_home_"):
        control = CliControl(_work("harness_ready_cli_"))
        assert control.handle is None
        assert not any(
            hasattr(control, name)
            for name in ("handles", "registry", "active_key"))
        assert callable(control.require_handle)

    print("✅ CLI CliControl 单 handle 是适配器限制（未建 registry）")


def main() -> int:
    tests = [
        test_session_scoped_surface_requires_handle,
        test_handle_free_surface_is_explicit,
        test_two_sessions_route_by_handle,
        test_writer_lease_scope_and_multi_instance_gap,
        test_cli_control_single_handle_is_adapter_limit,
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
        print(f"\n多会话 readiness 测试: {len(tests) - failed}/{len(tests)} "
              f"通过，{failed} 失败")
        return 1
    print(f"\n多会话 readiness 测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    setup_stdout()
    sys.exit(main())
