"""HarnessHost / RuntimeOwner 生命周期测试（T3 / PLAN-000406 §15.5）。

覆盖：

1. 同 SessionRef 并发 open 只调用一次 runtime_factory；
2. 不同 SessionRef 可并发创建（factory 不持有全局锁）；
3. existing runtime generation 校验；in-flight 等待者 generation 校验；
4. writer lease：第二 owner ⇒ WriterHeld；owner mismatch ⇒ 明确错误；
5. close 幂等、释放 writer、detach_all + close、可重开、新 generation 生效；
6. close 等待 in-flight open，不留下孤儿 runtime；factory 失败后 registry 清空；
7. HarnessHost 复用 RuntimeOwner，不新增第二 runtime registry。

运行：python tests/test_harness_host.py
"""

import sys
import tempfile
import threading
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.api import (  # noqa: E402
    SessionNotOpen,
    SessionRef,
    StaleGeneration,
)
from deeparche.product.api.owner import RuntimeOwner  # noqa: E402
from deeparche.product.host import (  # noqa: E402
    HarnessHost,
    WriterHeld,
    WriterLeaseMismatch,
)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401


class _FakeRuntime:
    """最小 runtime 替身：只实现 Host 生命周期关心的接口。"""

    def __init__(self, ref: SessionRef, generation: int | None = None):
        self.work_dir = ref.work_dir
        self.session_id = ref.session_id
        self.generation = (generation if generation is not None
                           else (ref.generation or 1))
        self.detached = 0
        self.closed = 0

    def detach_all(self) -> None:
        self.detached += 1

    def close(self) -> None:
        self.closed += 1


def _join(threads: list[threading.Thread], timeout: float = 10.0) -> None:
    for t in threads:
        t.join(timeout)
        assert not t.is_alive(), f"线程未结束: {t.name}"


def _run(threads: list[threading.Thread], timeout: float = 10.0) -> None:
    for t in threads:
        t.start()
    _join(threads, timeout)


def test_harness_host_reuses_runtime_owner():
    """HarnessHost 是 RuntimeOwner 门面；registry 不复制。"""
    host = HarnessHost(runtime_factory=lambda r: _FakeRuntime(r))
    assert isinstance(host, RuntimeOwner)
    assert type(host).__mro__[1] is RuntimeOwner
    assert not hasattr(host, "_second_registry")
    with tempfile.TemporaryDirectory() as t:
        ref = SessionRef(t, "s1", 1)
        result = host.open(ref)
        assert result.created is True
        assert host.list_sessions(t) == [{
            "work_dir": t, "session_id": "s1", "generation": 1,
        }]
        host.close(ref)
    print("✅ HarnessHost 复用 RuntimeOwner（无第二 registry）")


def test_open_get_list_generation_and_idempotent_close():
    """open/get/list/generation 校验；未知 close 幂等。"""
    with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
        host = HarnessHost(runtime_factory=lambda r: _FakeRuntime(r))
        a = host.open(SessionRef(t1, "a", 1))
        b = host.open(SessionRef(t2, "b", 1))
        assert a.created is True and b.created is True
        assert a.runtime is not b.runtime
        same = host.open(SessionRef(t1, "a", 1))
        assert same.created is False and same.runtime is a.runtime
        assert host.get(SessionRef(t1, "a", 1)) is a.runtime

        rows = host.list_sessions()
        assert sorted(r["session_id"] for r in rows) == ["a", "b"]
        assert host.list_sessions(t1) == [{
            "work_dir": t1, "session_id": "a", "generation": 1,
        }]
        rows[0]["session_id"] = "tampered"
        assert host.list_sessions(t1)[0]["session_id"] == "a"

        for call in (
            lambda: host.open(SessionRef(t1, "a", 2)),
            lambda: host.get(SessionRef(t1, "a", 2)),
            lambda: host.close(SessionRef(t1, "a", 2)),
            lambda: host.acquire_writer(SessionRef(t1, "a", 2), "alice"),
        ):
            try:
                call()
                raise AssertionError("generation 不匹配必须拒绝")
            except StaleGeneration:
                pass
        try:
            host.get(SessionRef(t1, "missing", 1))
            raise AssertionError("未 open 的 session 必须 SessionNotOpen")
        except SessionNotOpen:
            pass
        host.close(SessionRef(t1, "missing", 1))
        host.close(SessionRef(t1, "a", 1))
        host.close(SessionRef(t2, "b", 1))
    print("✅ open/get/list/generation + 幂等 close")


def test_concurrent_open_same_ref_creates_once():
    """同 key 并发 open 合并为一个 in-flight，只调用一次 factory。"""
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def factory(ref):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        assert release.wait(5), "factory 等待超时"
        return _FakeRuntime(ref)

    host = HarnessHost(runtime_factory=factory)
    with tempfile.TemporaryDirectory() as t:
        ref = SessionRef(t, "same", 1)
        results: list = []
        errors: list = []
        result_lock = threading.Lock()
        barrier = threading.Barrier(8, timeout=5)

        def worker():
            try:
                barrier.wait()
                item = host.open(ref)
                with result_lock:
                    results.append(item)
            except BaseException as exc:  # noqa: BLE001
                with result_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, name=f"open-{i}")
                   for i in range(8)]
        for t_ in threads:
            t_.start()
        assert entered.wait(5), "factory 未进入"
        release.set()
        for t_ in threads:
            t_.join(10)
            assert not t_.is_alive(), f"线程未结束: {t_.name}"
        assert not errors, errors
        assert calls == 1, f"factory 调用次数应为 1，实际 {calls}"
        assert len(results) == 8
        assert sum(1 for r in results if r.created) == 1
        assert len({id(r.runtime) for r in results}) == 1
        assert host.get(ref) is results[0].runtime
        host.close(ref)
    print("✅ 同 SessionRef 并发 open 只创建一个 runtime")


def test_inflight_waiter_generation_mismatch():
    """in-flight 等待者使用旧 generation ⇒ StaleGeneration，runtime 不覆盖。"""
    entered = threading.Event()
    release = threading.Event()

    def factory(ref):
        entered.set()
        assert release.wait(5), "factory 等待超时"
        return _FakeRuntime(ref)

    host = HarnessHost(runtime_factory=factory)
    with tempfile.TemporaryDirectory() as t:
        ref1 = SessionRef(t, "s1", 1)
        ref2 = SessionRef(t, "s1", 2)
        creator: list = []
        creator_errors: list = []
        waiter_errors: list = []

        def do_creator():
            try:
                creator.append(host.open(ref1))
            except BaseException as exc:  # noqa: BLE001
                creator_errors.append(exc)

        def do_waiter():
            try:
                host.open(ref2)
            except BaseException as exc:  # noqa: BLE001
                waiter_errors.append(exc)

        first = threading.Thread(target=do_creator, name="creator")
        first.start()
        assert entered.wait(5), "factory 未进入"
        second = threading.Thread(target=do_waiter, name="waiter")
        second.start()
        time.sleep(0.05)
        release.set()
        _join([first, second])
        assert not creator_errors, creator_errors
        assert len(creator) == 1 and creator[0].created is True
        assert len(waiter_errors) == 1
        assert isinstance(waiter_errors[0], StaleGeneration)
        assert host.get(ref1) is creator[0].runtime
        host.close(ref1)
    print("✅ in-flight 等待者 generation 不匹配 ⇒ StaleGeneration")


def test_different_sessions_open_concurrently():
    """不同 key 的 factory 可并行（生命周期锁不覆盖构造）。"""
    barrier = threading.Barrier(2, timeout=5)
    active = 0
    max_active = 0
    stats_lock = threading.Lock()

    def factory(ref):
        nonlocal active, max_active
        with stats_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            barrier.wait()
            time.sleep(0.02)
            return _FakeRuntime(ref)
        finally:
            with stats_lock:
                active -= 1

    host = HarnessHost(runtime_factory=factory)
    with tempfile.TemporaryDirectory() as t:
        refs = [SessionRef(t, "s1", 1), SessionRef(t, "s2", 1)]
        results: list = []
        errors: list = []
        lock = threading.Lock()

        def worker(ref):
            try:
                item = host.open(ref)
                with lock:
                    results.append((ref.session_id, item))
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        _run([threading.Thread(target=worker, args=(ref,), name=ref.session_id)
              for ref in refs])
        assert not errors, errors
        assert len(results) == 2
        assert max_active == 2, f"factory 未并行执行: {max_active}"
        assert results[0][1].runtime is not results[1][1].runtime
        for ref in refs:
            host.close(ref)
    print("✅ 不同 SessionRef 并发创建、runtime 隔离")


def test_writer_lease_lifecycle():
    """writer lease：同 owner 幂等、第二 owner 拒绝、mismatch 可见、close 释放。"""
    with tempfile.TemporaryDirectory() as t:
        host = HarnessHost(runtime_factory=lambda r: _FakeRuntime(r))
        ref = SessionRef(t, "s1", 1)
        try:
            host.acquire_writer(ref, "alice")
            raise AssertionError("未 open 时 acquire 必须 SessionNotOpen")
        except SessionNotOpen:
            pass
        host.open(ref)
        lease_a = host.acquire_writer(ref, "alice")
        assert lease_a.owner_id == "alice"
        assert lease_a.session_ref == ref
        assert host.acquire_writer(ref, "alice") is lease_a
        try:
            host.acquire_writer(ref, "bob")
            raise AssertionError("第二 writer 必须 WriterHeld")
        except WriterHeld as exc:
            assert "alice" in str(exc)
        try:
            host.release_writer(SessionRef(t, "s1", 2), "alice")
            raise AssertionError("stale generation release 必须拒绝")
        except StaleGeneration:
            pass
        try:
            host.release_writer(ref, "bob")
            raise AssertionError("owner mismatch 必须可见")
        except WriterLeaseMismatch:
            pass
        assert host.release_writer(ref, "alice") is True
        assert host.release_writer(ref, "alice") is False
        lease_b = host.acquire_writer(ref, "bob")
        assert lease_b.lease_id != lease_a.lease_id
        host.close(ref)
        host.open(ref)
        lease_c = host.acquire_writer(ref, "carol")
        assert lease_c.owner_id == "carol"
        assert host.release_writer(ref, "carol") is True
        host.close(ref)
    print("✅ writer lease（幂等/第二 writer/owner mismatch/close 释放）")


def test_close_idempotent_and_reopen_generation():
    """close 幂等；重开由 runtime 给出新 generation，旧 ref 失效。"""
    counter = iter(range(1, 100))

    def factory(ref):
        return _FakeRuntime(ref, generation=next(counter))

    host = HarnessHost(runtime_factory=factory)
    with tempfile.TemporaryDirectory() as t:
        ref1 = SessionRef(t, "s1", 1)
        first = host.open(ref1)
        assert first.runtime.generation == 1
        host.acquire_writer(ref1, "alice")
        host.close(ref1)
        assert first.runtime.detached == 1
        assert first.runtime.closed == 1
        host.close(ref1)
        assert first.runtime.detached == 1
        assert first.runtime.closed == 1
        try:
            host.get(ref1)
            raise AssertionError("close 后 get 必须 SessionNotOpen")
        except SessionNotOpen:
            pass

        reopened = host.open(ref1)
        assert reopened.created is True
        assert reopened.runtime.generation == 2
        ref2 = SessionRef(t, "s1", 2)
        assert host.get(ref2) is reopened.runtime
        try:
            host.get(ref1)
            raise AssertionError("旧 generation 必须失效")
        except StaleGeneration:
            pass
        try:
            host.close(ref1)
            raise AssertionError("旧 generation close 必须拒绝")
        except StaleGeneration:
            pass
        assert reopened.runtime.closed == 0
        assert host.acquire_writer(ref2, "alice").owner_id == "alice"
        host.close(ref2)
        assert reopened.runtime.closed == 1
    print("✅ close 幂等 + 重开 generation 保护旧 SessionRef")


def test_close_waits_for_inflight_open():
    """close 与 in-flight open 并发：等待完成后关闭，无孤儿 runtime。"""
    entered = threading.Event()
    release = threading.Event()
    created: list = []

    def factory(ref):
        entered.set()
        assert release.wait(5), "factory 等待超时"
        runtime = _FakeRuntime(ref)
        created.append(runtime)
        return runtime

    host = HarnessHost(runtime_factory=factory)
    with tempfile.TemporaryDirectory() as t:
        ref = SessionRef(t, "s1", 1)
        errors: list = []

        def do_open():
            try:
                host.open(ref)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def do_close():
            try:
                host.close(ref)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        opener = threading.Thread(target=do_open, name="opener")
        closer = threading.Thread(target=do_close, name="closer")
        opener.start()
        assert entered.wait(5), "factory 未进入"
        closer.start()
        time.sleep(0.05)
        release.set()
        _join([opener, closer])
        assert not errors, errors
        assert len(created) == 1
        assert created[0].closed == 1
        assert host.list_sessions() == []
        host.close(ref)
    print("✅ close 等待 in-flight open 并关闭结果")


def test_open_factory_failure_cleans_inflight():
    """factory 失败：等待者收到同一错误；in-flight 清理后可重试。"""
    entered = threading.Event()
    release = threading.Event()

    class _Boom(RuntimeError):
        pass

    def failing_factory(ref):
        entered.set()
        assert release.wait(5), "factory 等待超时"
        raise _Boom("factory failed")

    host = HarnessHost(runtime_factory=failing_factory)
    with tempfile.TemporaryDirectory() as t:
        ref = SessionRef(t, "s1", 1)
        errors: list = []

        def worker():
            try:
                host.open(ref)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        first = threading.Thread(target=worker, name="first")
        first.start()
        assert entered.wait(5), "factory 未进入"
        second = threading.Thread(target=worker, name="second")
        second.start()
        time.sleep(0.05)
        release.set()
        _join([first, second])
        assert len(errors) == 2
        assert all(isinstance(exc, _Boom) for exc in errors), errors
        assert host.list_sessions() == []

        retry = host.open(ref, runtime_factory=lambda r: _FakeRuntime(r))
        assert retry.created is True
        host.close(ref)
    print("✅ factory 失败清理 in-flight，等待者同错，可重试")


def test_live_feed_registry_replace_stale_close_outside_lock_and_concurrency():
    """2.4: Host 替换旧活跃 feed 锁外 stale close、旧高 gen 拒绝、并发无幽灵。"""
    from deeparche.orch.service.live_feed import (
        LiveFeedError,
        LiveSessionFeed,
    )

    class _ProbeFeed(LiveSessionFeed):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.host = None
            self.close_calls: list = []

        def close(self, reason="closed"):
            host = self.host
            if host is not None:
                owned = getattr(host._feed_lock, "_is_owned", None)
                self.close_calls.append(
                    (reason, bool(owned()) if callable(owned) else None))
            super().close(reason)

    with tempfile.TemporaryDirectory() as t:
        host = HarnessHost()
        sid = "ses-feed-replace"
        ref0 = SessionRef(t, sid, 0)
        key = host._feed_key(t, sid)
        old = _ProbeFeed(sid, generation=3)
        old.host = host
        old_sub = old.subscribe(after_live_seq=0)
        assert host._register_live_feed(old, work_dir=t) is True
        assert host._lookup_live_feed(ref0) is old
        # 同 feed 幂等：不 close、不改 registry entry
        assert host._register_live_feed(old, work_dir=t) is True
        assert old.closed is False
        assert old.close_calls == []
        assert host._lookup_live_feed(ref0) is old
        # 旧活跃 generation 更高：拒绝替换/不误关
        lower = LiveSessionFeed(sid, generation=2)
        assert host._register_live_feed(lower, work_dir=t) is False
        assert old.closed is False
        assert lower.closed is False
        assert host._lookup_live_feed(ref0) is old
        assert host._live_feeds[key].feed is old
        assert host._live_feed_identity.get(id(lower)) is None
        # 新更高 generation 接受替换：锁外 close(stale_generation)
        new = _ProbeFeed(sid, generation=4)
        new.host = host
        assert host._register_live_feed(new, work_dir=t) is True
        assert old.closed is True
        assert old.close_reason == "stale_generation"
        assert old.close_calls == [("stale_generation", False)]
        assert lower.closed is False
        assert host._lookup_live_feed(ref0) is new
        assert host._live_feeds[key].feed is new
        assert host._live_feed_identity.get(id(old)) is None
        assert host._live_feed_identity.get(id(new)) == (key, new)
        try:
            old_sub.next_event()
            raise AssertionError("旧订阅应收到 stale_generation")
        except LiveFeedError as exc:
            assert exc.code == "stale_generation"
            assert exc.details["generation"] == 3
        old_sub.close()
        assert old_sub.next_event() is None
        new_sub = new.subscribe(after_live_seq=0)
        new.publish_ephemeral("text_delta", {"delta": "new"})
        assert new_sub.next_event().payload == {"delta": "new"}
        # 旧 feed 已关闭时替换：close 幂等且不改旧 close_reason
        new_sub.close()
        new.close("closed")
        assert new.close_reason == "closed"
        newer = LiveSessionFeed(sid, generation=5)
        assert host._register_live_feed(newer, work_dir=t) is True
        assert new.closed is True and new.close_reason == "closed"
        assert new.close_calls[-1] == ("stale_generation", False)
        assert host._lookup_live_feed(ref0) is newer
        assert host._unregister_live_feed(newer) is True
        newer.close("closed")
        assert host._live_feeds == {} and host._live_feed_identity == {}
        assert host._lookup_live_feed(ref0) is None

        # 并发 register/lookup/unregister（同 key 替换）：无异常/无死锁/无幽灵
        created: list = []
        errors: list = []

        def _worker():
            try:
                for _ in range(25):
                    feed_obj = LiveSessionFeed(sid, generation=1)
                    created.append(feed_obj)
                    if host._register_live_feed(feed_obj, work_dir=t):
                        got = host._lookup_live_feed(ref0)
                        if got is not None:
                            assert got.session_id == sid
                            assert got.generation == 1
                    host._unregister_live_feed(feed_obj)
            except Exception as worker_exc:                # noqa: BLE001
                errors.append(worker_exc)

        threads = [
            threading.Thread(target=_worker, name=f"replace-{i}")
            for i in range(4)
        ]
        _run(threads)
        assert not errors, errors
        entry = host._live_feeds.get(key)
        if entry is not None:
            host._unregister_live_feed(entry.feed)
        for feed_obj in created:
            if not feed_obj.closed:
                feed_obj.close("closed")
        assert host._live_feeds == {} and host._live_feed_identity == {}
        assert host._lookup_live_feed(ref0) is None
    print("✅ 2.4 Host 替换旧 live feed：旧订阅 stale_generation/旧 feed 关闭/"
          "锁外 close/旧高 generation 拒绝/同 feed 幂等/已关闭幂等/并发无幽灵")


if __name__ == "__main__":
    tests = [
        test_harness_host_reuses_runtime_owner,
        test_open_get_list_generation_and_idempotent_close,
        test_concurrent_open_same_ref_creates_once,
        test_inflight_waiter_generation_mismatch,
        test_different_sessions_open_concurrently,
        test_writer_lease_lifecycle,
        test_close_idempotent_and_reopen_generation,
        test_close_waits_for_inflight_open,
        test_open_factory_failure_cleans_inflight,
        test_live_feed_registry_replace_stale_close_outside_lock_and_concurrency,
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
    if failed:
        print(f"\nHarnessHost 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nHarnessHost 测试全部通过 ✅（{len(tests)}/{len(tests)}）")
