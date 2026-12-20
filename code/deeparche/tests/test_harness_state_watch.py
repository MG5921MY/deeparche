#!/usr/bin/env python3
"""Harness State Access R2（watch）/ PLAN-000470 R1（进程级 Hub）测试。

覆盖 OUT-000788 / PLAN-000469 R2 与 PLAN-000470 R1：

- 首项 `snapshot`（metadata-only，无完整 data）；随后 `updated`/`deleted`；
- snapshot 与 baseline 之间的变化按 revision 去重后作为 `updated`；
- revision 未变不重复发；快速连续写合并（每 namespace 最新待发）；
- 进程级共享 `StateWatchHub`：一个轮询线程（不是每订阅一个）；多个
  HarnessService 共享 default hub；多订阅同 session 每 tick 只 scan 一次；
- 每订阅独立 snapshot/baseline；新订阅立即 baseline；
- Hub 无订阅停止、可重启；close 只退订；GC 自动退订；
- 单 session 扫描错误只 fail 该 session 订阅，不杀 Hub；
- 上限保护线（max_subscriptions/max_sessions）⇒ `state_watch_limit`，
  details 含 current/max；接近上限 warning 只发一次；并发注册不越过
  上限且不残留空 group；
- 慢 baseline 扫描不持 Hub 锁（不阻塞 tick/其他注册）；慢消费者不阻塞
  其他订阅，队列按 namespace coalesce（有界）；
- 同 work_dir 两进程各自 Hub：只共享文件系统（变化各自可见），订阅
  不共享内存；
- 进程级配置只认用户级 `[state_watch]`，支持显式注入；
- namespaces 过滤；include_initial=False 时不发 snapshot；
- 会话引用仍走 catalog 校验；不打开 runtime/lease；无 write/delete；
- R2 watch 生命周期绑定：live handle close / generation 变化 / attachment
  缺失 / observer 角色变化 ⇒ 该订阅 fail-visible 并停止（下次 tick）；
  durable handle / SessionRef 在 session 删除/移动后 fail-visible；不自动
  rebind 到新路径/新 generation；兄弟订阅/其他会话继续；
- watch/状态写入不追加 EventLog（无模型事件），latest_seq 不变；
- 事件不含完整 data；扫描到损坏文件 ⇒ 可见 `state_corrupt`，不泄漏路径。

运行：python code/deeparche/tests/test_harness_state_watch.py
"""

import gc
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import warnings
import weakref
from dataclasses import replace
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))

from deeparche.tests._test_bootstrap import (  # noqa: E402
    scratch_path,
    scoped_user_config,
    setup_stdout,
)
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402
from deeparche.tests.support.state_fixture import (  # noqa: E402
    ToolStateStore,
    state_dir_for,
    state_store_for,
)

from deeparche.product.api.display import Attachment, SessionRef  # noqa: E402
from deeparche.product.harness import (  # noqa: E402
    HarnessError,
    HarnessService,
    StateAccessService,
)
from deeparche.product.harness.state_access import StateRecord  # noqa: E402
from deeparche.product.harness.state_watch import (  # noqa: E402
    StateChange,
    StateWatch,
    StateWatchConfig,
    StateWatchHub,
    get_default_state_watch_hub,
    reset_for_tests,
)
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402


# ============================================================
# 夹具/工具
# ============================================================

def _service(prefix: str) -> HarnessService:
    return HarnessService(scratch_path(prefix))


def _write_session(work: str, sid: str = "ses-watch") -> str:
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


def _fast_config(**overrides) -> StateWatchConfig:
    values = {
        "poll_interval_s": 0.02,
        "max_subscriptions": 512,
        "max_sessions": 64,
    }
    values.update(overrides)
    return StateWatchConfig(**values)


def _reset_hub(**overrides) -> StateWatchHub:
    """替换进程级 default hub：快速轮询 + 宽上限，避免跨用例线程/配置污染。"""
    return reset_for_tests(_fast_config(**overrides))


def _watch_threads() -> list[threading.Thread]:
    """进程内 Hub 轮询线程（名字前缀 `state-watch`，含旧前缀兼容计数）。"""
    return [t for t in threading.enumerate()
            if t.name.startswith("state-watch") and t.is_alive()]


def _wait_until(predicate, timeout: float = 3.0, message: str = "条件未满足"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def _wait_tick_gap(hub: StateWatchHub, poll_s: float) -> None:
    """等到刚完成一次 tick 后的空闲窗口（避免 Windows 上删/移目录与扫描竞争）。"""
    before = hub.tick_count
    _wait_until(
        lambda: hub.tick_count > before,
        timeout=max(2.0, poll_s * 4),
        message="Hub 未继续轮询")
    time.sleep(min(0.05, poll_s / 4))


def _next_matching(watch: StateWatch, kind: str, namespace: str | None = None,
                   timeout: float = 5.0) -> StateChange:
    """取下一个匹配事件（丢弃不匹配项；仅用于已知单调的用例）。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f"等待 kind={kind} namespace={namespace} 超时")
        change = watch.next(timeout=remaining)
        if change.kind == kind and (
                namespace is None or change.namespace == namespace):
            return change


def _expect_timeout(watch: StateWatch, timeout: float = 0.4) -> None:
    try:
        change = watch.next(timeout=timeout)
    except TimeoutError:
        return
    raise AssertionError(
        f"不应有变更，实际收到 {change.kind}:{change.namespace!r}")


def _expect_watch_error(
        watch: StateWatch, code: str, timeout: float = 5.0) -> HarnessError:
    try:
        change = watch.next(timeout=timeout)
    except HarnessError as exc:
        assert exc.code == code, f"期望 {code}，实际 {exc.code}: {exc}"
        assert exc.details.get("method") == "state.watch", exc.details
        return exc
    raise AssertionError(
        f"期望 HarnessError({code})，实际收到 {change.kind}:{change.namespace!r}")


def _expect_stopped(watch: StateWatch) -> None:
    try:
        change = watch.next(timeout=0.2)
    except StopIteration:
        return
    raise AssertionError(
        f"失败停止后不应再发变更，实际 {change.kind}:{change.namespace!r}")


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


def _revision_of(store: ToolStateStore, key: str) -> str:
    return hashlib.sha256(store.path_for(key).read_bytes()).hexdigest()


def _record(name: str, revision: str) -> StateRecord:
    return StateRecord(
        namespace=name, schema=f"{name}/v1", updated_at=1.0,
        data=None, size_bytes=2, revision=revision)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _wait_for_files(directory: Path, prefix: str, count: int,
                    timeout: float = 30.0) -> list[Path]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        files = sorted(directory.glob(f"{prefix}-*.json"))
        if len(files) >= count:
            return files
        time.sleep(0.02)
    raise AssertionError(
        f"等待 {count} 个 {prefix}-*.json 超时：{directory}")


#: 多进程边界用子脚本：每个进程**自建** Hub（不共享父进程内存），只通过
#: 共享 work_dir 的文件系统感知 `.state` 变化。结果写 JSON 供父进程核对。
_CHILD_WATCH_SCRIPT = r'''
import json
import os
import sys
import threading

code_dir, work, sid, outdir = sys.argv[1:5]
sys.path.insert(0, code_dir)

from deeparche.product.api.display import SessionRef
from deeparche.product.harness import HarnessService, StateAccessService
from deeparche.product.harness.state_watch import (
    StateWatchConfig,
    StateWatchHub,
)


def write_json(path, payload):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def hub_threads():
    return sorted(
        t.name for t in threading.enumerate()
        if t.name.startswith("state-watch"))


hub = StateWatchHub(StateWatchConfig(poll_interval_s=0.03))
service = HarnessService(work)
access = StateAccessService(service, hub=hub)
watch = access.watch(SessionRef(work, sid, 0))
snapshot = watch.next(timeout=15.0)
write_json(os.path.join(outdir, "snap-{}.json".format(os.getpid())), {
    "pid": os.getpid(),
    "kind": snapshot.kind,
    "revision": snapshot.records[0].revision if snapshot.records else "",
    "subscriptions": hub.subscription_count,
    "sessions": hub.session_count,
    "hub_threads": hub_threads(),
    "hub_id": id(hub),
})
while True:
    change = watch.next(timeout=15.0)
    if change.kind == "updated" and change.namespace == "todo":
        write_json(os.path.join(outdir, "upd-{}.json".format(os.getpid())), {
            "pid": os.getpid(),
            "revision": change.revision,
            "subscriptions": hub.subscription_count,
            "sessions": hub.session_count,
            "hub_threads": hub_threads(),
            "hub_id": id(hub),
        })
        break
watch.close()
'''


# ============================================================
# 1. snapshot → updated → deleted；close 停止
# ============================================================

def test_initial_update_delete_and_close():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        service = _service("harness_watch_life_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"n": 1})
        ref = SessionRef(work, sid, 0)
        before_threads = len(_watch_threads())

        # durable SessionReadHandle 也可 watch；不打开 runtime/lease。
        handle = service.session.read(ref)
        watch = service.state.watch(handle)
        try:
            assert isinstance(watch, StateWatch)
            assert len(_watch_threads()) == before_threads + 1
            assert watch.session_ref == ref
            assert hub is get_default_state_watch_hub()

            first = watch.next(timeout=5.0)
            assert first.kind == "snapshot"
            assert first.namespace == ""
            assert "data" not in StateChange.__dataclass_fields__
            assert [r.namespace for r in first.records] == ["todo"]
            snap = first.records[0]
            assert snap.data is None
            assert snap.schema == "todo/v1"
            assert snap.revision == _revision_of(store, "todo")
            assert snap.size_bytes > 0

            assert service._host.list_sessions() == []       # noqa: SLF001
            assert service._driver_leases == {}              # noqa: SLF001

            store.write("todo", {"n": 2})
            updated = _next_matching(watch, "updated", "todo")
            assert updated.revision == _revision_of(store, "todo")
            assert updated.revision != snap.revision
            assert updated.schema == "todo/v1"
            assert updated.size_bytes > 0
            assert updated.records == ()
            assert not hasattr(updated, "data")

            store.delete("todo")
            deleted = _next_matching(watch, "deleted", "todo")
            assert deleted.revision == ""
            assert deleted.schema == ""
            assert deleted.size_bytes == 0
            assert deleted.records == ()
        finally:
            watch.close()
        assert watch.closed is True
        _wait_until(lambda: len(_watch_threads()) == before_threads
                    and not hub.running,
                    message="最后一个订阅 close 后 Hub 线程应停止")
        try:
            watch.next(timeout=0.2)
        except StopIteration:
            pass
        else:
            raise AssertionError("close 且队列读空后应 StopIteration")
        watch.close()                                        # 幂等

    print("✅ snapshot → updated → deleted；close 退订且无订阅后线程停止")


# ============================================================
# 2. revision 去重 + 快速写合并
# ============================================================

def test_revision_dedupe_and_rapid_writes_coalesce():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()
        service = _service("harness_watch_rev_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 0})
        ref = SessionRef(work, sid, 0)
        watch = service.state.watch(ref)
        try:
            snap = watch.next(timeout=5.0)
            assert snap.kind == "snapshot"
            path = store.path_for("todo")
            raw = path.read_bytes()
            # 原子替换为**完全相同字节** ⇒ revision 不变 ⇒ 不得发事件。
            tmp = path.with_name(".same.json.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, path)
            _expect_timeout(watch, 0.5)

            # 快速连续写：每个 namespace 只保留最新待发（允许中间 revision
            # 被某次轮询看到，但同一 revision 不得重复发）。
            for value in range(1, 7):
                store.write("todo", {"v": value})
            final_revision = _revision_of(store, "todo")
            seen: list[str] = []
            deadline = time.monotonic() + 5.0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("未观察到最终 revision")
                change = watch.next(timeout=remaining)
                assert change.kind == "updated", change
                assert change.namespace == "todo"
                assert change.records == ()
                assert not hasattr(change, "data")
                seen.append(change.revision)
                if change.revision == final_revision:
                    break
            assert len(seen) == len(set(seen)), f"revision 重复：{seen}"
            assert 1 <= len(seen) <= 6
            _expect_timeout(watch, 0.4)                      # 无重复尾巴
        finally:
            watch.close()

    print("✅ revision 未变不发；快速写合并且无重复 revision")


# ============================================================
# 2a. 慢消费者：不阻塞其他订阅；队列按 namespace coalesce（有界）
# ============================================================

def test_slow_consumer_does_not_block_others_and_coalesces():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.03)
        service = _service("harness_watch_slow_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 0})
        ref = SessionRef(work, sid, 0)
        slow = service.state.watch(ref)
        fast = service.state.watch(ref)
        try:
            assert slow.next(timeout=5.0).kind == "snapshot"
            assert fast.next(timeout=5.0).kind == "snapshot"

            for value in range(1, 9):
                store.write("todo", {"v": value})
            final_revision = _revision_of(store, "todo")

            # slow 完全不消费；fast 仍能及时看到最终 revision。
            deadline = time.monotonic() + 10.0
            while True:
                remaining = deadline - time.monotonic()
                assert remaining > 0, "fast 订阅被慢消费者阻塞"
                change = fast.next(timeout=remaining)
                assert change.kind == "updated" and \
                    change.namespace == "todo", change
                if change.revision == final_revision:
                    break
            assert hub.subscription_count == 2

            # 等两拍，确保最终 revision 已 fanout 到 slow 的队列。
            tick_at_final = hub.tick_count
            _wait_until(
                lambda: hub.tick_count >= tick_at_final + 2,
                timeout=5.0, message="Hub 未继续轮询")
            # 8 次写只为该 namespace 保留**一条**待发（有界/合并）。
            change = slow.next(timeout=2.0)
            assert change.kind == "updated" and change.namespace == "todo"
            assert change.revision == final_revision, change
            _expect_timeout(slow, 0.4)                       # 无第二条待发
        finally:
            slow.close()
            fast.close()

    print("✅ 慢消费者不阻塞 fast；8 次写合并为 1 条待发（有界队列）")


# ============================================================
# 3. 多订阅者共享 Hub；关闭一个不影响另一个
# ============================================================

def test_multiple_subscribers_and_close_isolation():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        service = _service("harness_watch_multi_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        ref = SessionRef(work, sid, 0)
        before_threads = len(_watch_threads())
        first = service.state.watch(ref)
        second = service.state.watch(ref)
        try:
            # 进程级 Hub：两个订阅只多一个轮询线程，且只 scan 一个 session。
            assert len(_watch_threads()) == before_threads + 1
            assert hub.subscription_count == 2
            assert hub.session_count == 1
            assert first.next(timeout=5.0).kind == "snapshot"
            assert second.next(timeout=5.0).kind == "snapshot"

            store.write("todo", {"v": 2})
            rev2 = _revision_of(store, "todo")
            one = _next_matching(first, "updated", "todo")
            two = _next_matching(second, "updated", "todo")
            assert one.revision == two.revision == rev2

            first.close()
            assert len(_watch_threads()) == before_threads + 1
            assert hub.subscription_count == 1
            store.write("todo", {"v": 3})
            rev3 = _revision_of(store, "todo")
            assert _next_matching(second, "updated", "todo").revision == rev3

            try:
                first.next(timeout=0.2)
            except StopIteration:
                pass
            else:
                raise AssertionError("已关闭订阅不得再发变更")
        finally:
            first.close()
            second.close()
        _wait_until(lambda: len(_watch_threads()) == before_threads,
                    message="全部订阅关闭后 Hub 线程应停止")

    print("✅ 多订阅共享一个 Hub 线程；关闭一个不影响另一个")


# ============================================================
# 4. namespaces 过滤 + include_initial=False
# ============================================================

def test_namespace_filter_and_no_initial():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()
        service = _service("harness_watch_filter_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        store.write("goal", {"v": 1})
        ref = SessionRef(work, sid, 0)

        watch = service.state.watch(
            ref, namespaces=["todo", "extra"], include_initial=False)
        try:
            assert watch.namespaces == ("extra", "todo")
            _expect_timeout(watch, 0.4)                      # 无 snapshot

            store.write("goal", {"v": 2})                    # 未订阅
            _expect_timeout(watch, 0.4)

            store.write("todo", {"v": 2})
            assert _next_matching(
                watch, "updated", "todo").revision == _revision_of(
                    store, "todo")

            store.write("extra", {"v": 1})                   # 订阅但初始不存在
            assert _next_matching(
                watch, "updated", "extra").revision == _revision_of(
                    store, "extra")
            store.delete("extra")
            _next_matching(watch, "deleted", "extra")
        finally:
            watch.close()

        # include_initial=True + 过滤：snapshot 只含被订阅 namespace。
        watch = service.state.watch(ref, namespaces=["todo"])
        try:
            snap = watch.next(timeout=5.0)
            assert snap.kind == "snapshot"
            assert [r.namespace for r in snap.records] == ["todo"]
        finally:
            watch.close()

    print("✅ namespaces 过滤；include_initial=False 不发 snapshot")


# ============================================================
# 5. snapshot 与 baseline 间变化：按 revision 去重后作为 updated
# ============================================================

def test_snapshot_baseline_gap_deduped_updates():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        work = scratch_path("harness_watch_gap_")
        sid = _write_session(work, "ses-watch-gap")
        ref = SessionRef(work, sid, 0)
        calls = {"n": 0}

        def scan() -> dict[str, StateRecord]:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"todo": _record("todo", "r1"),
                        "done": _record("done", "d1")}
            if calls["n"] == 2:
                return {"todo": _record("todo", "r1"),
                        "plan": _record("plan", "p1")}
            return {"todo": _record("todo", "r1"),
                    "plan": _record("plan", "p1")}

        watch = hub.subscribe(
            scan, session_key=str(Path(work) / "ses-watch-gap" / ".state"),
            session_ref=ref)
        try:
            snapshot = watch.next(timeout=2.0)
            assert snapshot.kind == "snapshot"
            assert [r.namespace for r in snapshot.records] == ["done", "todo"]
            assert snapshot.records[1].revision == "r1"

            # baseline 相对 snapshot：plan 新增 ⇒ updated；done 消失 ⇒
            # deleted；todo revision 未变 ⇒ 不重复发。
            assert watch.next(timeout=2.0) == StateChange(
                kind="updated", namespace="plan", schema="plan/v1",
                updated_at=1.0, size_bytes=2, revision="p1")
            assert watch.next(timeout=2.0) == StateChange(
                kind="deleted", namespace="done")
            _expect_timeout(watch, 0.3)
            assert calls["n"] >= 3                            # 已开始轮询
        finally:
            watch.close()

    print("✅ snapshot/baseline 差异按 revision 去重后发 updated/deleted")


# ============================================================
# 6. 入口校验；不打开 runtime/lease；不创建轮询线程
# ============================================================

def test_watch_rejects_bad_inputs_without_runtime():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()
        service = _service("harness_watch_bad_")
        work = service.work_dir
        sid = _write_session(work)
        ref = SessionRef(work, sid, 0)
        before_threads = len(_watch_threads())

        _assert_error(
            lambda: service.state.watch(SessionRef(work, "ses-missing", 0)),
            "session_not_found")
        _assert_error(lambda: service.state.watch(sid), "invalid_argument")
        _assert_error(
            lambda: service.state.watch(ref, namespaces="todo"),
            "invalid_argument")
        _assert_error(
            lambda: service.state.watch(ref, namespaces=["../todo"]),
            "invalid_argument")
        _assert_error(
            lambda: service.state.watch(ref, namespaces=[None]),
            "invalid_argument")
        _assert_error(
            lambda: service.state.watch(ref, include_initial="yes"),
            "invalid_argument")

        assert len(_watch_threads()) == before_threads
        assert service._host.list_sessions() == []          # noqa: SLF001
        assert service._driver_leases == {}                 # noqa: SLF001
        assert not hasattr(service.state, "write")
        assert not hasattr(service.state, "delete")

    print("✅ watch 入口经 catalog 校验；非法参数不建线程/不开 runtime")


# ============================================================
# 6a. watch 不写 EventLog / 不产生模型事件
# ============================================================

def test_watch_does_not_emit_events():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()
        service = _service("harness_watch_noevent_")
        work = service.work_dir
        sid = _write_session(work)
        ref = SessionRef(work, sid, 0)
        before = service.session.state(ref)
        watch = service.state.watch(ref)
        try:
            assert watch.next(timeout=5.0).kind == "snapshot"
            _state_store(work, sid).write("todo", {"v": 1})
            change = _next_matching(watch, "updated", "todo")
            assert change.revision
            after = service.session.state(ref)
            assert after.latest_seq == before.latest_seq
            assert after.count_state == before.count_state
        finally:
            watch.close()

    print("✅ watch/状态写入不追加 EventLog（latest_seq 不变，无模型事件）")


# ============================================================
# 6b. 不 close 直接丢弃（无订阅者）⇒ 自动退订，Hub 线程停止
# ============================================================

def test_gc_stops_polling_without_close():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        service = _service("harness_watch_gc_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"v": 1})
        ref = SessionRef(work, sid, 0)
        before_threads = len(_watch_threads())

        watch = service.state.watch(ref)
        assert watch.next(timeout=5.0).kind == "snapshot"
        assert len(_watch_threads()) == before_threads + 1
        assert hub.subscription_count == 1
        del watch
        gc.collect()
        _wait_until(lambda: len(_watch_threads()) == before_threads
                    and hub.subscription_count == 0,
                    message="无人持有 watch 时应自动退订并停止轮询")
        assert hub.session_count == 0

    print("✅ 丢弃 watch（无订阅者）后自动退订、轮询线程停止")


# ============================================================
# 7. 轮询遇到损坏文件：可见失败、停轮询、不泄漏路径
# ============================================================

def test_corrupt_during_watch_fails_visible():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()
        service = _service("harness_watch_corrupt_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"ok": True})
        ref = SessionRef(work, sid, 0)
        state_dir = state_dir_for(work, sid)
        watch = service.state.watch(ref)
        try:
            assert watch.next(timeout=5.0).kind == "snapshot"
            bad = state_dir / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            try:
                change = watch.next(timeout=5.0)
            except HarnessError as exc:
                assert exc.code == "state_corrupt", exc.code
                assert str(state_dir) not in exc.message
                assert all(
                    str(state_dir) not in str(value)
                    for value in exc.details.values())
            else:
                raise AssertionError(f"应收到 state_corrupt，实际 {change}")
            assert watch.closed is True
            try:
                watch.next(timeout=0.2)
            except StopIteration:
                pass
            else:
                raise AssertionError("失败停止后应 StopIteration")
        finally:
            bad = state_dir / "bad.json"
            if bad.exists():
                bad.unlink()
            watch.close()

    print("✅ watch 扫描损坏文件 ⇒ state_corrupt，停轮询且不泄漏路径")


# ============================================================
# 8. Hub：一个线程；同 session 多 namespace 每 tick 只 scan 一次
# ============================================================

def test_hub_single_thread_and_scan_once():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        work = scratch_path("harness_watch_hub_scan_")
        ref = SessionRef(work, "ses-hub-scan", 0)
        key = str(Path(work) / "ses-hub-scan" / ".state")
        rows = {"todo": _record("todo", "r1"),
                "goal": _record("goal", "g1")}
        calls = {"n": 0}

        def scan() -> dict[str, StateRecord]:
            calls["n"] += 1
            return dict(rows)

        before_threads = len(_watch_threads())
        watches = [
            hub.subscribe(
                scan, session_key=key, session_ref=ref,
                namespaces=("todo",) if index % 2 == 0 else ("goal",))
            for index in range(32)
        ]
        try:
            assert len(_watch_threads()) == before_threads + 1
            assert hub.session_count == 1
            assert hub.subscription_count == 32
            for watch in watches:
                assert watch.next(timeout=2.0).kind == "snapshot"

            # 活体 spy：订阅仍全部存活时，scan 次数跟随 tick，不随
            # 32 个订阅/namespace 放大。
            tick_before = hub.tick_count
            calls_before = calls["n"]
            _wait_until(
                lambda: hub.tick_count - tick_before >= 3,
                timeout=3.0, message="Hub 未继续轮询")
            tick_delta = hub.tick_count - tick_before
            scan_delta = calls["n"] - calls_before
            assert tick_delta - 1 <= scan_delta <= tick_delta + 1, (
                scan_delta, tick_delta)
            # 先退订，等 Hub 线程停止后读取最终计数（无 in-flight tick）。
        finally:
            for watch in watches:
                watch.close()
        _wait_until(lambda: not hub.running, message="无订阅后 Hub 线程未停止")
        stats = hub.stats()
        assert stats["ticks"] > 0
        # 一个 session 有订阅 ⇒ 每 tick 恰好一次 scan（baseline 不计入）。
        assert stats["scans"] == stats["ticks"], stats
        assert stats["subscriptions"] == 0 and stats["sessions"] == 0
        assert calls["n"] >= 64         # 32 个订阅 × 2 次 baseline + ticks

    print("✅ 32 订阅 = 1 个 Hub 线程；同 session 每 tick 只 scan 一次")


# ============================================================
# 8a. 慢 baseline 扫描不持 Hub 锁：不阻塞 tick/其他注册
# ============================================================

def test_slow_baseline_does_not_block_tick_or_registration():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        work = scratch_path("harness_watch_slowbase_")
        ref = SessionRef(work, "ses-slowbase", 0)
        rows = {"todo": _record("todo", "r1")}
        scan_started = threading.Event()
        holder: dict[str, object] = {}

        def fast_scan() -> dict[str, StateRecord]:
            return dict(rows)

        def slow_scan() -> dict[str, StateRecord]:
            scan_started.set()
            time.sleep(0.25)
            return dict(rows)

        watcher = hub.subscribe(
            fast_scan, session_key=str(Path(work) / "a" / ".state"),
            session_ref=ref)
        try:
            assert watcher.next(timeout=5.0).kind == "snapshot"
            ticks_before = hub.tick_count

            def slow_subscribe() -> None:
                try:
                    holder["watch"] = hub.subscribe(
                        slow_scan,
                        session_key=str(Path(work) / "b" / ".state"),
                        session_ref=ref)
                except BaseException as exc:        # noqa: BLE001
                    holder["error"] = exc

            thread = threading.Thread(
                target=slow_subscribe, name="slow-baseline-subscribe")
            thread.start()
            try:
                assert scan_started.wait(timeout=3.0), "慢 baseline 未开始"
                # 慢 scan 进行中：其他 session 的注册必须立即完成。
                started = time.monotonic()
                other = hub.subscribe(
                    fast_scan, session_key=str(Path(work) / "c" / ".state"),
                    session_ref=ref)
                register_elapsed = time.monotonic() - started
            finally:
                thread.join(timeout=5.0)
            assert not thread.is_alive(), "slow subscribe 未结束"
            assert "error" not in holder, holder.get("error")
            # 两次 0.25s 的慢 baseline 期间 Hub 仍在 tick（此前完全停摆）。
            ticks_during = hub.tick_count - ticks_before
            assert ticks_during >= 5, ticks_during
            assert register_elapsed < 0.2, register_elapsed
            assert holder["watch"].next(timeout=2.0).kind == "snapshot"
            assert other.next(timeout=2.0).kind == "snapshot"
            other.close()
            holder["watch"].close()
        finally:
            watcher.close()
        _wait_until(lambda: not hub.running, message="无订阅后 Hub 应停止")

    print("✅ 慢 baseline 不阻塞 Hub tick / 其他注册（锁外扫描）")


# ============================================================
# 9. 多 HarnessService 共享 default hub；可注入 hub
# ============================================================

def test_multiple_services_share_default_hub():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        first_service = _service("harness_watch_svc_a_")
        second_service = _service("harness_watch_svc_b_")
        first_sid = _write_session(first_service.work_dir)
        second_sid = _write_session(second_service.work_dir)
        first_store = _state_store(first_service.work_dir, first_sid)
        second_store = _state_store(second_service.work_dir, second_sid)
        first_store.write("todo", {"v": 1})
        second_store.write("todo", {"v": 1})
        before_threads = len(_watch_threads())

        first = first_service.state.watch(
            SessionRef(first_service.work_dir, first_sid, 0))
        second = second_service.state.watch(
            SessionRef(second_service.work_dir, second_sid, 0))
        try:
            assert len(_watch_threads()) == before_threads + 1
            assert hub is get_default_state_watch_hub()
            assert first_service.state._watch_hub() \
                is second_service.state._watch_hub()        # noqa: SLF001
            assert hub.session_count == 2
            assert first.next(timeout=5.0).kind == "snapshot"
            assert second.next(timeout=5.0).kind == "snapshot"

            first_store.write("todo", {"v": 2})
            second_store.write("todo", {"v": 2})
            assert _next_matching(first, "updated", "todo").revision == \
                _revision_of(first_store, "todo")
            assert _next_matching(second, "updated", "todo").revision == \
                _revision_of(second_store, "todo")
        finally:
            first.close()
            second.close()
        _wait_until(lambda: len(_watch_threads()) == before_threads,
                    message="两个服务订阅关闭后 Hub 线程应停止")

    print("✅ 多 HarnessService 共享 default hub（一个线程，多 session）")


def test_state_access_service_accepts_injected_hub():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()                                     # 隔离 default hub
        service = _service("harness_watch_inject_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"v": 1})
        hub = StateWatchHub(_fast_config())
        access = StateAccessService(service, hub=hub)
        watch = access.watch(SessionRef(work, sid, 0))
        try:
            assert hub.subscription_count == 1
            assert watch.next(timeout=5.0).kind == "snapshot"
        finally:
            watch.close()
        _wait_until(lambda: not hub.running, message="注入 hub 无订阅后应停止")

    print("✅ StateAccessService(hub=...) 使用注入 Hub")


# ============================================================
# 9a. 同 work_dir 两进程：各自 Hub，只共享文件系统
# ============================================================

def test_two_processes_share_filesystem_not_hub():
    with scoped_user_config(prefix="harness_watch_home_"):
        parent_hub = _reset_hub()
        work = scratch_path("harness_watch_proc_")
        sid = _write_session(work, "ses-proc")
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        rev1 = _revision_of(store, "todo")
        outdir = Path(scratch_path("harness_watch_proc_out_"))
        script = outdir / "child_watch.py"
        script.write_text(_CHILD_WATCH_SCRIPT, encoding="utf-8")

        env = dict(os.environ)
        env["PYTHONPATH"] = str(code_dir)
        env["PYTHONUTF8"] = "1"
        procs = [
            subprocess.Popen(
                [sys.executable, str(script), str(code_dir), work, sid,
                 str(outdir)],
                cwd=str(outdir), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
                creationflags=NO_WINDOW_FLAGS)
            for _ in range(2)
        ]
        try:
            snaps = [
                _read_json(path)
                for path in _wait_for_files(outdir, "snap", 2)]
            assert {item["kind"] for item in snaps} == {"snapshot"}
            assert all(item["revision"] == rev1 for item in snaps)
            # 每个子进程各自 1 个 Hub、1 个线程、1 个订阅。
            assert all(item["subscriptions"] == 1 for item in snaps)
            assert all(item["sessions"] == 1 for item in snaps)
            assert all(
                item["hub_threads"] == ["state-watch-hub"]
                for item in snaps)
            # 父进程 default hub 看不到子进程订阅 ⇒ 不共享内存。
            assert parent_hub is get_default_state_watch_hub()
            assert parent_hub.subscription_count == 0
            assert parent_hub.session_count == 0
            assert parent_hub.running is False

            # 文件系统变化对两个进程各自可见（轮询间隔 30ms）。
            store.write("todo", {"v": 2})
            rev2 = _revision_of(store, "todo")
            updates = [
                _read_json(path)
                for path in _wait_for_files(outdir, "upd", 2)]
            assert all(item["revision"] == rev2 for item in updates)
            assert all(item["subscriptions"] == 1 for item in updates)
            assert all(
                item["hub_threads"] == ["state-watch-hub"]
                for item in updates)
            for proc in procs:
                out, err = proc.communicate(timeout=30)
                assert proc.returncode == 0, (proc.returncode, out, err)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=10)
        assert parent_hub.subscription_count == 0

    print("✅ 同 work_dir 两进程各自 Hub；文件变化各自可见，订阅不共享内存")


# ============================================================
# 10. 每订阅独立 baseline；新订阅立即 baseline
# ============================================================

def test_hub_does_not_hold_service_strongly():
    with scoped_user_config(prefix="harness_watch_home_"):
        _reset_hub()
        service = _service("harness_watch_ref_")
        work = service.work_dir
        sid = _write_session(work)
        _state_store(work, sid).write("todo", {"v": 1})
        service_ref = weakref.ref(service)
        watch = service.state.watch(SessionRef(work, sid, 0))
        try:
            assert watch.next(timeout=5.0).kind == "snapshot"
            del service
            gc.collect()
            assert service_ref() is None, "Hub/订阅不得强引用 HarnessService"
        finally:
            watch.close()

    print("✅ Hub 订阅不持 HarnessService 强引用（可被回收）")


def test_per_subscription_baseline_independent():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        work = scratch_path("harness_watch_baseline_")
        ref = SessionRef(work, "ses-baseline", 0)
        key = str(Path(work) / "ses-baseline" / ".state")
        rows = {"todo": _record("todo", "r1")}

        def scan() -> dict[str, StateRecord]:
            return dict(rows)

        first = hub.subscribe(scan, session_key=key, session_ref=ref)
        try:
            snap1 = first.next(timeout=2.0)
            assert snap1.kind == "snapshot"
            assert snap1.records[0].revision == "r1"

            rows["todo"] = _record("todo", "r2")
            assert _next_matching(
                first, "updated", "todo").revision == "r2"

            # 新订阅立即 baseline 到当前 revision（不等 Hub tick）。
            second = hub.subscribe(scan, session_key=key, session_ref=ref)
            try:
                snap2 = second.next(timeout=2.0)
                assert snap2.kind == "snapshot"
                assert snap2.records[0].revision == "r2"

                rows["todo"] = _record("todo", "r3")
                assert _next_matching(
                    first, "updated", "todo").revision == "r3"
                assert _next_matching(
                    second, "updated", "todo").revision == "r3"
            finally:
                second.close()
        finally:
            first.close()

    print("✅ 每订阅独立 baseline；新订阅立即 baseline")


# ============================================================
# 11. 单 session 错误隔离；Hub 可重启
# ============================================================

def test_hub_error_isolated_per_session():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        work = scratch_path("harness_watch_iso_")
        ref = SessionRef(work, "ses-iso", 0)
        flaky_calls = {"n": 0}
        ok_rows = {"todo": _record("todo", "r1")}

        def flaky_scan() -> dict[str, StateRecord]:
            flaky_calls["n"] += 1
            if flaky_calls["n"] > 2:                     # baseline 后必然失败
                raise HarnessError("state_corrupt", "坏状态")
            return {"todo": _record("todo", "r1")}

        def ok_scan() -> dict[str, StateRecord]:
            return dict(ok_rows)

        bad = hub.subscribe(
            flaky_scan, session_key=str(Path(work) / "bad" / ".state"),
            session_ref=ref)
        good = hub.subscribe(
            ok_scan, session_key=str(Path(work) / "good" / ".state"),
            session_ref=ref)
        try:
            assert bad.next(timeout=2.0).kind == "snapshot"
            assert good.next(timeout=2.0).kind == "snapshot"
            try:
                bad.next(timeout=3.0)
            except HarnessError as exc:
                assert exc.code == "state_corrupt", exc.code
            else:
                raise AssertionError("坏 session 订阅应收到 state_corrupt")
            assert bad.closed is True

            ok_rows["todo"] = _record("todo", "r2")
            assert _next_matching(
                good, "updated", "todo").revision == "r2"
            assert good.closed is False
            assert hub.session_count == 1                # 坏 session 已移除
        finally:
            bad.close()
            good.close()
        _wait_until(lambda: not hub.running, message="Hub 应可继续并在无订阅后停止")

    print("✅ 单 session 错误只 fail 该 session 订阅；其他 session 继续")


def test_hub_restarts_after_no_subscriptions():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub()
        work = scratch_path("harness_watch_restart_")
        ref = SessionRef(work, "ses-restart", 0)
        scan = lambda: {"todo": _record("todo", "r1")}   # noqa: E731

        first = hub.subscribe(
            scan, session_key=str(Path(work) / "s" / ".state"),
            session_ref=ref)
        assert hub.running is True
        first.close()
        _wait_until(lambda: not hub.running, message="无订阅后应停止")

        second = hub.subscribe(
            scan, session_key=str(Path(work) / "s" / ".state"),
            session_ref=ref)
        try:
            assert hub.running is True
            assert second.next(timeout=2.0).kind == "snapshot"
        finally:
            second.close()
        _wait_until(lambda: not hub.running, message="再次无订阅后应停止")

    print("✅ Hub 无订阅停止，可再次订阅重启")


# ============================================================
# 12. 上限保护线 / warning 只发一次 / 进程级配置
# ============================================================

def test_hub_limits_details_and_single_warning():
    with scoped_user_config(prefix="harness_watch_home_"):
        work = scratch_path("harness_watch_limit_")
        ref = SessionRef(work, "ses-limit", 0)
        scan = lambda: {"todo": _record("todo", "r1")}   # noqa: E731
        hub = StateWatchHub(_fast_config(
            max_subscriptions=2, max_sessions=10))
        first = hub.subscribe(
            scan, session_key=str(Path(work) / "a" / ".state"),
            session_ref=ref)
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                second = hub.subscribe(
                    scan, session_key=str(Path(work) / "a" / ".state"),
                    session_ref=ref)
                third = _assert_error(
                    lambda: hub.subscribe(
                        scan, session_key=str(Path(work) / "a" / ".state"),
                        session_ref=ref),
                    "state_watch_limit")
                fourth = _assert_error(
                    lambda: hub.subscribe(
                        scan, session_key=str(Path(work) / "b" / ".state"),
                        session_ref=ref),
                    "state_watch_limit")
            messages = [str(item.message) for item in caught
                        if "state_watch" in str(item.message)]
            assert len(messages) == 1, messages
            assert third.details == {
                "scope": "subscriptions", "current": 2, "max": 2}
            assert fourth.details == {
                "scope": "subscriptions", "current": 2, "max": 2}
            second.close()
        finally:
            first.close()

        session_hub = StateWatchHub(_fast_config(
            max_subscriptions=10, max_sessions=1))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            one = session_hub.subscribe(
                scan, session_key=str(Path(work) / "c" / ".state"),
                session_ref=ref)
            try:
                err = _assert_error(
                    lambda: session_hub.subscribe(
                        scan, session_key=str(Path(work) / "d" / ".state"),
                        session_ref=ref),
                    "state_watch_limit")
                assert err.details == {
                    "scope": "sessions", "current": 1, "max": 1}
            finally:
                one.close()
                session_hub.close()
        session_messages = [str(item.message) for item in caught
                            if "state_watch" in str(item.message)]
        assert len(session_messages) == 1, session_messages

    print("✅ 上限保护线 fail-visible（current/max）；warning 只发一次")


def test_hub_concurrent_registration_respects_limits():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = StateWatchHub(_fast_config(
            max_subscriptions=3, max_sessions=8))
        work = scratch_path("harness_watch_conc_")
        ref = SessionRef(work, "ses-conc", 0)
        barrier = threading.Barrier(8)
        results: list[object] = []
        results_lock = threading.Lock()

        def worker(index: int) -> None:
            def scan() -> dict[str, StateRecord]:
                time.sleep(0.01)
                return {"todo": _record("todo", "r1")}

            barrier.wait(timeout=5.0)
            try:
                watch = hub.subscribe(
                    scan,
                    session_key=str(Path(work) / f"s{index}" / ".state"),
                    session_ref=ref)
            except HarnessError as exc:
                with results_lock:
                    results.append(exc)
                return
            with results_lock:
                results.append(watch)

        threads = [
            threading.Thread(target=worker, args=(index,),
                             name=f"limit-worker-{index}")
            for index in range(8)
        ]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)
                assert not thread.is_alive(), thread.name

        watches = [item for item in results if isinstance(item, StateWatch)]
        errors = [item for item in results if isinstance(item, HarnessError)]
        assert len(watches) == 3, len(watches)
        assert len(errors) == 5, len(errors)
        assert all(err.code == "state_watch_limit" for err in errors)
        assert all(err.details["scope"] == "subscriptions" for err in errors)
        assert all(err.details["max"] == 3 for err in errors)
        assert hub.subscription_count == 3
        assert hub.session_count == 3                  # 无空 group 残留
        for watch in watches:
            watch.close()
        _wait_until(
            lambda: not hub.running, message="并发注册后无订阅应停止")
        assert hub.session_count == 0

    print("✅ 并发注册不越过上限，且不残留空 group")


def test_state_watch_config_resolution_and_user_source():
    from deeparche.product.orch.config import (
        config_filename,
        load_state_watch_config,
        resolve_state_watch_config,
        user_config_dir,
    )

    defaults = resolve_state_watch_config(None)
    assert defaults == StateWatchConfig(8192, 1024, 0.5)
    assert StateWatchConfig() == StateWatchConfig(8192, 1024, 0.5)
    assert StateWatchHub().config == StateWatchConfig()     # 具名默认值单源

    cfg = resolve_state_watch_config({
        "state_watch": {
            "max_subscriptions": 3,
            "max_sessions": 2,
            "poll_interval_s": 0.25,
        },
    })
    assert cfg == StateWatchConfig(3, 2, 0.25)

    for bad in (
        {"max_subscriptions": 0},
        {"max_sessions": -1},
        {"max_subscriptions": "many"},
        {"poll_interval_s": 0},
        {"poll_interval_s": float("inf")},
    ):
        try:
            resolve_state_watch_config({"state_watch": bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 [state_watch] 应报错：{bad}")

    with scoped_user_config(prefix="harness_watch_home_"):
        path = user_config_dir() / config_filename()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "[state_watch]\n"
            "max_subscriptions = 17\n"
            "max_sessions = 9\n"
            "poll_interval_s = 0.125\n",
            encoding="utf-8")
        assert load_state_watch_config() == StateWatchConfig(17, 9, 0.125)
        hub = reset_for_tests()
        assert hub.config == StateWatchConfig(17, 9, 0.125)

    print("✅ 进程级 [state_watch] 只读用户级配置；默认值/校验单点")


# ============================================================
# 13. R2：watch 生命周期绑定（live handle/attachment/generation）
# ============================================================

def test_watch_live_handle_close_fails_visible_within_poll_interval():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.05)
        work = scratch_path("harness_watch_live_close_")
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        ref = SessionRef(work, sid, 0)
        writer = service.session.open(ref, owner_id="watch-r2")
        runtime = factory.runtimes[0]
        reader = service.session.read(ref)
        watch: StateWatch | None = None
        try:
            before_seq = service.session.state(ref).latest_seq
            watch = service.state.watch(reader)
            snap = watch.next(timeout=5.0)
            assert snap.kind == "snapshot"
            assert [r.namespace for r in snap.records] == ["todo"]
            # watch 创建不打开 runtime/lease、不新增 attachment。
            assert len(factory.runtimes) == 1
            assert len(runtime._attachments) == 2
            assert service._driver_leases == {}          # noqa: SLF001

            service.session.close(reader)
            started = time.monotonic()
            _expect_watch_error(watch, "read_only_live_unavailable")
            elapsed = time.monotonic() - started
            assert elapsed <= 0.5, f"close 后失效延迟过大：{elapsed:.3f}s"
            assert watch.closed is True
            assert hub.subscription_count == 0
            assert hub.session_count == 0

            store.write("todo", {"v": 2})                # 已停止，不再投递
            _expect_stopped(watch)
            assert service.session.state(ref).latest_seq == before_seq
            assert len(runtime._attachments) == 1        # 仅剩 controller
            assert service._driver_leases == {}          # noqa: SLF001
        finally:
            if watch is not None:
                watch.close()
            try:
                service.session.close(reader)
            except HarnessError:
                pass
            service.session.close(writer)
        _wait_until(lambda: not hub.running, message="失败停止后 Hub 应停止")
        assert runtime.closed == 1

    print("✅ live handle close → 下次 tick read_only_live_unavailable 并停止")


def test_watch_live_generation_change_stale_and_no_rebind():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.03)
        work = scratch_path("harness_watch_live_gen_")
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        ref = SessionRef(work, sid, 0)
        writer = service.session.open(ref, owner_id="watch-r2")
        runtime = factory.runtimes[0]
        reader = service.session.read(ref)
        watch = service.state.watch(reader)
        try:
            before_seq = service.session.state(ref).latest_seq
            assert watch.next(timeout=5.0).kind == "snapshot"
            assert watch.session_ref == SessionRef(work, sid, 1)

            runtime.generation = 2
            _expect_watch_error(watch, "stale_generation")
            assert watch.closed is True
            assert hub.subscription_count == 0
            assert hub.session_count == 0

            # 不自动 rebind 到新 generation：generation 恢复后旧 watch 仍停止。
            runtime.generation = 1
            store.write("todo", {"v": 2})
            _expect_stopped(watch)
            assert service.session.state(ref).latest_seq == before_seq
            assert len(factory.runtimes) == 1
            assert len(runtime._attachments) == 2        # 未新增 attachment
            assert service._driver_leases == {}          # noqa: SLF001
        finally:
            runtime.generation = 1
            watch.close()
            try:
                service.session.close(reader)
            except HarnessError:
                pass
            service.session.close(writer)
        _wait_until(lambda: not hub.running, message="失败停止后 Hub 应停止")

    print("✅ live generation 变化 → stale_generation/停止且不自动 rebind")


def test_watch_live_observer_invalid_fails_visible():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.03)
        work = scratch_path("harness_watch_live_obs_")
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        ref = SessionRef(work, sid, 0)
        writer = service.session.open(ref, owner_id="watch-r2")
        runtime = factory.runtimes[0]
        reader = service.session.read(ref)
        watch = service.state.watch(reader)
        watch2: StateWatch | None = None
        reader2 = None
        try:
            before_seq = service.session.state(ref).latest_seq
            assert watch.next(timeout=5.0).kind == "snapshot"
            observer_id = next(
                aid for aid, att in runtime._attachments.items()
                if att.role == "observer")
            runtime.detach(observer_id)
            _expect_watch_error(watch, "attachment_not_found")
            assert watch.closed is True
            assert hub.subscription_count == 0
            watch.close()
            service.session.close(reader)
            reader = None

            # 角色变化：observer -> controller ⇒ permission_denied。
            reader2 = service.session.read(ref)
            watch2 = service.state.watch(reader2)
            assert watch2.next(timeout=5.0).kind == "snapshot"
            entry = service._live_reads[id(reader2)]      # noqa: SLF001
            attachment = runtime.get_attachment(entry["attachment_id"])
            runtime._attachments[attachment.attachment_id] = replace(
                attachment, role="controller")
            _expect_watch_error(watch2, "permission_denied")
            assert watch2.closed is True
            assert hub.subscription_count == 0
            assert len(runtime._attachments) == 2
            assert len(factory.runtimes) == 1
            assert service._driver_leases == {}          # noqa: SLF001
            assert service.session.state(ref).latest_seq == before_seq
        finally:
            if watch2 is not None:
                watch2.close()
            if reader2 is not None:
                try:
                    service.session.close(reader2)
                except HarnessError:
                    pass
            if reader is not None:
                try:
                    service.session.close(reader)
                except HarnessError:
                    pass
            service.session.close(writer)
        _wait_until(lambda: not hub.running, message="失败停止后 Hub 应停止")

    print("✅ observer 缺失/角色变化 → fail-visible 并停止")


def test_watch_session_delete_fails_visible_no_silent_scan():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.3)
        service = _service("harness_watch_delete_")
        work = service.work_dir
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        ref = SessionRef(work, sid, 0)
        durable = service.session.read(ref)
        assert durable.live is False and durable.runtime_attached is False
        watch_durable = service.state.watch(durable)
        watch_ref = service.state.watch(ref)
        try:
            assert watch_durable.next(timeout=5.0).kind == "snapshot"
            assert watch_ref.next(timeout=5.0).kind == "snapshot"
            assert service._host.list_sessions() == []    # noqa: SLF001
            assert service._driver_leases == {}           # noqa: SLF001
            assert service._live_reads == {}              # noqa: SLF001

            _wait_tick_gap(hub, 0.3)
            assert service.session.delete(ref).deleted is True
            _expect_watch_error(watch_durable, "session_not_found")
            _expect_watch_error(watch_ref, "session_not_found")
            assert watch_durable.closed is True
            assert watch_ref.closed is True
            assert hub.subscription_count == 0
            assert hub.session_count == 0
            _expect_stopped(watch_durable)
            _expect_stopped(watch_ref)
        finally:
            watch_durable.close()
            watch_ref.close()
        _wait_until(lambda: not hub.running, message="失败停止后 Hub 应停止")

    print("✅ session 删除 → durable/SessionRef watch session_not_found（非空扫）")


def test_watch_session_move_fails_visible_no_rebind():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.3)
        work = scratch_path("harness_watch_move_src_")
        target = scratch_path("harness_watch_move_dst_")
        service = HarnessService(work)
        service.workspace.create(work)
        service.workspace.create(target)
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        ref = SessionRef(work, sid, 0)
        watch = service.state.watch(ref)
        new_watch: StateWatch | None = None
        try:
            snap = watch.next(timeout=5.0)
            assert snap.kind == "snapshot"
            assert [r.namespace for r in snap.records] == ["todo"]

            _wait_tick_gap(hub, 0.3)
            moved = service.session.move(ref, target)
            assert moved.moved is True
            _expect_watch_error(watch, "session_not_found")
            assert watch.closed is True
            assert hub.subscription_count == 0

            # 目标路径写入不得被旧 watch 看到（不自动 rebind 到新路径）。
            target_store = _state_store(target, sid)
            target_store.write("todo", {"v": 2})
            _expect_stopped(watch)
            assert [r.namespace for r in service.state.list(
                SessionRef(target, sid, 0)).namespaces] == ["todo"]

            # 调用方显式重新订阅目标位置才可见。
            new_watch = service.state.watch(SessionRef(target, sid, 0))
            new_snap = new_watch.next(timeout=5.0)
            assert new_snap.kind == "snapshot"
            assert new_snap.records[0].revision == _revision_of(
                target_store, "todo")
        finally:
            watch.close()
            if new_watch is not None:
                new_watch.close()
        _wait_until(lambda: not hub.running, message="全部订阅关闭后 Hub 应停止")

    print("✅ session 移动 → 旧 watch fail-visible/停止，不自动 rebind")


def test_watch_live_session_move_fails_visible_no_rebind():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.3)
        work = scratch_path("harness_watch_live_move_src_")
        target = scratch_path("harness_watch_live_move_dst_")
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        service.workspace.create(work)
        service.workspace.create(target)
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        ref = SessionRef(work, sid, 0)
        writer = service.session.open(ref, owner_id="watch-r2")
        runtime = factory.runtimes[0]
        reader = service.session.read(ref)
        watch = service.state.watch(reader)
        try:
            assert watch.next(timeout=5.0).kind == "snapshot"
            _wait_tick_gap(hub, 0.3)
            moved = service.session.move(ref, target)
            assert moved.moved is True
            _expect_watch_error(watch, "session_not_found")
            assert watch.closed is True
            assert hub.subscription_count == 0

            target_store = _state_store(target, sid)
            target_store.write("todo", {"v": 2})
            _expect_stopped(watch)
            assert len(factory.runtimes) == 1
            assert len(runtime._attachments) == 2
            assert service._driver_leases == {}          # noqa: SLF001
        finally:
            watch.close()
            try:
                service.session.close(reader)
            except HarnessError:
                pass
            service.session.close(writer)
        _wait_until(lambda: not hub.running, message="失败停止后 Hub 应停止")

    print("✅ live watch session 移动 → session_not_found（不静默空扫）")


def test_watch_validator_failure_isolates_siblings():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.03)
        work = scratch_path("harness_watch_sibling_")
        sid_a = _write_session(work, "ses-watch-a")
        sid_b = _write_session(work, "ses-watch-b")
        store_a = _state_store(work, sid_a)
        store_b = _state_store(work, sid_b)
        store_a.write("todo", {"v": 1})
        store_b.write("todo", {"v": 1})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        ref_a = SessionRef(work, sid_a, 0)
        ref_b = SessionRef(work, sid_b, 0)
        writer_a = service.session.open(ref_a, owner_id="watch-r2")
        runtime = factory.runtimes[0]
        reader_a = service.session.read(ref_a)
        watch_live_a = service.state.watch(reader_a)
        watch_ref_a = service.state.watch(ref_a)
        watch_b = service.state.watch(ref_b)
        try:
            assert watch_live_a.next(timeout=5.0).kind == "snapshot"
            assert watch_ref_a.next(timeout=5.0).kind == "snapshot"
            assert watch_b.next(timeout=5.0).kind == "snapshot"
            assert hub.subscription_count == 3
            assert hub.session_count == 2

            service.session.close(reader_a)
            _expect_watch_error(watch_live_a, "read_only_live_unavailable")
            assert watch_live_a.closed is True
            assert watch_ref_a.closed is False
            assert watch_b.closed is False
            assert hub.subscription_count == 2
            assert hub.session_count == 2

            store_a.write("todo", {"v": 2})
            store_b.write("todo", {"v": 2})
            assert _next_matching(
                watch_ref_a, "updated", "todo").revision == _revision_of(
                    store_a, "todo")
            assert _next_matching(
                watch_b, "updated", "todo").revision == _revision_of(
                    store_b, "todo")
            assert service._driver_leases == {}           # noqa: SLF001
            assert len(runtime._attachments) == 1        # 仅剩 controller
        finally:
            watch_live_a.close()
            watch_ref_a.close()
            watch_b.close()
            try:
                service.session.close(reader_a)
            except HarnessError:
                pass
            service.session.close(writer_a)
        _wait_until(lambda: not hub.running, message="全部订阅关闭后 Hub 应停止")

    print("✅ 单订阅失效不杀同会话兄弟订阅/其他会话")


def test_watch_durable_and_session_ref_generation_semantics():
    with scoped_user_config(prefix="harness_watch_home_"):
        hub = _reset_hub(poll_interval_s=0.03)
        work = scratch_path("harness_watch_gen_sem_")
        sid = _write_session(work)
        store = _state_store(work, sid)
        store.write("todo", {"v": 1})
        factory = _Factory()
        service = HarnessService(work, runtime_factory=factory)
        ref = SessionRef(work, sid, 0)
        durable = service.session.read(ref)
        assert durable.live is False and durable.runtime_attached is False
        watch_durable = service.state.watch(durable)
        watch_ref0 = service.state.watch(ref)
        writer = None
        runtime = None
        watch_ref1: StateWatch | None = None
        try:
            assert watch_durable.next(timeout=5.0).kind == "snapshot"
            assert watch_ref0.next(timeout=5.0).kind == "snapshot"
            assert service._host.list_sessions() == []    # noqa: SLF001
            assert service._driver_leases == {}           # noqa: SLF001
            assert service._live_reads == {}              # noqa: SLF001

            writer = service.session.open(ref, owner_id="watch-r2")
            runtime = factory.runtimes[0]
            before_seq = service.session.state(ref).latest_seq
            watch_ref1 = service.state.watch(SessionRef(work, sid, 1))
            assert watch_ref1.next(timeout=5.0).kind == "snapshot"
            assert len(runtime._attachments) == 1        # 仅 controller
            assert service._driver_leases == {}           # noqa: SLF001
            assert service._live_reads == {}              # noqa: SLF001

            runtime.generation = 2
            _expect_watch_error(watch_ref1, "stale_generation")
            assert watch_ref1.closed is True
            assert watch_durable.closed is False
            assert watch_ref0.closed is False

            # durable 与 generation=0 SessionRef 不比较 runtime generation。
            store.write("todo", {"v": 2})
            revision = _revision_of(store, "todo")
            assert _next_matching(
                watch_durable, "updated", "todo").revision == revision
            assert _next_matching(
                watch_ref0, "updated", "todo").revision == revision
            assert len(factory.runtimes) == 1
            assert len(runtime._attachments) == 1
            assert service.session.state(ref).latest_seq == before_seq
        finally:
            if runtime is not None:
                runtime.generation = 1
            if watch_ref1 is not None:
                watch_ref1.close()
            watch_ref0.close()
            watch_durable.close()
            if writer is not None:
                service.session.close(writer)
        _wait_until(lambda: not hub.running, message="全部订阅关闭后 Hub 应停止")

    print("✅ durable/SessionRef 不回归；非零 generation 失效 stale_generation")


def main() -> int:
    tests = [
        test_initial_update_delete_and_close,
        test_revision_dedupe_and_rapid_writes_coalesce,
        test_slow_consumer_does_not_block_others_and_coalesces,
        test_multiple_subscribers_and_close_isolation,
        test_namespace_filter_and_no_initial,
        test_snapshot_baseline_gap_deduped_updates,
        test_watch_rejects_bad_inputs_without_runtime,
        test_watch_does_not_emit_events,
        test_gc_stops_polling_without_close,
        test_corrupt_during_watch_fails_visible,
        test_hub_single_thread_and_scan_once,
        test_slow_baseline_does_not_block_tick_or_registration,
        test_multiple_services_share_default_hub,
        test_state_access_service_accepts_injected_hub,
        test_two_processes_share_filesystem_not_hub,
        test_hub_does_not_hold_service_strongly,
        test_per_subscription_baseline_independent,
        test_hub_error_isolated_per_session,
        test_hub_restarts_after_no_subscriptions,
        test_hub_limits_details_and_single_warning,
        test_hub_concurrent_registration_respects_limits,
        test_state_watch_config_resolution_and_user_source,
        test_watch_live_handle_close_fails_visible_within_poll_interval,
        test_watch_live_generation_change_stale_and_no_rebind,
        test_watch_live_observer_invalid_fails_visible,
        test_watch_session_delete_fails_visible_no_silent_scan,
        test_watch_session_move_fails_visible_no_rebind,
        test_watch_live_session_move_fails_visible_no_rebind,
        test_watch_validator_failure_isolates_siblings,
        test_watch_durable_and_session_ref_generation_semantics,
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
        print(f"\nHarness State Access R2 watch 测试: "
              f"{len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        return 1
    print(f"\nHarness State Access R2 watch 测试全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    setup_stdout()
    sys.exit(main())
