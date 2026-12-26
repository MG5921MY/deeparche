#!/usr/bin/env python3
"""Harness State Access R1（read/list）测试。

覆盖 OUT-000787 / OUT-000788（R1 加固）/ PLAN-000469：

- durable `SessionReadHandle` 与经 catalog 校验的 `SessionRef` 均可 read/list；
- live `SessionReadHandle` 三入口（list/read/watch）复用 HarnessService
  既有校验：closed/伪造 → read_only_live_unavailable；generation 变化 →
  stale_generation；attachment 缺失 → attachment_not_found；observer 角色
  变化 → permission_denied；错误 details 带 method；
- `SessionRef` 非零 generation 与已打开 runtime 不一致 ⇒ stale_generation；
- 不打开 runtime / writer lease / 额外 observer attachment；
- 只列 `.state/` 顶层可见普通 JSON（忽略点开头 tmp/hidden、子目录、非 JSON）；
- 路径穿越/非法 key ⇒ invalid_argument；缺 state ⇒ state_not_found；
- 损坏/缺信封 ⇒ state_corrupt，且错误不暴露文件系统路径；
- 空 `.state/` / 目录不存在 ⇒ 空页；
- 两个会话的命名空间互相隔离；
- `list_records(include_data=False)` metadata-only（不返回/保留 data）；
- `read_record` 不跟随符号链接（视同不存在），list 同样跳过；
- 公共导出（StateAccessService/StateRecord/MetadataView/StateChange/
  StateWatch）；StateAccessService 公共面只有 list/read/watch（无 write/delete）。

运行：python code/deeparche/tests/test_harness_state.py
"""

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path
from unittest import mock

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.tests._test_bootstrap import (  # noqa: E402
    scratch_path,
    scoped_user_config,
    setup_stdout,
)
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402
from deeparche.tests.support.state_fixture import (  # noqa: E402
    StateStoreError,
    ToolStateStore,
    state_dir_for,
    state_store_for,
)

from deeparche.product.api.display import Attachment, SessionRef  # noqa: E402
from deeparche.product.harness import (  # noqa: E402
    HarnessError,
    HarnessService,
    SessionReadHandle,
    StateAccessService,
    StateChange,
    MetadataView,
    StateRecord,
    StateWatch,
    StateWatchConfig,
    StateWatchHub,
)
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402


# ============================================================
# 夹具
# ============================================================

def _service(prefix: str) -> HarnessService:
    return HarnessService(scratch_path(prefix))


def _write_session(work: str, sid: str = "ses-state") -> str:
    store = make_session_store(sessions_dir(work))
    write_event_session(
        store, sid, "SYS", [{"role": "user", "content": "hi"}],
        checkpoint={})
    return sid


def _state_store(work: str, sid: str, tool: str = "todo") -> ToolStateStore:
    return state_store_for(work, sid, tool)


def _assert_error(fn, code: str) -> HarnessError:
    try:
        fn()
    except HarnessError as exc:
        assert exc.code == code, f"期望 {code}，实际 {exc.code}: {exc}"
        return exc
    raise AssertionError(f"期望 HarnessError({code})，但未抛出")


# ============================================================
# 1. durable read handle：read/list + 元数据 / 无 runtime
# ============================================================

def test_durable_read_handle_read_list():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_durable_")
        work = service.work_dir
        sid = _write_session(work)
        data = {"tasks": [{"id": "t1", "text": "买牛奶"}], "next": 1}
        path = _state_store(work, sid).write("todo", data)
        raw = path.read_bytes()
        expected_revision = hashlib.sha256(raw).hexdigest()

        # 底层只读记录：list_records 同源带 data/revision/size。
        rows = _state_store(work, sid).list_records()
        assert [row["key"] for row in rows] == ["todo"]
        assert rows[0]["data"] == data
        assert rows[0]["schema"] == "todo/v1"
        assert rows[0]["size_bytes"] == len(raw)
        assert rows[0]["revision"] == expected_revision

        # metadata-only：不返回 data（StateAccess.list/watch 走这条）。
        meta_rows = _state_store(work, sid).list_records(include_data=False)
        assert [row["key"] for row in meta_rows] == ["todo"]
        assert "data" not in meta_rows[0]
        assert meta_rows[0]["schema"] == "todo/v1"
        assert meta_rows[0]["size_bytes"] == len(raw)
        assert meta_rows[0]["revision"] == expected_revision

        handle = service.session.read(SessionRef(work, sid, 0))
        assert handle.live is False
        assert handle.runtime_attached is False

        page = service.state.list(handle)
        assert isinstance(page, MetadataView)
        assert [item.namespace for item in page.items] == ["todo"]
        listed = page.items[0]
        assert isinstance(listed, StateRecord)
        assert listed.schema == "todo/v1"
        assert listed.updated_at > 0
        assert listed.data is None          # list 只给元数据
        assert listed.size_bytes == len(raw)
        assert listed.revision == expected_revision

        record = service.state.read(handle, "todo")
        assert record.namespace == "todo"
        assert record.schema == "todo/v1"
        assert record.data == data
        assert record.size_bytes == len(raw)
        assert record.revision == expected_revision

        # 只读 facade；没有通用 write/delete。
        assert isinstance(service.state, StateAccessService)
        assert callable(service.session.state)
        assert not hasattr(service.state, "write")
        assert not hasattr(service.state, "delete")
        assert set(StateRecord.__dataclass_fields__) == {
            "namespace", "schema", "updated_at", "data",
            "size_bytes", "revision"}

        # 不打开 runtime / writer lease / live observer。
        assert service._host.list_sessions() == []          # noqa: SLF001
        assert service._driver_leases == {}                 # noqa: SLF001
        assert service._live_reads == {}                    # noqa: SLF001

    print("✅ durable SessionReadHandle：read/list 正常，且未打开 runtime/lease")


# ============================================================
# 2. SessionRef 必须经 catalog 校验；裸 session_id 不可信
# ============================================================

def test_session_ref_is_validated_and_bare_id_rejected():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_ref_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        ref = SessionRef(work, sid, 0)

        assert service.state.read(ref, "todo").data == {"ok": True}
        assert [r.namespace for r in service.state.list(ref).items] == [
            "todo"]

        _assert_error(
            lambda: service.state.list(SessionRef(work, "ses-missing", 0)),
            "session_not_found")
        _assert_error(
            lambda: service.state.read(
                SessionRef(work, "ses-missing", 0), "todo"),
            "session_not_found")

        # 裸 session_id 不是合法入口（必须显式引用并校验）。
        _assert_error(lambda: service.state.list(sid), "invalid_argument")
        _assert_error(
            lambda: service.state.read(sid, "todo"), "invalid_argument")
        _assert_error(
            lambda: service.state.read(
                SessionRef(work, "../escape", 0), "todo"),
            "invalid_argument")
        _assert_error(
            lambda: service.state.list(None), "invalid_argument")

    print("✅ SessionRef 经既有 catalog 校验；裸 session_id/穿越引用被拒绝")


# ============================================================
# 3. 只列顶层可见 JSON：忽略 tmp/hidden/非 JSON/子目录
# ============================================================

def test_list_only_top_level_visible_json():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_filter_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        state_dir = state_dir_for(work, sid)

        # 点开头 = 原子写临时文件/隐藏文件；内容损坏也不得影响 list。
        (state_dir / ".todo.json.tmp").write_text("{not json", encoding="utf-8")
        (state_dir / ".hidden.json").write_text("{not json", encoding="utf-8")
        (state_dir / "notes.txt").write_text("{not json", encoding="utf-8")
        nested = state_dir / "nested"
        nested.mkdir()
        (nested / "inner.json").write_text(
            json.dumps({"schema": "x/v1", "updated_at": 1, "data": {}}),
            encoding="utf-8")

        page = service.state.list(SessionRef(work, sid, 0))
        assert [r.namespace for r in page.items] == ["todo"]
        assert service.state.read(
            SessionRef(work, sid, 0), "todo").data == {"ok": True}

    print("✅ 只列 .state 顶层可见 JSON（忽略 tmp/hidden/非 JSON/子目录）")


# ============================================================
# 3b. 符号链接不被跟随（read_record 视同不存在；list 跳过）
# ============================================================

def test_read_record_rejects_symlink_and_list_skips_it():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_symlink_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        state_dir = state_dir_for(work, sid)
        outside = Path(work) / "outside.json"
        outside.write_text(
            json.dumps({"schema": "evil/v1", "updated_at": 1,
                        "data": {"leak": True}}),
            encoding="utf-8")
        link = state_dir / "linked.json"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            # Windows 非管理员/未开开发者模式不允许创建文件符号链接。
            # 用 Path.is_symlink 守卫注入验证**不跟随**分支本身。
            link.write_text(
                json.dumps({"schema": "evil/v1", "updated_at": 1,
                            "data": {"leak": True}}),
                encoding="utf-8")
            original_is_symlink = Path.is_symlink
            try:
                with mock.patch.object(
                        Path, "is_symlink",
                        lambda self: self == link
                        or original_is_symlink(self)):
                    assert _state_store(work, sid).read_record(
                        "linked") is None
                    _assert_error(
                        lambda: service.state.read(
                            SessionRef(work, sid, 0), "linked"),
                        "state_not_found")
                    assert [r.namespace for r in service.state.list(
                        SessionRef(work, sid, 0)).items] == ["todo"]
            finally:
                link.unlink(missing_ok=True)
                outside.unlink(missing_ok=True)
            print(f"⚠️  环境不允许真实符号链接（{type(exc).__name__}）；"
                  f"已用 is_symlink 守卫验证不跟随分支")
            return
        try:
            # 若跟随链接就会读到 .state 之外的 data；必须视同不存在。
            assert _state_store(work, sid).read_record("linked") is None
            _assert_error(
                lambda: service.state.read(
                    SessionRef(work, sid, 0), "linked"),
                "state_not_found")
            assert [r.namespace for r in service.state.list(
                SessionRef(work, sid, 0)).items] == ["todo"]
        finally:
            link.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)

    print("✅ read_record 拒绝符号链接；list 跳过符号链接")


# ============================================================
# 4. 空 state / 非法 namespace
# ============================================================

def test_empty_state_and_illegal_namespace():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_empty_")
        work = service.work_dir
        sid = _write_session(work)
        ref = SessionRef(work, sid, 0)
        state_dir = state_dir_for(work, sid)

        # 目录尚不存在：list 空页；read 缺 state（且读路径不建目录）。
        assert service.state.list(ref).items == ()
        _assert_error(
            lambda: service.state.read(ref, "todo"), "state_not_found")
        assert not state_dir.exists()

        # 空目录同样返回空页。
        state_dir.mkdir(parents=True)
        assert service.state.list(ref).items == ()

        for bad in ("../todo", "..\\todo", "a/b", "", ".todo", "con"):
            _assert_error(
                lambda key=bad: service.state.read(ref, key),
                "invalid_argument")
        _assert_error(
            lambda: service.state.read(ref, None), "invalid_argument")

    print("✅ 空/缺失 state 可见；路径穿越与非法 namespace ⇒ invalid_argument")


# ============================================================
# 5. 损坏/缺信封 ⇒ state_corrupt，且不暴露路径
# ============================================================

def test_corrupt_state_fail_visible_without_paths():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_corrupt_")
        work = service.work_dir
        sid = _write_session(work)
        ref = SessionRef(work, sid, 0)
        _state_store(work, sid).write("todo", {"ok": True})
        state_dir = state_dir_for(work, sid)

        bad = state_dir / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        try:
            _state_store(work, sid).read_record("bad")
        except StateStoreError:
            pass
        else:
            raise AssertionError("read_record 对损坏文件应抛 StateStoreError")

        exc = _assert_error(
            lambda: service.state.read(ref, "bad"), "state_corrupt")
        assert str(state_dir) not in exc.message
        assert all(
            str(state_dir) not in str(value)
            for value in exc.details.values())
        list_exc = _assert_error(
            lambda: service.state.list(ref), "state_corrupt")
        assert str(state_dir) not in list_exc.message
        bad.unlink()

        for name, payload in (
            ("no_data.json", {"schema": "x/v1", "updated_at": 1}),
            ("no_schema.json", {"updated_at": 1, "data": {}}),
            ("no_updated.json", {"schema": "x/v1", "data": {}}),
        ):
            path = state_dir / name
            path.write_text(json.dumps(payload), encoding="utf-8")
            _assert_error(
                lambda key=path.stem: service.state.read(ref, key),
                "state_corrupt")
            path.unlink()

        # 损坏清除后恢复可读。
        assert [r.namespace for r in service.state.list(ref).items] == [
            "todo"]

    print("✅ 损坏/缺信封 ⇒ state_corrupt；错误消息/details 不含路径")


# ============================================================
# 5b. 只读路径：占用类错误有界重试；非占用错误立即传播
# ============================================================

def test_read_paths_retry_transient_permission_errors():
    """只读路径（read/read_record/list_records）遇占用类错误有界重试。"""
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_read_retry_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        data = {"tasks": [{"id": "t1", "text": "买牛奶"}], "next": 1}
        path = store.write("todo", data)
        raw = path.read_bytes()
        expected_revision = hashlib.sha256(raw).hexdigest()

        original_read_bytes = Path.read_bytes
        calls = {"n": 0}

        def flaky_read_bytes(self):
            if self == path:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise PermissionError(13, "Permission denied", str(self))
                if calls["n"] == 2:
                    busy = OSError("sharing violation")
                    busy.winerror = 32
                    raise busy
            return original_read_bytes(self)

        with mock.patch.object(Path, "read_bytes", flaky_read_bytes):
            assert store.read("todo") == data
            assert calls["n"] == 3, calls["n"]

            calls["n"] = 0
            record = store.read_record("todo")
            assert record is not None
            assert record["data"] == data
            assert record["schema"] == "todo/v1"
            assert record["size_bytes"] == len(raw)
            assert record["revision"] == expected_revision
            assert calls["n"] == 3, calls["n"]

            calls["n"] = 0
            rows = store.list_records()
            assert [row["key"] for row in rows] == ["todo"]
            assert rows[0]["data"] == data
            assert rows[0]["revision"] == expected_revision
            assert calls["n"] == 3, calls["n"]

            calls["n"] = 0
            meta_rows = store.list_records(include_data=False)
            assert "data" not in meta_rows[0]
            assert meta_rows[0]["schema"] == "todo/v1"
            assert meta_rows[0]["size_bytes"] == len(raw)
            assert meta_rows[0]["revision"] == expected_revision
            assert calls["n"] == 3, calls["n"]

    print("✅ 只读路径占用类错误有界重试（第 3 次成功），语义不变")


def test_read_non_transient_errors_propagate_and_corrupt_visible():
    """非占用类错误/FileNotFound 按既有语义；损坏仍 StateStoreError；耗尽原样抛。"""
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_read_noretry_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        path = store.write("todo", {"ok": True})

        original_read_bytes = Path.read_bytes
        calls = {"n": 0}

        def broken_read_bytes(self):
            if self == path:
                calls["n"] += 1
                raise OSError("io failure")
            return original_read_bytes(self)

        with mock.patch.object(Path, "read_bytes", broken_read_bytes):
            for label, fn in (
                ("read", lambda: store.read("todo")),
                ("read_record", lambda: store.read_record("todo")),
                ("list_records", lambda: store.list_records()),
            ):
                calls["n"] = 0
                try:
                    fn()
                except OSError as exc:
                    assert not isinstance(exc, PermissionError), (label, exc)
                else:
                    raise AssertionError(f"{label}：非占用类 OSError 应原样传播")
                assert calls["n"] == 1, (label, calls["n"])

        def missing_read_bytes(self):
            if self == path:
                calls["n"] += 1
                raise FileNotFoundError(2, "No such file", str(self))
            return original_read_bytes(self)

        with mock.patch.object(Path, "read_bytes", missing_read_bytes):
            calls["n"] = 0
            assert store.read("todo") is None
            assert calls["n"] == 1, calls["n"]
            calls["n"] = 0
            assert store.read_record("todo") is None
            assert calls["n"] == 1, calls["n"]
            calls["n"] = 0
            assert store.list_records() == []
            assert calls["n"] == 1, calls["n"]

        def always_busy(self):
            if self == path:
                calls["n"] += 1
                raise PermissionError(13, "Permission denied", str(self))
            return original_read_bytes(self)

        sleeps: list[float] = []
        with mock.patch.object(Path, "read_bytes", always_busy), \
                mock.patch("deeparche.product.tools._state.time.sleep",
                           lambda seconds: sleeps.append(seconds)):
            for label, fn in (
                ("read", lambda: store.read("todo")),
                ("read_record", lambda: store.read_record("todo")),
            ):
                calls["n"] = 0
                sleeps.clear()
                try:
                    fn()
                except PermissionError:
                    pass
                except Exception as exc:                        # noqa: BLE001
                    raise AssertionError(
                        f"{label}：耗尽后应原样抛 PermissionError，实际 {exc!r}")
                else:
                    raise AssertionError(f"{label}：耗尽后应抛 PermissionError")
                assert calls["n"] == 5, (label, calls["n"])
                assert len(sleeps) == 5 and all(s > 0 for s in sleeps), \
                    (label, sleeps)

        state_dir = state_dir_for(work, sid)
        bad = state_dir / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        for label, fn in (
            ("read", lambda: store.read("bad")),
            ("read_record", lambda: store.read_record("bad")),
            ("list_records", lambda: store.list_records()),
        ):
            try:
                fn()
            except StateStoreError:
                pass
            else:
                raise AssertionError(f"{label}：损坏文件仍应抛 StateStoreError")

    print("✅ 非占用错误/缺文件立即按既有语义；耗尽原样抛；损坏仍 StateStoreError")


# ============================================================
# 6. 跨会话 namespace 隔离
# ============================================================

def test_namespace_isolation_between_sessions():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_isolation_")
        work = service.work_dir
        sid_a = _write_session(work, "ses-state-a")
        sid_b = _write_session(work, "ses-state-b")
        _state_store(work, sid_a).write("todo", {"owner": "a"})
        _state_store(work, sid_b).write("goal", {"owner": "b"})
        ref_a = SessionRef(work, sid_a, 0)
        ref_b = SessionRef(work, sid_b, 0)

        assert [r.namespace for r in service.state.list(ref_a).items] == [
            "todo"]
        assert [r.namespace for r in service.state.list(ref_b).items] == [
            "goal"]
        assert service.state.read(ref_a, "todo").data == {"owner": "a"}
        assert service.state.read(ref_b, "goal").data == {"owner": "b"}
        _assert_error(
            lambda: service.state.read(ref_a, "goal"), "state_not_found")
        _assert_error(
            lambda: service.state.read(ref_b, "todo"), "state_not_found")

    print("✅ 两会话 .state namespace 完全隔离")


# ============================================================
# 7. live observer SessionReadHandle：可读且不新增 runtime/attachment
# ============================================================

class _Runtime:
    """最小 fake runtime：只验证 host/observer 路由（不复制产品业务）。"""

    def __init__(self, ref: SessionRef) -> None:
        self.work_dir = ref.work_dir
        self.session_id = ref.session_id
        self.generation = 1
        self.closed = 0
        self._seq = 0
        self._attachments: dict[str, Attachment] = {}

    @property
    def session_ref(self) -> SessionRef:
        return SessionRef(self.work_dir, self.session_id, self.generation)

    def attach(self, role: str = "controller",
               after_seq: int = 0) -> Attachment:
        self._seq += 1
        att = Attachment(
            attachment_id=f"att-{self._seq}",
            session_ref=self.session_ref,
            role=role,
            cursor=int(after_seq),
        )
        self._attachments[att.attachment_id] = att
        return att

    def get_attachment(self, attachment_id: str) -> Attachment | None:
        return self._attachments.get(str(attachment_id))

    def detach(self, attachment_id: str) -> None:
        self._attachments.pop(str(attachment_id), None)

    def detach_all(self) -> None:
        self._attachments.clear()

    def close(self) -> None:
        self.closed += 1


class _Factory:
    def __init__(self) -> None:
        self.runtimes: list[_Runtime] = []

    def __call__(self, ref: SessionRef, *,
                 restore: bool = False) -> _Runtime:
        runtime = _Runtime(ref)
        self.runtimes.append(runtime)
        return runtime


def test_live_observer_handle_does_not_add_runtime():
    with scoped_user_config(prefix="harness_state_home_"):
        work = scratch_path("harness_state_live_")
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        ref = SessionRef(work, sid, 0)

        writer = service.session.open(ref, owner_id="state-r1")
        runtime = factory.runtimes[0]
        assert len(runtime._attachments) == 1          # controller

        reader = service.session.read(ref)
        assert reader.live is True
        assert reader.runtime_attached is True
        assert len(runtime._attachments) == 2          # + observer

        assert [r.namespace for r in service.state.list(reader).items] == [
            "todo"]
        assert service.state.read(reader, "todo").data == {"ok": True}

        # state 访问不新增 runtime/attachment/driver lease。
        assert len(factory.runtimes) == 1
        assert len(runtime._attachments) == 2
        assert service._driver_leases == {}            # noqa: SLF001

        service.session.close(reader)
        assert len(runtime._attachments) == 1
        service.session.close(writer)
        assert service._host.list_sessions() == []     # noqa: SLF001
        assert runtime.closed == 1

    print("✅ live observer SessionReadHandle：可 read/list，未新增 runtime/lease")


# ============================================================
# 7a. R1：live handle 三入口统一校验（closed/伪造/失效）
# ============================================================

def _local_state(
        service: HarnessService) -> tuple[StateAccessService, StateWatchHub]:
    """独立 Hub 的 StateAccessService（避免使用进程级默认 Hub）。"""
    hub = StateWatchHub(StateWatchConfig(
        poll_interval_s=0.05, max_subscriptions=64, max_sessions=16))
    return StateAccessService(service, hub=hub), hub


def _assert_entry_error(fn, method: str, code: str) -> HarnessError:
    exc = _assert_error(fn, code)
    assert exc.details.get("method") == method, exc.details
    return exc


def test_live_handle_closed_or_forged_fail_visible():
    with scoped_user_config(prefix="harness_state_home_"):
        work = scratch_path("harness_state_live_guard_")
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        access, hub = _local_state(service)
        ref = SessionRef(work, sid, 0)
        try:
            writer = service.session.open(ref, owner_id="state-r1")
            reader = service.session.read(ref)
            runtime = factory.runtimes[0]

            # 有效 live handle：三入口可用；不新增 runtime/attachment。
            assert [r.namespace for r in access.list(reader).items] == [
                "todo"]
            assert access.read(reader, "todo").data == {"ok": True}
            watch = access.watch(reader)
            try:
                first = watch.next(timeout=5.0)
                assert first.kind == "snapshot"
                assert watch.session_ref == SessionRef(work, sid, 1)
            finally:
                watch.close()
            assert len(factory.runtimes) == 1
            assert len(runtime._attachments) == 2

            # closed live handle：三入口均 fail-visible。
            service.session.close(reader)
            _assert_entry_error(
                lambda: access.list(reader),
                "state.list", "read_only_live_unavailable")
            _assert_entry_error(
                lambda: access.read(reader, "todo"),
                "state.read", "read_only_live_unavailable")
            _assert_entry_error(
                lambda: access.watch(reader),
                "state.watch", "read_only_live_unavailable")

            # 伪造 live handle（非本 Host 签发）：同样不可用。
            forged = SessionReadHandle(
                session_ref=SessionRef(work, sid, 1),
                live=True, runtime_attached=True)
            _assert_entry_error(
                lambda: access.list(forged),
                "state.list", "read_only_live_unavailable")
            _assert_entry_error(
                lambda: access.read(forged, "todo"),
                "state.read", "read_only_live_unavailable")
            _assert_entry_error(
                lambda: access.watch(forged),
                "state.watch", "read_only_live_unavailable")

            service.session.close(writer)
        finally:
            hub.close()

    print("✅ closed/伪造 live handle：list/read/watch 均 fail-visible（含 method）")


def test_live_handle_generation_change_fails_visible():
    with scoped_user_config(prefix="harness_state_home_"):
        work = scratch_path("harness_state_live_gen_")
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        access, hub = _local_state(service)
        ref = SessionRef(work, sid, 0)
        try:
            writer = service.session.open(ref, owner_id="state-r1")
            reader = service.session.read(ref)
            runtime = factory.runtimes[0]
            assert reader.session_ref.generation == 1

            runtime.generation = 2
            _assert_entry_error(
                lambda: access.list(reader),
                "state.list", "stale_generation")
            _assert_entry_error(
                lambda: access.read(reader, "todo"),
                "state.read", "stale_generation")
            _assert_entry_error(
                lambda: access.watch(reader),
                "state.watch", "stale_generation")

            runtime.generation = 1
            service.session.close(reader)
            service.session.close(writer)
        finally:
            hub.close()

    print("✅ live handle generation 变化：list/read/watch 均 stale_generation")


def test_live_handle_attachment_missing_or_role_changed():
    with scoped_user_config(prefix="harness_state_home_"):
        work = scratch_path("harness_state_live_att_")
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        access, hub = _local_state(service)
        ref = SessionRef(work, sid, 0)
        try:
            writer = service.session.open(ref, owner_id="state-r1")
            reader = service.session.read(ref)
            runtime = factory.runtimes[0]
            observer_id = next(
                aid for aid, att in runtime._attachments.items()
                if att.role == "observer")
            runtime.detach(observer_id)

            exc = _assert_entry_error(
                lambda: access.list(reader),
                "state.list", "attachment_not_found")
            assert work not in exc.message
            _assert_entry_error(
                lambda: access.read(reader, "todo"),
                "state.read", "attachment_not_found")
            _assert_entry_error(
                lambda: access.watch(reader),
                "state.watch", "attachment_not_found")

            # 角色变化：observer -> controller ⇒ permission_denied。
            reader2 = service.session.read(ref)
            entry = service._live_reads[id(reader2)]      # noqa: SLF001
            attachment = runtime.get_attachment(entry["attachment_id"])
            runtime._attachments[attachment.attachment_id] = replace(
                attachment, role="controller")
            _assert_entry_error(
                lambda: access.list(reader2),
                "state.list", "permission_denied")
            _assert_entry_error(
                lambda: access.read(reader2, "todo"),
                "state.read", "permission_denied")
            _assert_entry_error(
                lambda: access.watch(reader2),
                "state.watch", "permission_denied")

            service.session.close(reader2)
            service.session.close(reader)
            service.session.close(writer)
        finally:
            hub.close()

    print("✅ attachment 缺失/角色变化：list/read/watch 均 fail-visible")


def test_session_ref_nonzero_generation_checked_against_runtime():
    with scoped_user_config(prefix="harness_state_home_"):
        work = scratch_path("harness_state_ref_gen_")
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        access, hub = _local_state(service)
        try:
            writer = service.session.open(
                SessionRef(work, sid, 0), owner_id="state-r1")

            # generation 0 = 未知：只查 catalog；1 = 与 runtime 一致。
            assert access.read(
                SessionRef(work, sid, 0), "todo").data == {"ok": True}
            assert access.read(
                SessionRef(work, sid, 1), "todo").data == {"ok": True}
            watch = access.watch(SessionRef(work, sid, 1))
            try:
                assert watch.next(timeout=5.0).kind == "snapshot"
            finally:
                watch.close()

            _assert_entry_error(
                lambda: access.list(SessionRef(work, sid, 99)),
                "state.list", "stale_generation")
            _assert_entry_error(
                lambda: access.read(SessionRef(work, sid, 99), "todo"),
                "state.read", "stale_generation")
            _assert_entry_error(
                lambda: access.watch(SessionRef(work, sid, 99)),
                "state.watch", "stale_generation")

            factory.runtimes[0].generation = 2
            _assert_entry_error(
                lambda: access.list(SessionRef(work, sid, 1)),
                "state.list", "stale_generation")
            factory.runtimes[0].generation = 1

            service.session.close(writer)
            # runtime 已关闭：generation 无已知 runtime 可比，仅查 catalog。
            assert [r.namespace for r in access.list(
                SessionRef(work, sid, 99)).items] == ["todo"]
        finally:
            hub.close()

    print("✅ SessionRef 非零 generation 与已知 runtime 不一致 ⇒ stale_generation")


def test_durable_handle_and_session_ref_not_regressed():
    with scoped_user_config(prefix="harness_state_home_"):
        service = _service("harness_state_regress_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"ok": True})
        access, hub = _local_state(service)
        try:
            durable = service.session.read(SessionRef(work, sid, 0))
            assert durable.live is False
            assert durable.runtime_attached is False

            assert [r.namespace for r in access.list(durable).items] == [
                "todo"]
            assert access.read(durable, "todo").data == {"ok": True}
            watch = access.watch(durable)
            try:
                assert watch.next(timeout=5.0).kind == "snapshot"
                assert watch.session_ref == SessionRef(work, sid, 0)
            finally:
                watch.close()

            # durable 句柄携带非零 generation 时不比对 runtime（既有行为）。
            durable_gen = SessionReadHandle(
                session_ref=SessionRef(work, sid, 7), mode="read_only",
                live=False, runtime_attached=False)
            assert access.read(durable_gen, "todo").data == {"ok": True}

            # 未打开 runtime：SessionRef 非零 generation 仅经 catalog。
            assert [r.namespace for r in access.list(
                SessionRef(work, sid, 7)).items] == ["todo"]
            assert service._host.list_sessions() == []    # noqa: SLF001
        finally:
            hub.close()

    print("✅ durable handle / SessionRef 行为不回归（不打开 runtime）")


def test_public_exports_and_read_only_surface():
    from deeparche.product import harness as pkg

    for name, obj in (
        ("StateAccessService", StateAccessService),
        ("MetadataView", MetadataView),
        ("StateRecord", StateRecord),
        ("StateChange", StateChange),
        ("StateWatch", StateWatch),
    ):
        assert getattr(pkg, name) is obj, name
        assert name in pkg.__all__, name

    public = {name for name in dir(StateAccessService)
              if not name.startswith("_")}
    assert public == {"list", "read", "watch"}, public
    print("✅ harness 公共导出 state DTO/watch；只读面仅 list/read/watch")


def main() -> int:
    tests = [
        test_durable_read_handle_read_list,
        test_session_ref_is_validated_and_bare_id_rejected,
        test_list_only_top_level_visible_json,
        test_read_record_rejects_symlink_and_list_skips_it,
        test_empty_state_and_illegal_namespace,
        test_corrupt_state_fail_visible_without_paths,
        test_read_paths_retry_transient_permission_errors,
        test_read_non_transient_errors_propagate_and_corrupt_visible,
        test_namespace_isolation_between_sessions,
        test_live_observer_handle_does_not_add_runtime,
        test_live_handle_closed_or_forged_fail_visible,
        test_live_handle_generation_change_fails_visible,
        test_live_handle_attachment_missing_or_role_changed,
        test_session_ref_nonzero_generation_checked_against_runtime,
        test_durable_handle_and_session_ref_not_regressed,
        test_public_exports_and_read_only_surface,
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
        print(f"\nHarness State Access R1 测试: "
              f"{len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        return 1
    print(f"\nHarness State Access R1 测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    setup_stdout()
    sys.exit(main())
