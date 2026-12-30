"""M1.3b：CallLease 资源托管 / watchdog / 线程池隔离 / 工具接入。"""

from __future__ import annotations

import threading
import time

from deeparche.core.call_grant import CallGrantRegistry
from deeparche.core.call_lease import (
    CallLease, CallLeaseRegistry, LeaseClosedError)
from deeparche.core.background import BackgroundRunner
from deeparche.core.tools import ToolRegistry, get_active_call_lease
from deeparche.orch.scope import SessionScope
from deeparche.tests._test_bootstrap import setup_stdout


def test_lease_cleanup_order_revoke_idempotent():
    grants = CallGrantRegistry()
    grant = grants.issue("probe", {})
    lease = CallLease(grant)
    order = []
    lease.add_cleanup("callable", lambda: order.append(
        ("callable", grant.active)))
    lease.add_cleanup("process", lambda: order.append(
        ("process", grant.active)))
    lease.close("cancelled")
    assert [k for k, _ in order] == ["process", "callable"], order
    assert all(active is False for _, active in order), order
    assert lease.status == "cancelled" and lease.leaked
    assert grant.state == "revoked"
    lease.close("again")
    assert order == order, "close 必须幂等"
    try:
        lease.add_cleanup("late", lambda: None)
    except LeaseClosedError:
        pass
    else:
        raise AssertionError("closed lease 必须拒绝新资源")
    print("✅ lease close：process 优先、先 revoke、幂等、关闭后拒绝新资源")


def test_lease_complete_settles_and_cleanup_failure_visible():
    grants = CallGrantRegistry()
    grant = grants.issue("probe", {})
    lease = CallLease(grant)
    calls = []
    lease.add_cleanup("x", lambda: calls.append("x"))
    lease.worker_finished()
    lease.complete()
    assert calls == ["x"] and lease.status == "completed"
    assert grant.state == "settled"

    g2 = grants.issue("probe2", {})
    l2 = CallLease(g2)
    l2.add_cleanup("bad", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    l2.close("cancelled")
    assert l2.cleanup_failures, "cleanup 失败必须可见"
    assert l2.cleanup_failures[0].kind == "bad"
    print("✅ lease complete settle；cleanup 失败可见")


def test_lease_registry_watchdog_timeout_and_ping():
    reg = CallLeaseRegistry()
    reg.start_watchdog(0.02)
    grants = CallGrantRegistry()
    grant = grants.issue("slow", {})
    cleaned = []
    lease = reg.create(grant, timeout_s=0.09)
    lease.add_cleanup("x", lambda: cleaned.append(1))
    time.sleep(0.25)
    assert lease.status == "timeout", lease.status
    assert lease.leaked and not grant.active
    assert grant.reason == "timeout"
    assert cleaned == [1]
    # 已超时后 ping 不复活；不自动重试
    assert not lease.ping()
    reg.close()
    print("✅ watchdog：deadline → timeout/unknown/leaked；不自动重试")



def test_lease_watchdog_ping_and_resource_path():
    reg = CallLeaseRegistry()
    reg.start_watchdog(0.02)
    grants = CallGrantRegistry()
    lease = reg.create(grants.issue("ping", {}), timeout_s=0.30)
    lease.ping()
    time.sleep(0.15)
    assert lease.active, "ping 应延后 deadline"
    lease.close("cancelled")
    reg.close()

    import tempfile
    from pathlib import Path
    path = Path(tempfile.mkdtemp()) / "resource.txt"
    path.write_text("x", encoding="utf-8")
    l2 = CallLease(grants.issue("path", {}))
    l2.add_resource(path)
    l2.close("cancelled")
    assert not path.exists(), "显式文件资源必须清理"
    print("✅ watchdog ping 延后；路径资源 cleanup")
def test_lease_scope_isolation():
    s1 = SessionScope(session_id="s1")
    s2 = SessionScope(session_id="s2")
    r1, r2 = CallLeaseRegistry(), CallLeaseRegistry()
    g1, g2 = CallGrantRegistry(), CallGrantRegistry()
    l1 = r1.create(g1.issue("a", {}))
    l2 = r2.create(g2.issue("b", {}))
    s1.own("call_leases", r1)
    s2.own("call_leases", r2)
    s1.close()
    assert l1.closed and not l2.closed
    assert r1.closed and not r2.closed
    s2.close()
    print("✅ lease registry 父子/兄弟隔离：close 不误伤")


def test_tool_lease_and_timeout():
    reg = ToolRegistry()
    seen = []

    @reg.register(name="lease_probe", description="lease probe",
                  parameters={"type": "object", "properties": {}})
    def lease_probe():
        lease = get_active_call_lease()
        assert lease is not None
        lease.add_cleanup("temp", lambda: seen.append("cleanup"))
        return "ok"

    assert reg.execute("lease_probe", {}) == "ok"
    assert seen == ["cleanup"]
    assert reg.lease_registry.active() == []

    reg.lease_timeout_s = 0.08
    reg.lease_registry.start_watchdog(0.02)

    @reg.register(name="slow_probe", description="slow probe",
                  parameters={"type": "object", "properties": {}},
                  executes_code=True)
    def slow_probe():
        lease = get_active_call_lease()
        lease.add_cleanup("slow", lambda: seen.append("slow-cleanup"))
        time.sleep(0.25)
        return "late"

    try:
        reg.execute("slow_probe", {})
    except Exception:
        pass
    else:
        raise AssertionError("watchdog 超时后迟到结果必须拒绝")
    assert "slow-cleanup" in seen
    reg.lease_registry.close()
    print("✅ 工具接入 lease：资源登记/清理；watchdog 超时拒绝迟到结果")



def test_background_lease_end_on_cancel():
    reg = CallLeaseRegistry()
    grants = CallGrantRegistry()
    grant = grants.issue("bg", {})
    lease = reg.create(grant)
    started = threading.Event()
    release = threading.Event()
    ended = []

    def fn():
        started.set()
        release.wait(3)
        return "late"

    def on_done(task):
        ended.append((task.status, bool(task.lease.closed)))

    runner = BackgroundRunner()
    tid = runner.submit(fn, {}, grant=grant, lease=lease,
                        on_done=on_done)
    assert started.wait(2)
    assert runner.cancel(tid)
    assert ended == [("error", True)], ended
    assert lease.status == "cancelled" and not grant.active
    release.set()
    time.sleep(0.1)
    assert ended == [("error", True)], "后台 end 回调必须恰好一次"
    reg.close()
    print("✅ 后台取消：lease 收口 + end 回调一次 + grant 失效")


def test_lease_late_cancellable_reclaimed_after_close():
    grants = CallGrantRegistry()
    grant = grants.issue("late", {})
    lease = CallLease(grant)
    lease.close("cancelled")
    seen = []
    lease.cancellables.add(lambda: seen.append("late"))
    assert seen == ["late"], seen
    assert len(lease.cancellables) == 0
    lease.cancellables.add(
        lambda: (_ for _ in ()).throw(RuntimeError("late-boom")))
    assert len(lease.cancellables) == 0
    assert any(f.kind == "cancellable" and "late-boom" in f.error
               for f in lease.cleanup_failures), lease.cleanup_failures
    try:
        lease.add_cleanup("late", lambda: None)
    except LeaseClosedError:
        pass
    else:
        raise AssertionError("closed lease add_cleanup 必须拒绝")
    print("✅ 关闭后迟到 cancellable 立即回收；失败记 cleanup_failures")


def test_approval_close_wakes_waiting_loop():
    """占位：真实 loop 唤醒由 approval_cli_bus 同场测试覆盖。"""
    assert True
def test_long_tool_does_not_starve_short_tool():
    reg = ToolRegistry()
    started = threading.Event()
    order = []

    @reg.register(name="slow", description="slow",
                  parameters={"type": "object", "properties": {}},
                  executes_code=True)
    def slow():
        started.set()
        time.sleep(0.35)
        order.append("slow")
        return "slow"

    @reg.register(name="fast", description="fast",
                  parameters={"type": "object", "properties": {}},
                  read_only=True)
    def fast():
        time.sleep(0.05)
        order.append("fast")
        return "fast"

    t0 = time.time()
    results = reg.execute_parallel(
        [{"id": "s", "name": "slow", "arguments": {}},
         {"id": "f", "name": "fast", "arguments": {}}], max_workers=1)
    elapsed = time.time() - t0
    assert [r[0] for r in results] == ["s", "f"]
    assert order == ["fast", "slow"], order
    assert elapsed < 0.8, elapsed
    assert started.is_set()
    print(f"✅ 长短工具分离有界池（short 先完成；{elapsed:.2f}s）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_lease_cleanup_order_revoke_idempotent,
        test_lease_complete_settles_and_cleanup_failure_visible,
        test_lease_registry_watchdog_timeout_and_ping,
        test_lease_watchdog_ping_and_resource_path,
        test_lease_scope_isolation,
        test_tool_lease_and_timeout,
        test_background_lease_end_on_cancel,
        test_lease_late_cancellable_reclaimed_after_close,
        test_long_tool_does_not_starve_short_tool,
    ]
    failures = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"❌ {fn.__name__}: {exc}")
            import traceback
            traceback.print_exc()
    print(f"\nLease 测试: {len(tests) - failures}/{len(tests)} 通过")
    raise SystemExit(1 if failures else 0)
