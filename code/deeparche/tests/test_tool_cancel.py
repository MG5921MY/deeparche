"""工具取消（2026-08-18——最简方案内核）测试。

覆盖：
1. execute_parallel cancel_check 触发 → 未完成调用补 TOOL_CANCELLED
   （tool_call↔tool_result 配对完整——模型上下文一致）
2. 注册集资源终止：callable 回调被调用 / Popen 内核杀（进程树）
3. shell_execute 直连版注册（长命令取消 → 真实进程终止）
4. 上下文隔离（contextvar 注册集批次独立——工具线程可访问）

运行：python tests/test_tool_cancel.py
"""

import subprocess
import sys
import threading
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.errors import TOOL_CANCELLED
from deeparche.core.tools import (
    ToolRegistry, get_active_call_grant, get_active_cancellables)
from deeparche.core.call_grant import (
    CallGrantError, CallGrantRegistry, canonical_args_hash)


# ============================================================
# 1. execute_parallel 取消 → TOOL_CANCELLED 配对完整
# ============================================================

def test_cancel_check_fills_pairing():
    """cancel_check 触发 → 未完成调用补 TOOL_CANCELLED（配对完整）。"""
    reg = ToolRegistry()
    release = threading.Event()

    @reg.register(name="slow", description="慢工具",
                  parameters={"type": "object", "properties": {}})
    def slow(**kw):
        release.wait(5)
        return "不应返回"

    calls = [{"id": "c1", "name": "slow", "arguments": {}}]
    flag = {"cancelled": False}

    def cancel_check():
        flag["cancelled"] = True  # 立即取消
        return True

    try:
        results = reg.execute_parallel(calls, 2, cancel_check=cancel_check)
    finally:
        release.set()
    assert len(results) == 1, "结果应含取消项（配对完整）"
    call_id, name, result, is_error = results[0]
    assert call_id == "c1" and name == "slow"
    assert is_error is True
    assert isinstance(result, dict), "取消结果应带 error_code 旁路"
    assert result["error_code"] == TOOL_CANCELLED, result
    assert "已被取消" in result["text"]
    print("✅ cancel_check → TOOL_CANCELLED 补配对（配对完整）")


def test_cancel_preserves_completed():
    """取消时已完成调用保留结果——未完成补取消（混合批次）。"""
    reg = ToolRegistry()
    release = threading.Event()

    @reg.register(name="fast", description="快工具",
                  parameters={"type": "object", "properties": {}})
    def fast(**kw):
        return "ok"

    @reg.register(name="slow", description="慢工具",
                  parameters={"type": "object", "properties": {}})
    def slow(**kw):
        release.wait(5)
        return "不应返回"

    calls = [{"id": "c1", "name": "fast", "arguments": {}},
             {"id": "c2", "name": "slow", "arguments": {}}]
    started = {"t": 0.0}

    def cancel_check():
        # 首个完成事件后触发（c1 已完成——c2 未完成）
        return time.time() - started["t"] > 0.5

    started["t"] = time.time()
    try:
        results = reg.execute_parallel(calls, 2, cancel_check=cancel_check)
    finally:
        release.set()
    by_id = {r[0]: r for r in results}
    assert len(by_id) == 2, "配对完整（fast 完成 + slow 取消）"
    assert by_id["c1"][2] == "ok" and by_id["c1"][3] is False
    assert by_id["c2"][3] is True
    assert isinstance(by_id["c2"][2], dict) \
        and by_id["c2"][2]["error_code"] == TOOL_CANCELLED
    print("✅ 混合批次（已完成保留 + 未完成补取消）")


# ============================================================
# 2. 注册集资源终止（callable / Popen）
# ============================================================

def test_registry_callable_invoked():
    """注册集 callable 回调：取消遍历时被调用（协作式中断）。"""
    reg = ToolRegistry()
    invoked = {"n": 0}
    started = {"v": False}
    release = threading.Event()

    @reg.register(name="coop", description="协作工具",
                  parameters={"type": "object", "properties": {}})
    def coop(**kw):
        r = get_active_cancellables()
        assert r is not None, "工具线程应可访问注册集（contextvar 快照传播）"
        r.add(lambda: invoked.__setitem__("n", invoked["n"] + 1))
        started["v"] = True
        release.wait(5)
        return "不应返回"

    try:
        results = reg.execute_parallel(
            [{"id": "c1", "name": "coop", "arguments": {}}], 1,
            cancel_check=lambda: started["v"])
    finally:
        release.set()
    assert invoked["n"] == 1, f"取消应调用 callable 回调: {invoked}"
    assert results[0][3] is True
    print("✅ 注册集 callable 回调（协作式中断被调用）")


def test_registry_popen_killed():
    """注册集 Popen：取消遍历内核杀进程树（真实进程终止）。"""
    reg = ToolRegistry()
    started = {"v": False}

    @reg.register(name="shellish", description="进程工具",
                  parameters={"type": "object", "properties": {}})
    def shellish(**kw):
        r = get_active_cancellables()
        # 用 sleep 进程模拟 shell 子进程（跨平台）——独立进程组/会话
        # （对齐 sandbox/_run_with_timeout——killpg/taskkill 不波及父组）
        if sys.platform == "win32":
            from deeparche.core.environment import NO_WINDOW_FLAGS
            proc = subprocess.Popen(["powershell", "-NoProfile", "-Command",
                                     "Start-Sleep -Seconds 30"],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    # 新进程组（杀树用）+ **不弹窗**（组标志
                                    # 本身不保证无窗口——两者都要）
                                    creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                                                   | NO_WINDOW_FLAGS))
        else:
            proc = subprocess.Popen(["sleep", "30"],  # no-window-exempt: 仅 POSIX 分支（无控制台窗口概念）
                                    start_new_session=True)
        if r is not None:
            r.add(proc)
            started["v"] = True
        try:
            proc.wait()
        finally:
            if r is not None:
                r.discard(proc)
        return "不应返回"

    results = reg.execute_parallel(
        [{"id": "c1", "name": "shellish", "arguments": {}}], 1,
        cancel_check=lambda: started["v"])
    assert results[0][3] is True, "取消后工具应返回错误状态"
    print("✅ 注册集 Popen 内核杀（取消遍历终止真实进程）")


# ============================================================
# 3. shell_execute 直连版注册（长命令取消 → 进程终止）
# ============================================================

def test_shell_direct_registration():
    """shell_execute 直连版：长命令执行中取消 → 内核杀 + TOOL_CANCELLED。"""
    from deeparche.builtin.shell_tool import register_shell_tool
    from deeparche.core.environment import detect_shell_name
    reg = ToolRegistry()
    register_shell_tool(reg, work_dir=".")
    shell = detect_shell_name()

    if shell in ("pwsh", "powershell", "cmd"):
        cmd = "Start-Sleep -Seconds 30" if shell != "cmd" else "timeout /t 30 /nobreak >nul"
    else:
        cmd = "sleep 30"

    _t0 = time.time()
    results = reg.execute_parallel(
        [{"id": "c1", "name": "shell_execute",
          "arguments": {"command": cmd, "timeout": 30}}], 1,
        cancel_check=lambda: time.time() - _t0 > 0.5)
    r = results[0]
    assert r[3] is True, "取消后 shell 应报错误状态"
    assert isinstance(r[2], dict) and r[2]["error_code"] == TOOL_CANCELLED, r[2]
    print("✅ shell_execute 直连注册（取消 → 内核杀 + TOOL_CANCELLED）")


def test_webfetch_cooperative_cancel():
    """webfetch 协作式取消（2026-08-18）：取消回调 close 响应 → read 立即
    中断（不再等满 10s 超时）——execute_parallel 补 TOOL_CANCELLED 配对。"""
    import http.client
    import deeparche.builtin.webfetch_tool as wf_mod
    from deeparche.builtin.webfetch_tool import register_webfetch_tool

    class BlockingResp:
        """假响应：read 阻塞直到 close（模拟慢网络——取消中断点）。"""

        def __init__(self):
            self.closed = False
            self.headers = type("H", (), {"get": lambda self, k, d=None: "text/plain"})()

        def read(self, n):
            while not self.closed:
                time.sleep(0.02)
            raise http.client.RemoteDisconnected("cancelled")

        def close(self):
            self.closed = True

    real_urlopen = wf_mod.urllib.request.urlopen
    wf_mod.urllib.request.urlopen = lambda req, timeout=10: BlockingResp()
    try:
        reg = ToolRegistry()
        register_webfetch_tool(reg)
        results = reg.execute_parallel(
            [{"id": "c1", "name": "webfetch",
              "arguments": {"url": "https://example.com/x"}}], 1,
            cancel_check=lambda: True)
        r = results[0]
        assert r[3] is True, "取消后应报错误状态"
        assert isinstance(r[2], dict) and r[2]["error_code"] == TOOL_CANCELLED, r[2]
    finally:
        wf_mod.urllib.request.urlopen = real_urlopen
    print("✅ webfetch 协作式取消（close 中断 read——TOOL_CANCELLED 配对）")


# ============================================================
# OUT-000883 T2：非阻塞取消 / 登记窗口竞态
# ============================================================

def test_cancel_blocked_tool_returns_bounded():
    """Event.wait 阻塞工具：取消有界返回，不等 worker/固定 2s/with shutdown。"""
    reg = ToolRegistry()
    started = threading.Event()
    release = threading.Event()

    @reg.register(name="blocked", description="阻塞工具",
                  parameters={"type": "object", "properties": {}})
    def blocked(**kw):
        started.set()
        release.wait(10)
        return "LATE_MUST_NOT_ACCEPT"

    def cancel_check():
        return started.is_set()

    t0 = time.perf_counter()
    try:
        results = reg.execute_parallel(
            [{"id": "c1", "name": "blocked", "arguments": {}}], 1,
            cancel_check=cancel_check)
    finally:
        release.set()
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"取消返回仍被 worker 阻塞: {elapsed:.3f}s"
    assert len(results) == 1 and results[0][3] is True
    assert results[0][2]["error_code"] == TOOL_CANCELLED, results[0]
    assert "LATE_MUST_NOT_ACCEPT" not in str(results)
    assert reg.lease_registry.active() == []
    print(f"✅ 阻塞工具取消有界返回（{elapsed * 1000:.1f}ms；迟到结果不采信）")


def test_cancel_time_sleep_tool_returns_bounded():
    """不可取消 time.sleep 工具：取消仍快速返回（线程留在后台，结果丢弃）。"""
    reg = ToolRegistry()
    started = threading.Event()

    @reg.register(name="sleeper", description="sleep 工具",
                  parameters={"type": "object", "properties": {}})
    def sleeper(**kw):
        started.set()
        time.sleep(0.8)
        return "LATE_SLEEP_RESULT"

    t0 = time.perf_counter()
    results = reg.execute_parallel(
        [{"id": "c1", "name": "sleeper", "arguments": {}}], 1,
        cancel_check=started.is_set)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"sleep 工具取消返回过慢: {elapsed:.3f}s"
    assert results[0][3] is True
    assert results[0][2]["error_code"] == TOOL_CANCELLED, results[0]
    assert "LATE_SLEEP_RESULT" not in str(results)
    print(f"✅ time.sleep 工具取消有界返回（{elapsed * 1000:.1f}ms）")


def test_cancel_unstarted_future_attempt_status():
    """有界池排队未启动 future：cancel=True ⇒ cancelled；运行中 ⇒ leaked。"""
    reg = ToolRegistry()
    started = threading.Event()
    release = threading.Event()
    ends = {}

    @reg.register(name="blocker", description="阻塞",
                  parameters={"type": "object", "properties": {}})
    def blocker(**kw):
        started.set()
        release.wait(5)
        return "LATE"

    @reg.register(name="queued", description="排队",
                  parameters={"type": "object", "properties": {}})
    def queued(**kw):
        return "SHOULD_NOT_RUN"

    def lifecycle(phase, call, grant, tool_def, result=None,
                  is_error=False, attempt_status=None, **kw):
        if phase == "end":
            ends[call["id"]] = attempt_status

    t0 = time.perf_counter()
    try:
        results = reg.execute_parallel(
            [{"id": "c1", "name": "blocker", "arguments": {}},
             {"id": "c2", "name": "queued", "arguments": {}}],
            1, cancel_check=started.is_set, lifecycle=lifecycle)
    finally:
        release.set()
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"取消返回过慢: {elapsed:.3f}s"
    assert [r[0] for r in results] == ["c1", "c2"], results
    assert all(r[3] is True and r[2]["error_code"] == TOOL_CANCELLED
               for r in results), results
    assert ends == {"c1": "leaked", "c2": "cancelled"}, ends
    assert "SHOULD_NOT_RUN" not in str(results)
    print("✅ 未启动 future=cancelled；运行中=leaked（attempt 状态真实）")


def test_cancel_late_callable_registration_reclaimed():
    """取消早于工具登记 callable：关闭后登记立即回收，不落孤儿。"""
    reg = ToolRegistry()
    entered = threading.Event()
    gate = threading.Event()
    reclaimed = threading.Event()
    box = {}

    @reg.register(name="late_callable", description="晚登记 callable",
                  parameters={"type": "object", "properties": {}})
    def late_callable(**kw):
        r = get_active_cancellables()
        assert r is not None
        box["reg"] = r
        entered.set()
        gate.wait(5)
        r.add(lambda: reclaimed.set())
        return "LATE"

    results = reg.execute_parallel(
        [{"id": "c1", "name": "late_callable", "arguments": {}}], 1,
        cancel_check=entered.is_set)
    gate.set()
    assert reclaimed.wait(2.0), "关闭 lease 后迟到的 callable 未被回收（孤儿）"
    assert len(box["reg"]) == 0, "迟到 callable 不应留在已关闭 lease 注册集"
    assert results[0][2]["error_code"] == TOOL_CANCELLED, results[0]
    assert reg.lease_registry.active() == []
    print("✅ 注册窗口：取消早于登记 ⇒ 关闭后迟到 callable 立即回收")


def test_cancel_late_popen_registration_reclaimed():
    """取消早于工具登记 Popen：关闭后迟到 Popen 立即杀树（真实进程）。"""
    reg = ToolRegistry()
    entered = threading.Event()
    gate = threading.Event()
    box = {}

    @reg.register(name="late_popen", description="晚登记进程",
                  parameters={"type": "object", "properties": {}})
    def late_popen(**kw):
        r = get_active_cancellables()
        assert r is not None
        entered.set()
        gate.wait(5)
        if sys.platform == "win32":
            from deeparche.core.environment import NO_WINDOW_FLAGS
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                               | NO_WINDOW_FLAGS))
        else:
            proc = subprocess.Popen(  # no-window-exempt: 仅 POSIX 分支
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        box["proc"] = proc
        r.add(proc)
        try:
            proc.wait(timeout=10)
        finally:
            r.discard(proc)
        return "LATE"

    try:
        results = reg.execute_parallel(
            [{"id": "c1", "name": "late_popen", "arguments": {}}], 1,
            cancel_check=entered.is_set)
        assert results[0][2]["error_code"] == TOOL_CANCELLED, results[0]
        gate.set()
        deadline = time.time() + 4.0
        while time.time() < deadline and "proc" not in box:
            time.sleep(0.02)
        assert "proc" in box, "工具未执行到晚登记点"
        proc = box["proc"]
        deadline = time.time() + 4.0
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.02)
        assert proc.poll() is not None, "关闭后迟到登记的 Popen 未被杀（孤儿进程）"
    finally:
        gate.set()
        proc = box.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
    print("✅ 注册窗口：取消早于登记 ⇒ 关闭后迟到 Popen 被内核杀树")


# ============================================================
# M1.3a CallGrant
# ============================================================

def test_call_grant_identity_and_generation():
    reg = CallGrantRegistry()
    g1 = reg.issue("x", {"a": 1})
    g2 = reg.issue("x", {"a": 2})
    g3 = reg.issue("x", {"a": 1})
    assert len({g1.call_uid, g2.call_uid, g3.call_uid}) == 3
    assert g1.generation < g2.generation < g3.generation
    assert g1.args_hash == g3.args_hash != g2.args_hash
    assert g1.args_hash == canonical_args_hash("x", {"a": 1})
    assert g1.revoke("cancelled") and not g1.revoke("again")
    assert g1.state == "revoked" and not g1.check()
    try:
        g1.ensure_active()
    except CallGrantError:
        pass
    else:
        raise AssertionError("revoked grant 仍 active")
    assert g2.settle() and g2.state == "settled"
    assert not CallGrantRegistry().validate(g3)
    print("✅ CallGrant：uid/args_hash/generation/revoke/settle/重建失效")


def test_cancel_revokes_before_resource_and_drops_late():
    started = {"v": False}
    gate = {"v": False}
    reg = ToolRegistry()

    @reg.register(name="guarded", description="协作式工具",
                  parameters={"type": "object", "properties": {}})
    def guarded(**kw):
        started["v"] = True
        while not gate["v"]:
            time.sleep(0.01)
        g = get_active_call_grant()
        if g is None or not g.check():
            return "SHOULD_NOT_ACCEPT"
        return "accepted"

    def cancel_check():
        if started["v"]:
            gate["v"] = True
            return True
        return False

    results = reg.execute_parallel(
        [{"id": "c1", "name": "guarded", "arguments": {}}], 1,
        cancel_check=cancel_check)
    _cid, _name, result, is_error = results[0]
    assert is_error is True and isinstance(result, dict), result
    assert result.get("error_code") == TOOL_CANCELLED, result
    assert "SHOULD_NOT_ACCEPT" not in str(result), result
    assert not reg.grant_registry.active(), "取消后残留 active grant"
    print("✅ 取消先 revoke；grant 检查拒绝；迟到结果不采信")


def test_cancel_before_dispatch_never_executes():
    reg = ToolRegistry()
    called = {"v": 0}

    @reg.register(name="never", description="不应执行",
                  parameters={"type": "object", "properties": {}})
    def never(**kw):
        called["v"] += 1
        return "SHOULD_NOT_RUN"

    results = reg.execute_parallel(
        [{"id": "c1", "name": "never", "arguments": {}}], 1,
        cancel_check=lambda: True)
    assert called["v"] == 0, "取消在派发前不得执行工具"
    assert results[0][2]["error_code"] == TOOL_CANCELLED, results[0]
    assert reg.grant_registry.active() == []
    print("✅ 派发前取消：不 issue/不执行工具")


def test_registry_accepting_fail_closed():
    reg = CallGrantRegistry()
    g = reg.issue("x", {})
    assert reg.revoke_all() == 1 and not reg.accepting
    try:
        reg.issue("x", {})
    except CallGrantError:
        pass
    else:
        raise AssertionError("revoke_all 后仍能 issue")
    reg.begin_turn()
    g2 = reg.issue("x", {})
    assert g2.active and reg.accepting
    reg.close()
    assert not reg.accepting
    try:
        reg.issue("x", {})
    except CallGrantError:
        pass
    else:
        raise AssertionError("close 后仍能 issue")
    try:
        reg.begin_turn()
    except CallGrantError:
        pass
    else:
        raise AssertionError("close 后可复活")
    print("✅ registry accepting：revoke_all→拒绝；begin_turn→恢复；close→永久")


def test_direct_execute_fail_closed_after_cancel():
    reg = ToolRegistry()
    called = {"v": 0}
    @reg.register(name="direct", description="直接工具",
                  parameters={"type": "object", "properties": {}})
    def direct(**kw):
        called["v"] += 1
        return "SHOULD_NOT_RUN"
    reg.grant_registry.revoke_all("cancel")
    try:
        reg.execute("direct", {})
    except Exception:
        pass
    else:
        raise AssertionError("取消后直接 execute 仍执行")
    assert called["v"] == 0
    single = reg.execute_parallel([{"id": "c1", "name": "direct", "arguments": {}}], 1)
    assert single[0][3] is True and called["v"] == 0, single
    reg.grant_registry.begin_turn()
    assert reg.execute("direct", {}) == "SHOULD_NOT_RUN" and called["v"] == 1
    print("✅ 直接 execute/单调用路径取消后 fail-closed；begin_turn 恢复")


def test_scope_close_execute_fail_closed():
    from deeparche.orch.scope import SessionScope
    scope = SessionScope(session_id="s")
    reg = ToolRegistry()
    scope.own("call_grants", reg.grant_registry)
    scope.close()
    called = {"v": 0}
    @reg.register(name="afterclose", description="close 后",
                  parameters={"type": "object", "properties": {}})
    def afterclose(**kw):
        called["v"] += 1
        return "SHOULD_NOT_RUN"
    try:
        reg.execute("afterclose", {})
    except Exception:
        pass
    else:
        raise AssertionError("scope.close 后 execute 仍执行")
    assert called["v"] == 0
    print("✅ scope.close 后 execute fail-closed")


def test_loop_cancel_revokes_first():
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    reg = ToolRegistry()
    loop = AgentLoop(None, ContextManager("SYS"), reg)
    g = reg.grant_registry.issue("x", {})
    loop.cancel()
    assert g.state == "revoked" and loop.is_cancelled
    print("✅ loop.cancel 先 revoke grant")


def test_scope_grant_isolation_and_close_revoke():
    from deeparche.orch.scope import SessionScope
    p = SessionScope(session_id="p")
    c = p.child(session_id="c")
    rp, rc = CallGrantRegistry(), CallGrantRegistry()
    p.own("call_grants", rp)
    c.own("call_grants", rc)
    gp = rp.issue("x", {})
    gc = rc.issue("x", {})
    c.close()
    assert gc.state == "revoked" and gp.state == "issued"
    assert rp.validate(gp)
    p.close()
    assert gp.state == "revoked"
    print("✅ 父子 scope：只撤销目标 scope；关闭级联 revoke")


# ============================================================

if __name__ == "__main__":
    test_cancel_check_fills_pairing()
    test_cancel_preserves_completed()
    test_registry_callable_invoked()
    test_registry_popen_killed()
    test_shell_direct_registration()
    test_webfetch_cooperative_cancel()
    test_cancel_blocked_tool_returns_bounded()
    test_cancel_time_sleep_tool_returns_bounded()
    test_cancel_unstarted_future_attempt_status()
    test_cancel_late_callable_registration_reclaimed()
    test_cancel_late_popen_registration_reclaimed()
    test_call_grant_identity_and_generation()
    test_cancel_revokes_before_resource_and_drops_late()
    test_cancel_before_dispatch_never_executes()
    test_registry_accepting_fail_closed()
    test_direct_execute_fail_closed_after_cancel()
    test_scope_close_execute_fail_closed()
    test_loop_cancel_revokes_first()
    test_scope_grant_isolation_and_close_revoke()
    print("\n全部工具取消测试通过 ✅")
