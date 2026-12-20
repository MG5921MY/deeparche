#!/usr/bin/env python3
"""批4 S1 InputQueue 专项测试（2026-09-22）。

覆盖（S1 契约）：
1. 队列单元：FIFO 顺序 / 深度上限拒绝（可见）/ source 必填 / 未知 kind /
   未接线 handler / 控制消息即时派发（不入队、结果回传）/ process_until
   指定条目结果 / depth·in_flight 观测 / 审计事件（带 source）；
2. 双来源交替入队（cli/api）FIFO 顺序；
3. 并发双写入者：不丢失（accepted+rejected=总数）、上限生效、串行消费；
4. ProductRuntime 集成（Mock LLM）：run/stream 经队列（深度归零）；
   submit 显式面；confirm 控制消息经队列（回合内 decider 包装）；
   cancel 经队列（loop.cancel 回路）。
5. T4（PLAN-000454）：enqueued_mono 单调计时 / queue_wait_ms 经 payload 交付
   handler / wall 跳变不影响等待 / 控制消息与空队不伪造 / 端到端进入
   sys_turn_meta.timing.queue_wait_ms。

运行：python tests/test_input_queue.py
"""

import os
import sys
import threading
import time
from collections.abc import Mapping

code_dir = None
from pathlib import Path
code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(code_dir / "deeparche" / "tests"))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.product.orch.input_queue import (  # noqa: E402
    ALL_KINDS,
    KIND_CANCEL,
    KIND_COMMAND,
    KIND_CONFIRM,
    KIND_USER_TEXT,
    InputHandlers,
    InputQueue,
)


def _q(max_depth: int | None = None, **handlers):
    events: list[tuple] = []
    kw = {"max_depth": max_depth} if max_depth is not None else {}
    q = InputQueue(InputHandlers(**handlers), on_event=lambda e, d: events.append(
        (e, d.get("source"), d.get("kind"))), **kw)
    return q, events


def test_queue_unit_semantics():
    """FIFO / 拒绝（深度与参数）/ 控制即时 / process_until / 观测 / 审计。"""
    seen: list[str] = []
    q, events = _q(user_text=lambda p: seen.append(p["text"]) or p["text"],
                   confirm=lambda p: "approved")
    a = q.enqueue(KIND_USER_TEXT, {"text": "t1"}, source="cli")
    b = q.enqueue(KIND_USER_TEXT, {"text": "t2"}, source="api")
    assert a.accepted and a.queued and a.item_id and b.accepted
    assert q.depth == 2
    assert q.process_until(b.item_id, timeout=2) == "t2"   # 自己那条（FIFO 前一条也已消费）
    assert seen == ["t1", "t2"], seen                       # FIFO 顺序
    assert q.depth == 0 and q.in_flight is None
    # 控制消息：即时派发（不入队——depth 不变；结果回传）
    control = q.enqueue(KIND_CONFIRM, {}, source="cli")
    assert control.accepted and not control.queued and control.result == "approved"
    assert q.depth == 0
    # 参数/接线拒绝（可见错误——不静默）
    assert q.enqueue("nope", {}, source="cli").accepted is False
    assert "未知 kind" in q.enqueue("nope", {}, source="cli").error
    assert "source 必填" in q.enqueue(KIND_USER_TEXT, {}, source=" ").error
    q2, _ = _q()
    assert "未安装" in q2.enqueue(KIND_COMMAND, {"text": "/x"},
                                  source="cli").error
    # 审计事件带 source
    kinds = [(e, s) for e, s, _ in events]
    assert ("enqueue", "cli") in kinds and ("control", "cli") in kinds
    print("✅ 队列单元（FIFO/控制即时/拒绝可见/观测/审计 source）")


def test_pending_manage_and_start_audit():
    """W-UI4a（2026-09-26）：list_pending / update_text / remove / in_flight 拒绝
    + start 审计（消费开始）+ set_event_sink 可替换。"""
    import threading
    import time as _time

    gate = threading.Event()

    def blocking(p):
        # 真实契约：user_text payload = {"task": ...}（展示面经 payload_text 单源）
        if p.get("task") == "hold" or p.get("text") == "hold":
            gate.wait(timeout=5)
        return p.get("task") or p.get("text")

    q, events = _q(user_text=blocking, command=lambda p: "cmd")
    a = q.enqueue(KIND_USER_TEXT, {"task": "hold"}, source="webui")   # 真实键：task
    b = q.enqueue(KIND_USER_TEXT, {"task": "second"}, source="webui")
    c = q.enqueue(KIND_COMMAND, {"text": "/cost"}, source="webui")
    assert a.accepted and b.accepted and c.accepted
    # list_pending：FIFO + 文本 + 控制消息不入队
    pending = q.list_pending()
    assert [i["item_id"] for i in pending] == [a.item_id, b.item_id, c.item_id]
    # 展示面文本单源：user_text(task) 与 command(text) 都读得到
    assert [i["text"] for i in pending] == ["hold", "second", "/cost"]
    assert all(i["kind"] in ("user_text", "command") for i in pending)
    # 改：pending 可改（消费到新文本）；空文本/未知 id 拒绝（可见）
    assert q.update_text(b.item_id, "second-edited") is True
    assert q.update_text(b.item_id, "   ") is False
    assert q.update_text("in-999", "x") is False
    assert q.list_pending()[1]["text"] == "second-edited"
    # 删：pending 可删（深度下降）；未知 id 拒绝
    assert q.remove(c.item_id) is True
    assert q.remove(c.item_id) is False
    assert q.depth == 2
    # 审计：queue_update / queue_remove
    assert any(e == "queue_update" for e, _, _ in events)
    assert any(e == "queue_remove" for e, _, _ in events)
    # 起消费者（"hold" 在途）→ in_flight 期间：改/删被拒 + in_flight_item 可见
    th = threading.Thread(target=lambda: q.process_until(a.item_id, timeout=5))
    th.start()
    deadline = _time.time() + 3
    while q.in_flight is None and _time.time() < deadline:
        _time.sleep(0.01)
    assert q.in_flight == a.item_id
    item = q.in_flight_item
    assert item and item["item_id"] == a.item_id and item["text"] == "hold"
    assert q.update_text(a.item_id, "nope") is False      # in_flight 拒绝
    assert q.remove(a.item_id) is False                   # in_flight 拒绝
    # start 审计（消费开始——展示层据此转「执行中」）
    assert any(e == "start" and d == a.item_id
               for e, _, d in [(e, s, k) for e, s, k in events] + [("start", None, None)]
               ) or any(e == "start" for e, _, _ in events)
    gate.set()
    th.join(timeout=6)
    # a（hold）完成；b（second-edited）仍在队（FIFO——process_until 只跑到 a）
    assert q.in_flight is None and q.depth == 1
    assert q.list_pending()[0]["text"] == "second-edited"
    # user_text 编辑必须真正作用于既有 handler（task 与 text 同步）
    assert q.process_until(b.item_id, timeout=2) == "second-edited"
    assert q.depth == 0
    # set_event_sink：替换后新事件进新 sink
    newer: list[str] = []
    q.set_event_sink(lambda e, d: newer.append(e))
    q.enqueue(KIND_USER_TEXT, {"text": "z"}, source="webui")
    assert "enqueue" in newer
    print("✅ W-UI4a 队列管理（list/update/remove/in_flight 拒绝/start 审计/sink 替换）")


def test_user_text_enqueue_ts_contract():
    """0.26.1（S1b 语义修正）：user_text 入队即带 ts（入队时刻单源）——
    预置值不覆盖；command 不注入；start 审计带 ts（展示面事件链同源）。"""
    import re as _re

    from deeparche.orch.messages import utc_now_iso

    seen_events: list[tuple] = []

    def _rec(e: str, d: dict) -> None:
        seen_events.append((e, dict(d)))

    q = InputQueue(InputHandlers(user_text=lambda p: p.get("task"),
                                 command=lambda p: "cmd",
                                 confirm=lambda p: "ok"), on_event=_rec)
    before = utc_now_iso()
    a = q.enqueue(KIND_USER_TEXT, {"task": "t1"}, source="webui")
    assert a.accepted and a.ts, a
    assert _re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", a.ts), a.ts
    assert a.ts >= before, (before, a.ts)
    # 已有 ts → 不覆盖（与 stamp_message 同纪律）
    fixed = "2020-01-01T00:00:00Z"
    b = q.enqueue(KIND_USER_TEXT, {"task": "t2", "ts": fixed}, source="webui")
    assert b.ts == fixed, b
    # command 不注入（命令不落用户消息）；控制消息 ts=None
    c = q.enqueue(KIND_COMMAND, {"text": "/cost"}, source="webui")
    assert c.accepted and not c.ts, c
    assert q.enqueue(KIND_CONFIRM, {}, source="cli").ts is None
    # start 审计带 ts（== 该条目入队值——展示层 active 事件单源）
    q.process_all()
    starts = [d for e, d in seen_events if e == "start"]
    assert starts and starts[0].get("ts") == a.ts, starts
    assert starts[1].get("ts") == fixed, starts
    # 消费后 payload 全量到达 handler（ts 随消息透传——finalize 不再改写）
    print("✅ user_text 入队 ts 契约（ISO-Z 单源 / 已有不覆盖 / command 不注入 / start 审计带 ts）")


def test_atomic_claim_head_and_process_item():
    """PLAN-000416 §12 R4：原子认领（队首校验 + 置 in_flight 同一锁）——
    非队首/在途不消费任何条目；process_item 只消费目标；ts 真实。"""
    seen: list[str] = []
    q, _ = _q(user_text=lambda p: seen.append(p["task"]) or p["task"],
              command=lambda p: True)
    a = q.enqueue(KIND_USER_TEXT, {"task": "first"}, source="cli")
    b = q.enqueue(KIND_USER_TEXT, {"task": "second"}, source="cli")
    assert a.accepted and b.accepted
    assert q.list_pending()[0]["ts"] == a.ts, q.list_pending()

    # 非队首：结构化 not_head；pending 原状、无消费
    claim = q.claim_head(b.item_id)
    assert not claim.accepted and claim.reason == "not_head", claim
    assert [row["item_id"] for row in q.list_pending()] == [
        a.item_id, b.item_id]
    assert q.in_flight is None and seen == []

    # 队首：同一锁弹出并置 in_flight；ts 来自条目本体（非空）
    claim = q.claim_head(a.item_id)
    assert claim.accepted and claim.item_id == a.item_id
    assert claim.ts and claim.ts == a.ts
    assert q.in_flight == a.item_id
    assert q.in_flight_item["ts"] == a.ts
    assert q.depth == 1
    assert q.update_text(a.item_id, "nope") is False
    assert q.remove(a.item_id) is False

    # 在途时再次认领（哪怕队首已变）→ 结构化 not_ready；不消费其他条目
    again = q.claim_head(b.item_id)
    assert not again.accepted and again.reason == "in_flight", again
    assert seen == []

    # 完成认领条目；其他 pending 不被带动
    assert q.process_claimed(claim) == "first"
    assert seen == ["first"]
    assert q.in_flight is None and q.depth == 1

    # process_item：原子认领 + 执行（指定条目；ts 透出）
    out = q.process_item(b.item_id)
    assert out.accepted and out.error == "" and out.result == "second", out
    assert out.ts == b.ts
    assert seen == ["first", "second"] and q.depth == 0

    # 不存在：missing（结构化；不消费）
    missing = q.process_item("in-404")
    assert not missing.accepted and missing.reason == "missing", missing
    print("✅ 原子 claim/process_item（队首校验+in_flight 同锁；"
          "不消费非目标；ts 真实）")


def test_pending_page_bounded_keyset():
    """3B：pending_page 有界投影（O(limit)、keyset=入队序 seq+item_id）。"""
    q, _ = _q(max_depth=20,
              user_text=lambda p: p.get("task") or p.get("text"))
    rows, has_more, depth = q.pending_page(limit=2)
    assert rows == [] and has_more is False and depth == 0
    ids = []
    for i in range(12):
        got = q.enqueue(KIND_USER_TEXT, {"task": f"t{i}"}, source="api")
        assert got.accepted
        ids.append(got.item_id)
    rows, has_more, depth = q.pending_page(limit=5)
    assert depth == 12 and has_more is True
    assert [row["item_id"] for _key, row in rows] == ids[:5]
    keys = [key for key, _row in rows]
    assert keys == [(i + 1, f"in-{i + 1}") for i in range(5)]
    # keyset 比较用整数 seq（in-10 > in-2，不按字符串字典序）
    rows2, has_more2, depth2 = q.pending_page(
        limit=5, after_key=keys[-1])
    assert depth2 == 12 and has_more2 is True
    assert [row["item_id"] for _key, row in rows2] == ids[5:10]
    rows3, has_more3, depth3 = q.pending_page(
        limit=5, after_key=rows2[-1][0])
    assert depth3 == 12 and has_more3 is False
    assert [row["item_id"] for _key, row in rows3] == ids[10:]
    # 分页间更新/删除不改 keyset；入队后移项在后续页出现
    rows_mid, _, _ = q.pending_page(limit=2)
    assert q.update_text(ids[2], "edited") is True
    assert q.remove(ids[3]) is True
    # 删 ids[3] → 后续页跳过该项且无重复
    after = rows_mid[-1][0]
    p2, more2, depth_after = q.pending_page(limit=1, after_key=after)
    assert depth_after == 11 and more2 is True
    assert [r["item_id"] for _k, r in p2] == [ids[2]]
    assert p2[0][1]["text"] == "edited"
    p3, _, _ = q.pending_page(limit=20, after_key=p2[-1][0])
    p3_ids = [r["item_id"] for _k, r in p3]
    assert ids[3] not in p3_ids and len(p3_ids) == len(set(p3_ids))
    assert ids[4:] == p3_ids
    assert q.pending_page(limit=1, after_key=(999, "in-999")) == (
        [], False, 11)
    # limit 非法 fail-visible
    for bad in (0, -1, 501, True, "2"):
        try:
            q.pending_page(limit=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"limit={bad!r} 应拒绝")
    print("✅ pending_page 有界投影（keyset seq+item_id / 更新删除稳定 / limit 拒绝）")


def test_depth_limit_reject():
    """深度上限 → 拒绝第二路（可见错误；不静默丢弃）。"""
    q, events = _q(max_depth=3, user_text=lambda p: p["text"])
    for i in range(3):
        assert q.enqueue(KIND_USER_TEXT, {"text": str(i)},
                         source="cli").accepted
    rejected = q.enqueue(KIND_USER_TEXT, {"text": "overflow"}, source="cli")
    assert not rejected.accepted and "已满" in rejected.error
    assert q.depth == 3
    assert any(e == "reject" for e, _, _ in events)
    print("✅ 深度上限拒绝（可见错误 + reject 审计）")


def test_two_sources_alternating_fifo():
    """双来源（cli/api）交替入队——FIFO 顺序保持。"""
    order: list[str] = []
    q, _ = _q(user_text=lambda p: order.append(p["text"]) or p["text"])
    for i in range(6):
        q.enqueue(KIND_USER_TEXT, {"text": f"t{i}"},
                  source=("cli" if i % 2 == 0 else "api"))
    q.process_all()
    assert order == [f"t{i}" for i in range(6)], order
    print("✅ 双来源交替（FIFO 顺序 = 入队顺序）")


def test_concurrent_two_writers():
    """并发双写入者：不丢失 + 上限生效 + 单消费者串行。"""
    ran: list[str] = []
    lock = threading.Lock()

    def _run(payload):
        with lock:
            ran.append(payload["text"])
        time.sleep(0.001)
        return payload["text"]

    q, _ = _q(max_depth=5, user_text=_run)
    accepted = []
    rejected = []

    def _writer(tag: str) -> None:
        for i in range(10):
            r = q.enqueue(KIND_USER_TEXT, {"text": f"{tag}-{i}"}, source=tag)
            (accepted if r.accepted else rejected).append(r.item_id or r.error)

    threads = [threading.Thread(target=_writer, args=(t,))
               for t in ("cli", "api")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()                 # 写入期**不消费**——上限确定性生效
    assert len(accepted) + len(rejected) == 20, (len(accepted), len(rejected))
    assert len(accepted) <= 5, f"max_depth=5 应限制受理数: {len(accepted)}"
    assert len(rejected) >= 15, f"超限应拒绝（不静默丢弃）: {len(rejected)}"
    assert q.depth == len(accepted)
    q.process_all()              # 单消费者串行消费
    assert q.depth == 0 and q.in_flight is None
    assert len(ran) == len(accepted), (len(ran), len(accepted))
    print(f"✅ 并发双写入者（accepted={len(accepted)}/20，零丢失，队列归零）")


def test_queue_wait_monotonic_contract():
    """T4（PLAN-000454 / CONTRACT D5）：enqueued_mono 单调计时。

    - enqueued_at（wall）保留展示，不参与 duration；
    - claim_head/process_next 用单调时钟算 queue_wait_ms，并经 payload
      交给 handler（队列是唯一来源，调用方预置值不生效）；
    - 控制消息/空队/关闭不计算、不伪造。
    """
    seen: list[dict] = []
    ctrl: list[dict] = []

    def _user(p):
        seen.append(dict(p))
        return p.get("task") or p.get("text")

    q, _ = _q(user_text=_user,
              command=lambda p: seen.append(dict(p)) or True,
              confirm=lambda p: ctrl.append(dict(p)) or "ok")

    # 1) claim 路径：wall 显示值不动，duration 只吃单调时钟
    payload = {"task": "first"}
    a = q.enqueue(KIND_USER_TEXT, payload, source="cli")
    assert a.accepted
    with q._lock:
        item = q._pending[0]
        assert isinstance(item.enqueued_at, float)
        assert isinstance(item.enqueued_mono, float)
        item.enqueued_at -= 3600.0       # 假装 wall 差 1 小时
        item.enqueued_mono -= 0.05       # 实际单调差 50ms
    # 未消费：不改调用方 payload（不伪造）
    assert "queue_wait_ms" not in payload
    # pending 投影不暴露计时内部字段
    row = q.list_pending()[0]
    assert "enqueued_mono" not in row and "queue_wait_ms" not in row, row
    claim = q.claim_head(a.item_id)
    assert claim.accepted
    assert isinstance(claim.queue_wait_ms, int) and not isinstance(
        claim.queue_wait_ms, bool), claim.queue_wait_ms
    # 只可能是单调 50ms（若误用 wall 会是 3,600,000ms）
    assert 40 <= claim.queue_wait_ms < 10000, claim.queue_wait_ms
    assert q.process_claimed(claim) == "first"
    assert seen and seen[-1].get("queue_wait_ms") == claim.queue_wait_ms, seen

    # 2) process_next 路径（process_all）：同样写入 payload
    b = q.enqueue(KIND_USER_TEXT, {"task": "second"}, source="api")
    with q._lock:
        q._pending[0].enqueued_mono -= 0.03
    q.process_all()
    assert b.accepted
    assert isinstance(seen[-1].get("queue_wait_ms"), int), seen[-1]
    assert 20 <= seen[-1]["queue_wait_ms"] < 10000, seen[-1]

    # 3) command 也计算（业务条目；命令不产生 turn timing，但队列事实一致）
    q.enqueue(KIND_COMMAND, {"text": "/cost"}, source="cli")
    with q._lock:
        q._pending[0].enqueued_mono -= 0.02
    q.process_all()
    assert isinstance(seen[-1].get("queue_wait_ms"), int), seen[-1]
    assert 10 <= seen[-1]["queue_wait_ms"] < 10000, seen[-1]

    # 4) 控制消息：即时派发，不计算、不写 payload
    control = q.enqueue(KIND_CONFIRM, {"k": 1}, source="cli")
    assert control.accepted and not control.queued
    assert ctrl and "queue_wait_ms" not in ctrl[-1], ctrl

    # 5) 空队/不存在：不消费、不伪造
    assert q.process_next() is False
    missing = q.claim_head("in-404")
    assert not missing.accepted and missing.reason == "missing", missing
    assert missing.queue_wait_ms is None

    # 6) 会话切换（close 丢弃 pending）：条目被丢弃，不产生等待事实
    q2, _ = _q(user_text=_user)
    c = q2.enqueue(KIND_USER_TEXT, {"task": "dropped"}, source="api")
    assert c.accepted
    assert q2.close(drop_pending=True) == 1
    assert q2.process_next() is False
    closed = q2.claim_head(c.item_id)
    assert not closed.accepted and closed.reason == "closed", closed
    assert closed.queue_wait_ms is None
    print("✅ T4 queue_wait（enqueued_mono/单调 duration/payload 交付/"
          "控制消息与空队关闭不伪造）")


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

    def chat(self, messages, tools=None, capabilities=None, format=None):
        return "队列集成回答", None, None, None, "stop"

    def chat_stream(self, *a, **k):
        yield {"type": "text", "delta": "队列集成回答"}
        yield {"type": "done"}


def test_runtime_integration_with_queue():
    """ProductRuntime：run/stream 经队列；confirm/cancel 控制消息经队列。"""
    import test_product_api
    from deeparche.product.api import ProductRuntime
    import deeparche.orch.providers as providers_mod

    work = test_product_api._make_workdir()
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter()
    os.environ["FAKE_KEY"] = "k"
    try:
        with test_product_api._isolated_user_config():
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            r = rt.run("你好", on_approval=lambda info: "deny")
            assert r is not None and rt.last_content
            assert rt.input_queue.depth == 0 and rt.input_queue.in_flight is None
            events = list(rt.stream("继续", on_approval=lambda info: "deny"))
            assert any(e.type == "done" for e in events)
            assert rt.input_queue.depth == 0
            # 显式入队面（source 必填）
            _sub = rt._submit_internal(KIND_USER_TEXT, {"task": "x"},
                                       source="webui")
            assert _sub.accepted and _sub.queued          # 入队成功（待消费）
            rt.input_queue.process_all()
            assert rt.input_queue.depth == 0
            # confirm 控制消息（回合内 decider 经队列包装）
            seen_control: list = []
            _real_emit = rt.input_queue._on_event
            rt.input_queue._on_event = lambda e, d: (seen_control.append((e, d))
                                                     if e == "control"
                                                     else None)
            assert rt._submit_internal(
                KIND_CONFIRM, {"decider": lambda ev: "approve",
                               "event": object()},
                source="api").result == "approve"
            assert any(d.get("kind") == KIND_CONFIRM for _, d in seen_control)
            rt.input_queue._on_event = _real_emit
            # cancel 控制消息 → loop.cancel 回路
            calls: list = []
            _real_cancel = rt.loop.cancel
            rt.loop.cancel = lambda: calls.append(1)
            try:
                assert rt._submit_internal(KIND_CANCEL, {}, source="cli").result is True
                assert calls == [1]
            finally:
                rt.loop.cancel = _real_cancel
            rt.close()
    finally:
        providers_mod.build_adapter = real
        os.environ.pop("FAKE_KEY", None)
    print("✅ Runtime 集成（run/stream 经队列；submit；confirm/cancel 控制面）")


def test_queue_wait_reaches_turn_timing():
    """T4 端到端：InputQueue → ProductRuntime → SessionRuntime → run_turn。

    用户文本经队列消费后，queue_wait_ms 必须出现在 assistant-target
    sys_turn_meta.timing 中（整数、>=0），且不进入模型消息字节。
    """
    import test_product_api
    from deeparche.product.api import ProductRuntime
    import deeparche.orch.providers as providers_mod

    work = test_product_api._make_workdir()
    real = providers_mod.build_adapter
    providers_mod.build_adapter = lambda **k: _FakeAdapter()
    os.environ["FAKE_KEY"] = "k"
    rt = None
    try:
        with test_product_api._isolated_user_config():
            rt = ProductRuntime(provider="fake", api_key="k", work_dir=str(work),
                                sandbox_mode="passthrough", load_env=False)
            r = rt.run("你好", on_approval=lambda info: "deny")
            assert r is not None and rt.last_content
            ctx = rt.components.context
            metas = [e.payload for e in ctx.events
                     if e.kind == "sys_turn_meta"]
            timed = [m for m in metas
                     if isinstance(m.get("timing"), Mapping)]
            assert len(timed) == 1, timed
            timing = timed[0]["timing"]
            qw = timing.get("queue_wait_ms")
            assert isinstance(qw, int) and not isinstance(qw, bool), timing
            assert qw >= 0, timing
            # T0 契约：timing 不进入模型消息字节（队列等待是前序阶段事实）
            assert "queue_wait_ms" not in repr(ctx.build_messages())
            rt.close()
            rt = None
    finally:
        if rt is not None:
            rt.close()
        providers_mod.build_adapter = real
        os.environ.pop("FAKE_KEY", None)
    print("✅ T4 端到端：queue_wait_ms 进入 sys_turn_meta.timing（不进模型字节）")


def test_same_session_does_not_overlap_turns():
    """OUT-000248 S6：同一 session 同时最多一个 turn。"""
    from deeparche.orch.runtime import TurnCoordinator

    coord = TurnCoordinator()
    lock = threading.Lock()
    active = 0
    max_active = 0
    key = ("work", "sess-1")

    def work():
        nonlocal active, max_active
        with coord.run(key):
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1

    threads = [threading.Thread(target=work) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert max_active == 1, f"同 session 并发 turn: max_active={max_active}"
    print("✅ TurnCoordinator：同 session 串行（max_active=1）")


def test_interrupt_waits_cleanup():
    """OUT-000248 S6：interrupt 调 cancel 并等 cleanup（close_turn）完成。"""
    from deeparche.orch.runtime import TurnCoordinator

    coord = TurnCoordinator()
    key = ("work", "sess-int")
    started = threading.Event()
    cancelled = threading.Event()
    cleaned = threading.Event()

    def cancel():
        cancelled.set()

    def work():
        with coord.run(key, cancel=cancel):
            started.set()
            cancelled.wait(2)
            time.sleep(0.05)  # close_turn / cleanup 窗口
            cleaned.set()

    t = threading.Thread(target=work)
    t.start()
    assert started.wait(2)
    assert coord.interrupt(key, timeout=3) is True
    assert cancelled.is_set()
    assert cleaned.is_set(), "interrupt 必须等待 cleanup 完成"
    t.join(5)
    assert coord.interrupt(key, timeout=0.1) is False, "空闲时 interrupt=False"
    print("✅ TurnCoordinator：interrupt 取消并等待 cleanup")


def test_parallel_sessions_allowed():
    """OUT-000248 S6：不同 session 可并行。"""
    from deeparche.orch.runtime import TurnCoordinator

    coord = TurnCoordinator()
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def work(key):
        try:
            with coord.run(key):
                barrier.wait(timeout=2)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=work, args=(("work", "a"),))
    t2 = threading.Thread(target=work, args=(("work", "b"),))
    t1.start()
    t2.start()
    t1.join(5)
    t2.join(5)
    assert not errors, errors
    print("✅ TurnCoordinator：不同 session 并行（barrier 同时到达）")


if __name__ == "__main__":
    tests = [
        test_queue_unit_semantics,
        test_pending_manage_and_start_audit,
        test_user_text_enqueue_ts_contract,
        test_atomic_claim_head_and_process_item,
        test_pending_page_bounded_keyset,
        test_depth_limit_reject,
        test_two_sources_alternating_fifo,
        test_concurrent_two_writers,
        test_queue_wait_monotonic_contract,
        test_runtime_integration_with_queue,
        test_queue_wait_reaches_turn_timing,
        test_same_session_does_not_overlap_turns,
        test_interrupt_waits_cleanup,
        test_parallel_sessions_allowed,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nInputQueue 测试: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"\nInputQueue 测试全部通过 ✅（{len(tests)} 项）")
