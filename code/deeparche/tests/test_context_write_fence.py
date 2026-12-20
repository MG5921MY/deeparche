#!/usr/bin/env python3
"""核心会话写栅栏 / 后台操作 token（PLAN-000455 T1 / OUT-000745）。

覆盖：

- session_generation 单调推进；active fence 互斥；release 幂等；
- BackgroundOperationToken 取得/校验/失效；fence 期间不可取得新 token；
- fenced append：旧 token/外部 Context 拒绝且不写事件/不推进 seq/journal；
- 有效 token append 由 core 顶层写 background_sidecall/background_owner；
- 主内容写入（无 token）在 fence 下语义不变；
- 并发（Event/Barrier 确定性同步，不用 sleep）、取消、resume/from_branch；
- 0 兼容：generation/token 不落盘、resume 不重建。

运行：python tests/test_context_write_fence.py
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    BackgroundOperationToken,
    ContextManager,
    SessionMutationBusy,
    SessionMutationError,
    SessionWriteFence,
    SessionWriteFenced,
)


class _RecordingJournal:
    """最小 EventJournal 夹具：只记录 append 调用，不落盘。"""

    def __init__(self) -> None:
        self.appended: list = []

    def sync_existing(self, events) -> None:
        return None

    def append(self, ev, critical=None) -> None:
        self.appended.append(ev)

    def append_many(self, events, critical=None) -> None:
        self.appended.extend(events)

    def flush(self) -> None:
        return None


def _expect(exc_type, fn):
    try:
        fn()
    except exc_type as exc:
        return exc
    raise AssertionError(f"期望 {exc_type.__name__}，实际未抛出")


def _markers(ctx: ContextManager) -> list:
    return [ev for ev in ctx.events
            if (ev.payload or {}).get("background_sidecall") is True]


def test_generation_token_and_fence_lifecycle():
    ctx = ContextManager("SYS")
    assert ctx.session_generation == 0
    token = ctx.acquire_background_token("model_calls.title")
    assert isinstance(token, BackgroundOperationToken)
    assert token.operation_id.startswith("bg-")
    assert token.owner == "model_calls.title"
    assert token.generation == 0
    assert ctx.validate_background_token(token) is True

    fence = ctx.begin_session_mutation("session_branch.fork")
    assert isinstance(fence, SessionWriteFence)
    assert fence.generation == 1
    assert ctx.session_generation == 1
    assert ctx.validate_background_token(token) is False

    before = ctx.event_version
    exc = _expect(SessionWriteFenced, lambda: ctx.append_control(
        "sys_internal", {"kind": "title", "text": "t"},
        background_token=token))
    assert exc.operation_id == token.operation_id
    assert exc.owner == "model_calls.title"
    assert exc.reason == "stale_generation"
    assert exc.expected_generation == 0
    assert exc.current_generation == 1
    assert ctx.event_version == before

    _expect(SessionMutationBusy, lambda: ctx.acquire_background_token("x"))
    _expect(SessionMutationBusy,
            lambda: ctx.begin_session_mutation("session_branch.revert"))

    fence.release()
    fence.release()  # 同一 fence 重复 release 幂等
    fresh = ctx.acquire_background_token("model_calls.title")
    assert fresh.generation == 1
    assert ctx.validate_background_token(fresh) is True
    ev = ctx.append_control("sys_internal", {"kind": "title", "text": "T"},
                            background_token=fresh)
    assert ev.payload["background_sidecall"] is True
    assert ev.payload["background_owner"] == "model_calls.title"
    assert ctx.event_version == (before[0] + 1, ev.event_id)
    forged = SessionWriteFence(fence_id="fence-x", owner="x",
                               generation=0, context_id="ctx-x")
    _expect(SessionMutationError, forged.release)


def test_main_content_writes_unaffected_by_fence():
    ctx = ContextManager("SYS")
    ctx.add_user("first")
    fence = ctx.begin_session_mutation("session_branch.revert")
    generation = ctx.session_generation
    ctx.add_user("second")
    meta = ctx.append_control("sys_turn_meta", {"turn_id": "t1"},
                              critical=True)
    assert meta.payload.get("background_sidecall") is None
    assert ctx.session_generation == generation
    assert [ev.kind for ev in ctx.events].count("turn") == 2
    fence.release()


def test_rejected_append_is_atomic():
    ctx = ContextManager("SYS")
    journal = _RecordingJournal()
    ctx.attach_event_journal(journal, sync=False)
    token = ctx.acquire_background_token("model_calls.title")
    fence = ctx.begin_session_mutation("session_branch.revert")
    before_version = ctx.event_version
    before_journal = len(journal.appended)
    _expect(SessionWriteFenced, lambda: ctx.append_control(
        "sys_internal", {"kind": "title"}, background_token=token))
    _expect(SessionWriteFenced, lambda: ctx.append_request_intent(
        [{"role": "user", "content": "x"}], None, model="m",
        background_token=token))
    _expect(SessionWriteFenced, lambda: ctx.append_model_result(
        request_id="r", name="title", background_token=token))
    assert ctx.event_version == before_version
    assert len(journal.appended) == before_journal
    fence.release()
    tok2 = ctx.acquire_background_token("model_calls.title")
    ev = ctx.append_control("sys_internal", {"kind": "title"},
                            background_token=tok2)
    assert ev.seq == before_version[0] + 1
    assert len(journal.appended) == before_journal + 1


def test_valid_token_marks_sidecall_events():
    ctx = ContextManager("SYS")
    token = ctx.acquire_background_token("model_calls.title")
    payload = ctx.append_request_intent(
        [{"role": "user", "content": "hi"}], None, model="m",
        background_token=token)
    req_ev = ctx.events[-1]
    assert req_ev.kind == "sys_request"
    assert req_ev.payload["background_sidecall"] is True
    assert req_ev.payload["background_owner"] == "model_calls.title"
    res_ev = ctx.append_model_result(
        request_id=str(payload.get("call_id") or ""), name="title",
        background_token=token)
    assert res_ev.payload["background_sidecall"] is True
    assert res_ev.payload["background_owner"] == "model_calls.title"
    # 主循环/sidecall 不传 token：当前前台语义，无 background 标记。
    ctx.append_request_intent([{"role": "user", "content": "x"}], None,
                              model="m")
    assert ctx.events[-1].payload.get("background_sidecall") is None


def test_marker_forgery_rejected():
    ctx = ContextManager("SYS")
    _expect(ValueError, lambda: ctx.append_control(
        "sys_internal", {"background_sidecall": True,
                         "background_owner": "forged"}))
    token = ctx.acquire_background_token("model_calls.title")
    _expect(ValueError, lambda: ctx.append_control(
        "sys_internal", {"background_sidecall": False},
        background_token=token))
    assert ctx.events == ()


def test_foreign_context_and_from_branch_generation():
    source = ContextManager("SYS")
    source.add_user("hello")
    token = source.acquire_background_token("model_calls.title")
    events = [ev.to_dict() for ev in source.events]
    next_seq = max(ev.seq for ev in source.events) + 1
    branch = ContextManager.from_branch(
        "SYS", events, next_seq=next_seq, generation=7)
    assert branch.session_generation == 7
    assert len(branch.events) == len(events)
    assert branch.validate_background_token(token) is False
    exc = _expect(SessionWriteFenced, lambda: branch.append_control(
        "sys_internal", {"kind": "title"}, background_token=token))
    assert exc.reason == "foreign_context"
    assert exc.current_generation == 7

    other = ContextManager("SYS")
    exc = _expect(SessionWriteFenced, lambda: other.append_control(
        "sys_internal", {"kind": "title"}, background_token=token))
    assert exc.reason == "foreign_context"
    _expect(ValueError, lambda: ContextManager.from_branch(
        "SYS", [], next_seq=1, generation=-1))


def test_concurrent_fence_invalidates_worker_token():
    ctx = ContextManager("SYS")
    ready = threading.Event()
    go = threading.Event()
    result: dict = {}

    def worker() -> None:
        token = ctx.acquire_background_token("worker.bg")
        result["token"] = token
        ready.set()
        assert go.wait(timeout=5)
        try:
            ctx.append_control("sys_internal",
                               {"kind": "title", "text": "worker"},
                               background_token=token)
            result["appended"] = True
        except SessionWriteFenced as exc:
            result["fenced"] = exc

    thread = threading.Thread(target=worker, name="bg-fence-worker")
    thread.start()
    fence = None
    try:
        assert ready.wait(timeout=5)
        fence = ctx.begin_session_mutation("session_branch.revert")
        go.set()
        thread.join(timeout=5)
    finally:
        go.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert "appended" not in result
    exc = result.get("fenced")
    assert isinstance(exc, SessionWriteFenced)
    assert exc.reason == "stale_generation"
    assert not _markers(ctx)
    assert fence is not None
    fence.release()


def test_concurrent_token_appends_single_timeline():
    ctx = ContextManager("SYS")
    n = 8
    barrier = threading.Barrier(n)
    errors: list = []

    def worker(i: int) -> None:
        try:
            token = ctx.acquire_background_token(f"worker.{i}")
            barrier.wait(timeout=5)
            ctx.append_control("sys_internal",
                               {"kind": "title", "text": str(i)},
                               background_token=token)
        except Exception as exc:  # noqa: BLE001 —— 测试聚合全部失败
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in threads)
    seqs = [ev.seq for ev in ctx.events]
    assert len(seqs) == n
    assert len(set(seqs)) == n
    assert seqs == sorted(seqs)
    markers = _markers(ctx)
    assert len(markers) == n
    assert {ev.payload["background_owner"] for ev in markers} == {
        f"worker.{i}" for i in range(n)}

    tokens = [ctx.acquire_background_token(f"late.{i}") for i in range(n)]
    before_version = ctx.event_version
    fence = ctx.begin_session_mutation("session_branch.fork")
    done = threading.Barrier(n)
    rejected: list = []

    def late(i: int) -> None:
        try:
            ctx.append_control("sys_internal", {"kind": "title"},
                               background_token=tokens[i])
        except SessionWriteFenced as exc:
            rejected.append(exc)
        except Exception as exc:  # noqa: BLE001 —— 非预期类型也要暴露
            rejected.append(exc)
        finally:
            done.wait(timeout=5)

    threads = [threading.Thread(target=late, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert len(rejected) == n
    assert all(isinstance(exc, SessionWriteFenced) for exc in rejected)
    assert ctx.event_version == before_version
    fence.release()


def test_cancelled_background_operation_does_not_block_main_path():
    ctx = ContextManager("SYS")
    cancelled = ctx.acquire_background_token("model_calls.title")
    # 模拟后台线程在写入前被取消：token 只随线程栈丢弃，core 无全局注册表。
    fence = ctx.begin_session_mutation("session_branch.undo")
    ctx.add_user("main path")
    assert ctx.validate_background_token(cancelled) is False
    fence.release()
    fresh = ctx.acquire_background_token("model_calls.title")
    assert ctx.validate_background_token(fresh) is True
    ctx.append_control("sys_internal", {"kind": "title"},
                       background_token=fresh)


def test_resume_resets_generation_and_tokens():
    ctx = ContextManager("SYS")
    ctx.add_user("hi")
    token = ctx.acquire_background_token("model_calls.title")
    ctx.append_control("sys_internal", {"kind": "title", "text": "T"},
                       background_token=token)
    fence = ctx.begin_session_mutation("session_branch.revert")
    assert ctx.session_generation == 1
    fence.release()
    events = [ev.to_dict() for ev in ctx.events]
    resumed = ContextManager.from_events("SYS", events)
    assert resumed.session_generation == 0
    assert resumed.validate_background_token(token) is False
    fresh = resumed.acquire_background_token("model_calls.title")
    assert fresh.generation == 0
    for ev in events:
        payload = ev.get("payload") or {}
        assert "background_token" not in payload
        assert "session_generation" not in payload
        assert "fence_id" not in payload


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_generation_token_and_fence_lifecycle,
        test_main_content_writes_unaffected_by_fence,
        test_rejected_append_is_atomic,
        test_valid_token_marks_sidecall_events,
        test_marker_forgery_rejected,
        test_foreign_context_and_from_branch_generation,
        test_concurrent_fence_invalidates_worker_token,
        test_concurrent_token_appends_single_timeline,
        test_cancelled_background_operation_does_not_block_main_path,
        test_resume_resets_generation_and_tokens,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"✅ {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    print()
    if failed:
        print(f"会话写栅栏测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败 ❌")
        sys.exit(1)
    print(f"会话写栅栏测试全部通过 ✅（{len(tests)} 项）")
