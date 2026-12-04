"""阶段 A/B：EventJournal 强杀 + 半行恢复（真实子进程 kill）。

运行：python tests/test_event_journal_recovery.py
"""

import subprocess
import sys
import tempfile
import time
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402
from deeparche.orch.event_journal import (  # noqa: E402
    EventJournal, EventLogCorrupt, events_path, load_events, repair_dangling)
from deeparche.orch.session import FileSessionStore  # noqa: E402

CHILD = '''\
import sys, time
from pathlib import Path
from deeparche.core.context import ContextManager
from deeparche.core.types import Part, Turn
from deeparche.orch.event_journal import EventJournal
root=Path(sys.argv[1]); sid=sys.argv[2]; mode=sys.argv[3]; marker=Path(sys.argv[4])
ctx=ContextManager("SYS"); ctx.ensure_epoch("SYS", [])
j=EventJournal(root, sid); ctx.attach_event_journal(j)
ctx.add_user("崩溃前用户输入")
if mode == "tool":
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="tc1", tool_name="shell"),
        Part(type="text", text="执行中")]))
elif mode == "finalize":
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="text", text="已完成")]))
marker.write_text("ready", encoding="utf-8")
time.sleep(60)
'''


def test_sigkill_recovery():
    for mode in ("user", "tool", "finalize"):
        root = Path(tempfile.mkdtemp(prefix=f"evt_{mode}_"))
        sid = f"crash_{mode}"
        marker = root / "ready"
        proc = subprocess.Popen([sys.executable, "-c", CHILD, str(root),
                                 sid, mode, str(marker)],
                                creationflags=NO_WINDOW_FLAGS)
        try:
            deadline = time.time() + 15
            while not marker.exists() and time.time() < deadline:
                time.sleep(0.02)
            assert marker.exists(), f"{mode}: child 未就绪"
            proc.kill()                 # Windows TerminateProcess / POSIX SIGKILL
            proc.wait(timeout=10)
            store = FileSessionStore(root)
            metas = store.list_sessions()
            loaded = store.recover_window(sid)
            events = loaded["events"] if loaded else []
            assert any(m.session_id == sid for m in metas), metas
            assert any(e["kind"] == "turn" for e in events), events
            if mode == "tool":
                assert any(e["kind"] == "sys_recovery" for e in events), events
                from deeparche.product.orch.transcript_view import (
                    messages_from_transcript)
                _msgs = messages_from_transcript(loaded["transcript"])
                assert any(m.get("role") == "tool"
                           and "interrupted" in (m.get("content") or "")
                           for m in _msgs), _msgs
        finally:
            if proc.poll() is None:
                proc.kill()
    print("✅ 强杀：user/tool/finalize 三个切点均可 /sessions resume 列表 + 重放")


def test_rotation_across_segments():
    """8MB 阈值可配置：小阈值触发轮转，跨段按序重放。"""
    root = Path(tempfile.mkdtemp(prefix="evt_rot_"))
    sid = "rot"
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    j = EventJournal(root, sid, max_bytes=300)
    ctx.attach_event_journal(j)
    for i in range(12):
        ctx.add_user(f"轮转消息 {i}")
    j.close()
    dir_path = root / sid
    archives = sorted(p.name for p in dir_path.glob("events.jsonl.*"))
    assert archives, archives
    events, half = load_events(root, sid)
    assert len(events) >= 13 and half == 0, (len(events), half)
    contents = [e["payload"]["turn"]["parts"][0].get("text")
                for e in events if e.get("kind") == "turn"]
    assert contents == [f"轮转消息 {i}" for i in range(12)], contents
    print(f"✅ 轮转：{len(archives)} 个归档段，跨段顺序重放 {len(events)} 事件")


def test_half_line_recovery():
    root = Path(tempfile.mkdtemp(prefix="evt_half_"))
    sid = "half"
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.add_user("完整前缀")
    j.flush()
    j.close()
    path = events_path(root, sid)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"event_id": "bad", "seq":')
    events, half = load_events(root, sid)
    assert len(events) >= 2 and half >= 1, (len(events), half)
    print("✅ 半行截断：保留完整前缀（half_lines 告警）")


def test_repair_accepts_iterable():
    """Phase 1：repair_dangling 单遍接受生成器，返回新增事件。"""
    import json
    root = Path(tempfile.mkdtemp(prefix="evt_repair_iter_"))
    path = events_path(root, "s")
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [{
        "event_id": "e1", "seq": 1, "kind": "turn", "ts": "t",
        "payload": {"turn": {"role": "assistant", "parts": [{
            "type": "tool_call", "tool_call_id": "tc1",
            "tool_name": "shell", "tool_arguments": {}}]}}}]
    path.write_text("".join(json.dumps(e) + "\n" for e in events),
                    encoding="utf-8")
    extra = repair_dangling(iter(events), path)
    assert len(extra) == 1 and extra[0]["kind"] == "sys_recovery", extra
    loaded, _ = load_events(root, "s")
    assert len(loaded) == 2 and loaded[-1]["kind"] == "sys_recovery", loaded
    print("✅ repair_dangling 接受 Iterable，单遍返回新增事件")


def test_sync_existing_normalizes_torn_tail():
    """P1-3：半行 + sync_existing + append 不融合/不丢；normalize 报告修复。"""
    import json
    from deeparche.core.context import ConversationEvent

    root = Path(tempfile.mkdtemp(prefix="evt_sync_torn_"))
    sid = "synctorn"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u1")
    j.flush()
    j.close()
    path = events_path(root, sid)
    prefix, torn = load_events(root, sid)
    assert torn == 0 and len(prefix) == 2, (len(prefix), torn)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"event_id": "torn", "seq": 3, "kind": "turn", '
                 '"payload": {"turn": {')

    # 直接 sync_existing（内部必须先 normalize，不能在 half-line 后 append）。
    j2 = EventJournal(root, sid)
    _e3 = {"event_id": "e3", "seq": 3, "kind": "turn", "ts": "t",
           "payload": {"turn": {"role": "user", "parts": [
               {"type": "text", "text": "u2"}]}}}
    j2.sync_existing(prefix + [_e3])
    _e4 = {"event_id": "e4", "seq": 4, "kind": "turn", "ts": "t",
           "payload": {"turn": {"role": "assistant", "parts": [
               {"type": "text", "text": "a2"}]}}}
    j2.append(ConversationEvent.from_dict(_e4), critical=True)
    j2.close()

    events, torn = load_events(root, sid)
    assert torn == 0, torn
    assert [e["seq"] for e in events] == [1, 2, 3, 4], events
    texts = [e["payload"]["turn"]["parts"][0]["text"]
             for e in events if e.get("kind") == "turn"]
    assert texts == ["u1", "u2", "a2"], texts
    assert all("torn" not in json.dumps(e) for e in events)

    # 再次制造半行，验证 normalize_torn_tail 的修复报告（显式维护入口）。
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"event_id": "torn2", "seq":')
    j3 = EventJournal(root, sid)
    report = j3.normalize_torn_tail()
    assert report["repaired"] is True, report
    assert report["bytes_added"] == 0, report
    assert report["bytes_removed"] > 0, report
    assert report["tail_lines_removed"] == 1, report
    assert report["reason"] == "missing_newline_truncated", report
    assert j3.latest_seq() == 4
    j3.close()
    print("✅ 半行 + sync_existing + append：normalize 先截断，不融合/不丢"
          "（normalize 报告真实字节/行）")


def test_complete_json_without_newline_preserved_on_sync_append():
    """P1-3：完整 JSON 缺末尾换行 -> 补换行保留；sync/append 后不融合。"""
    import json
    from deeparche.core.context import ConversationEvent

    root = Path(tempfile.mkdtemp(prefix="evt_complete_tail_"))
    sid = "completetail"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("tail-user")
    j.flush()
    j.close()

    path = events_path(root, sid)
    data = path.read_bytes()
    assert data.endswith(b"\n"), data[-80:]
    json.loads(data[:-1].decode("utf-8").splitlines()[-1])   # 末行本身完整
    path.write_bytes(data[:-1])                              # 只去掉终止换行
    prefix, torn = load_events(root, sid)
    assert torn == 0 and len(prefix) == 2, (len(prefix), torn)

    # sync_existing：必须先补换行保留事件，而不是截断完整末行。
    j2 = EventJournal(root, sid)
    j2.sync_existing(prefix)
    report = dict(j2.last_tail_repair)
    assert report["repaired"] is True, report
    assert report["reason"] == "missing_newline_complete", report
    assert report["bytes_added"] == 1, report
    assert report["bytes_removed"] == 0, report
    assert report["tail_lines_removed"] == 0, report

    _e3 = {"event_id": "e3", "seq": 3, "kind": "turn", "ts": "t",
           "payload": {"turn": {"role": "assistant", "parts": [
               {"type": "text", "text": "after-tail"}]}}}
    j2.append(ConversationEvent.from_dict(_e3), critical=True)
    j2.close()

    raw = path.read_bytes().decode("utf-8")
    assert raw.endswith("\n"), raw[-80:]
    for line in raw.splitlines():                # 每行独立事件，未与后续融合
        json.loads(line)
    events, torn = load_events(root, sid)
    assert torn == 0, torn
    assert [e["seq"] for e in events] == [1, 2, 3], events
    texts = [e["payload"]["turn"]["parts"][0]["text"]
             for e in events if e.get("kind") == "turn"]
    assert texts == ["tail-user", "after-tail"], texts
    print("✅ 完整 JSON 缺换行：normalize 补换行保留；sync/append 不融合不丢")


def test_repair_preserves_complete_json_tail():
    """P1-3：完整 JSON 末行缺换行 -> recover 保留该行并追加 recovery。"""
    import json
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import INDEX_NAME

    root = Path(tempfile.mkdtemp(prefix="evt_repair_complete_"))
    sid = "repaircomplete"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("执行中")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="shell",
        tool_arguments={})]))
    j.flush()
    j.close()

    path = events_path(root, sid)
    data = path.read_bytes()
    assert data.endswith(b"\n"), data[-80:]
    rec = json.loads(data[:-1].decode("utf-8").splitlines()[-1])
    assert rec.get("kind") == "turn", rec
    preserved_seq = int(rec["seq"])
    path.write_bytes(data[:-1])                  # 末行完整，仅缺终止换行

    st = FileSessionStore(root)
    loaded = st.recover_window(sid)
    assert loaded is not None
    events = loaded["events"]
    seqs = [int(e["seq"]) for e in events]
    assert preserved_seq in seqs, seqs           # 完整末行不被丢
    assert loaded["half_lines"] == 0, loaded["half_lines"]
    assert loaded["torn_repaired"] == 0, loaded.get("torn_repair")
    repair = loaded["torn_repair"]
    assert repair["repaired"] is True, repair
    assert repair["reason"] == "missing_newline_complete", repair
    assert repair["tail_lines_removed"] == 0, repair
    kinds = [e["kind"] for e in events]
    assert kinds.count("sys_recovery") == 1, kinds
    raw = path.read_bytes().decode("utf-8")
    assert raw.endswith("\n"), raw[-80:]
    for line in raw.splitlines():
        json.loads(line)
    idx = json.loads(
        events_path(root, sid).with_name(INDEX_NAME).read_text(encoding="utf-8"))
    assert idx["count"] == len(events), (idx["count"], len(events))
    print("✅ 完整 JSON 缺换行 + repair：末行保留，recovery 追加，index 同步")


def test_repair_two_recovery_events_after_torn_tail():
    """P1-3：torn tail + repair 生成 sys_tool_end/sys_recovery 两个事件均可读。"""
    import json
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import INDEX_NAME

    root = Path(tempfile.mkdtemp(prefix="evt_repair_two_"))
    sid = "repairtwo"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("执行中")
    ctx.append_control("sys_tool_start", {
        "call_uid": "c1", "tool_name": "shell"}, critical=True)
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="shell",
        tool_arguments={})]))
    j.flush()
    j.close()
    with open(events_path(root, sid), "a", encoding="utf-8") as fh:
        fh.write('{"event_id": "torn", "seq":')

    st = FileSessionStore(root)
    loaded = st.recover_window(sid)
    events = loaded["events"]
    kinds = [e["kind"] for e in events]
    assert kinds.count("sys_tool_end") == 1, kinds
    assert kinds.count("sys_recovery") == 1, kinds
    assert loaded["half_lines"] == 0, loaded["half_lines"]
    assert loaded["torn_repaired"] == 1, loaded.get("torn_repair")
    idx = json.loads(
        events_path(root, sid).with_name(INDEX_NAME).read_text(encoding="utf-8"))
    assert idx["count"] == len(events), (idx["count"], len(events))

    # 恢复后继续 append 不得再触发中间坏行/融合。
    from deeparche.core.context import ConversationEvent
    j2 = EventJournal(root, sid)
    seq = max(int(e["seq"]) for e in events) + 1
    j2.append(ConversationEvent.from_dict({
        "event_id": f"e{seq}", "seq": seq, "kind": "turn", "ts": "t",
        "payload": {"turn": {"role": "assistant", "parts": [
            {"type": "text", "text": "after-repair"}]}}}), critical=True)
    j2.close()
    after, torn = load_events(root, sid)
    assert torn == 0 and len(after) == len(events) + 1, (len(after), torn)
    print("✅ torn tail + repair：sys_tool_end/sys_recovery 两事件均可读，"
          "后续 append 不损坏")


def test_load_window_reports_real_torn_tail():
    """P1-3：load_window 返回真实 half_lines（读路径不修）；recover 修复并报告。"""
    root = Path(tempfile.mkdtemp(prefix="evt_torn_state_"))
    sid = "tornstate"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("完整")
    j.flush()
    j.close()
    path = events_path(root, sid)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"event_id": "torn", "seq":')

    st = FileSessionStore(root)
    loaded = st.load_window(sid)
    assert loaded is not None and loaded["unbounded"] is True
    assert loaded["half_lines"] == 1, loaded["half_lines"]
    assert not path.read_bytes().endswith(b"\n"), "读路径不得写盘/修复 tail"

    recovered = st.recover_window(sid)
    assert recovered is not None
    assert recovered["torn_repaired"] == 1, recovered.get("torn_repair")
    assert recovered["half_lines"] == 0
    assert path.read_bytes().endswith(b"\n")
    print("✅ load_window half_lines 真实（读路径不写）；recover 修复并报告")


def test_middle_bad_line_fail_visible():
    """C：当前段中间坏行 ⇒ EventLogCorrupt；list -1；recover_window 拒绝修复。"""
    import json as _json
    root = Path(tempfile.mkdtemp(prefix="evt_mid_")) / "sessions"
    sid = "mid"
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.add_user("一")
    ctx.add_user("二")
    j.close()
    path = events_path(root, sid)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 3, lines
    lines.insert(1, "{not-json")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        load_events(root, sid)
    except EventLogCorrupt as exc:
        assert exc.events, "损坏异常应携带已解析前缀供审计"
    else:
        raise AssertionError("中间坏行被静默跳过")
    st = FileSessionStore(sessions_dir=root)
    meta = [m for m in st.list_sessions() if m.session_id == sid][0]
    assert meta.message_count == -1 and meta.count_is_estimate, meta
    try:
        st.recover_window(sid)
    except RuntimeError as exc:
        assert "拒绝自动修复" in str(exc), exc
    else:
        raise AssertionError("recover_window 不得自动修复中间损坏")
    print("✅ 中间坏行：fail-visible（不投影 / list -1 / recover_window 拒绝）")


def test_archive_bad_line_fail_visible():
    """C：归档段任何坏行 ⇒ corrupt（torn 只限当前段末行）。"""
    root = Path(tempfile.mkdtemp(prefix="evt_arch_")) / "sessions"
    sid = "arch"
    ctx = ContextManager("SYS")
    ctx.ensure_epoch("SYS", [])
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.add_user("ok")
    j.close()
    (root / sid / "events.jsonl.1").write_text('{"bad":', encoding="utf-8")
    try:
        load_events(root, sid)
    except EventLogCorrupt:
        print("✅ 归档段坏行：fail-visible（不当作 torn tail）")
    else:
        raise AssertionError("归档段坏行被静默跳过")


def test_journal_restart_after_turn_end():
    """OUT-000254：sys_turn_end 落盘后重启，事件重放可 build。"""
    from deeparche.core.types import Part, Turn

    root = Path(tempfile.mkdtemp(prefix="journal_turnend_"))
    sid = "turnend"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    ctx.begin_turn("t1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    ctx.add_tool_result("c1", "t", "ok")
    ctx.close_turn("completed", status="completed", turn_id="t1")
    j.close()

    events, _ = load_events(root, sid)
    assert any(e.get("kind") == "sys_turn_end" for e in events)
    new = ContextManager.from_events("SYS", events)
    assert new.recover_interrupted_turn() == []
    assert [t.role for t in new.turns] == ["user", "assistant", "tool"]
    new.build_request()
    print("✅ journal：sys_turn_end 后重启 replay 合法")


def test_journal_truncated_last_line_recovery():
    """OUT-000254：截断最后一行（半批）→ restart recover build 合法。"""
    from deeparche.core.types import Part, Turn

    root = Path(tempfile.mkdtemp(prefix="journal_trunc_"))
    sid = "trunc"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("u")
    ctx.begin_turn("t1")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="c1", tool_name="t",
        tool_arguments={})]))
    j.close()
    path = events_path(root, sid)
    data = path.read_bytes()
    # 截断最后一行（assistant turn 的半行）
    lines = data.splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-1]) + lines[-1][:max(1, len(lines[-1]) // 2)])
    events, torn = load_events(root, sid)
    assert torn >= 1, torn
    new = ContextManager.from_events("SYS", events)
    new.recover_interrupted_turn()
    new.build_request()
    assert not any(p.type == "tool_result" and not p.tool_call_id
                   for t in new.turns for p in t.parts)
    print("✅ journal：截断半行 → recover/build 合法（无孤儿）")


def test_journal_append_many_partial_failure():
    """OUT-000254：append_many 半写失败 → 内存不提交；重启 recovery 合法。"""
    import json
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import EventJournalError

    root = Path(tempfile.mkdtemp(prefix="journal_partial_"))
    sid = "partial"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])

    class _Broken:
        def append_many(self, events, *, critical=None):
            # 模拟只写入批内第一条就崩溃
            with open(events_path(root, sid), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(events[0].to_dict(),
                                    ensure_ascii=False) + "\n")
                fh.flush()
            raise EventJournalError("simulated crash mid-batch")

    original = ctx._writer._journal
    ctx._writer._journal = _Broken()
    try:
        ctx._append_turns_atomic([
            Turn(role="assistant", parts=[Part(
                type="tool_call", tool_call_id="c1", tool_name="t",
                tool_arguments={})]),
            Turn(role="tool", parts=[Part(
                type="tool_result", tool_call_id="c1", tool_name="t",
                tool_result="ok")]),
        ])
    except EventJournalError:
        pass
    else:
        raise AssertionError("半写必须失败可见")
    finally:
        ctx._writer._journal = original
    assert ctx.turns == [], "journal 失败不得提交内存事件"
    j.close()
    events, _ = load_events(root, sid)
    new = ContextManager.from_events("SYS", events)
    new.recover_interrupted_turn()
    new.build_request()
    print("✅ journal：append_many 半写失败不提交内存；重启可恢复")


def test_repair_syncs_index_and_pages():
    """recover_window 追加 recovery 后 index 同步；随后 page/get 立即可用。"""
    import json
    from deeparche.core.types import Part, Turn
    from deeparche.orch.event_journal import INDEX_NAME

    root = Path(tempfile.mkdtemp(prefix="evt_repair_idx_"))
    sid = "repairidx"
    ctx = ContextManager("SYS")
    j = EventJournal(root, sid)
    ctx.attach_event_journal(j)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("执行中")
    ctx.add_assistant(Turn(role="assistant", parts=[Part(
        type="tool_call", tool_call_id="tc1", tool_name="shell",
        tool_arguments={})]))
    j.close()
    ip = events_path(root, sid).with_name(INDEX_NAME)
    assert ip.is_file(), "会话写入后应已有 index"

    st = FileSessionStore(root)
    loaded = st.recover_window(sid)
    events = loaded["events"]
    assert any(e["kind"] == "sys_recovery" for e in events), events
    idx = json.loads(ip.read_text(encoding="utf-8"))
    assert idx["count"] == len(events), (idx["count"], len(events))

    j2 = EventJournal(root, sid)
    page = j2.page_after(0, 100)
    seqs = [e["seq"] for e in page.events]
    assert seqs == list(range(1, len(events) + 1)), seqs
    assert page.events[-1]["kind"] == "sys_recovery", page.events[-1]
    tail = j2.page_before(seqs[-1] + 1, 2)
    assert [e["seq"] for e in tail.events] == seqs[-2:], tail
    rec = page.events[-1]
    assert j2.get_event(rec["event_id"])["seq"] == seqs[-1]
    j2.close()
    print("✅ repair 后 index 同步；page_before/page_after/get_event 可用")


def test_recover_without_index_then_pages():
    """旧会话/缺 index：recover_window 先建 index、repair 后再同步，page 可用。"""
    import json
    root = Path(tempfile.mkdtemp(prefix="evt_repair_noidx_"))
    sid = "noidx"
    path = events_path(root, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [{
        "event_id": "e1", "seq": 1, "kind": "turn", "ts": "t",
        "payload": {"turn": {"role": "assistant", "parts": [{
            "type": "tool_call", "tool_call_id": "tc1",
            "tool_name": "shell", "tool_arguments": {}}]}}}]
    path.write_text("".join(json.dumps(e) + "\n" for e in events),
                    encoding="utf-8")
    st = FileSessionStore(root)
    loaded = st.recover_window(sid)
    assert loaded is not None
    assert any(e["kind"] == "sys_recovery" for e in loaded["events"])
    j = EventJournal(root, sid)
    got = [e["seq"] for e in j.page_after(0, 10).events]
    assert got == [1, 2], got
    assert j.page_before(3, 2).events[-1]["kind"] == "sys_recovery"
    j.close()
    print("✅ 缺 index + recover_window：自动建 index、repair 同步、page 可用")


if __name__ == "__main__":
    setup_stdout()
    tests = [test_sigkill_recovery, test_rotation_across_segments,
             test_half_line_recovery, test_repair_accepts_iterable,
             test_sync_existing_normalizes_torn_tail,
             test_complete_json_without_newline_preserved_on_sync_append,
             test_repair_preserves_complete_json_tail,
             test_repair_two_recovery_events_after_torn_tail,
             test_load_window_reports_real_torn_tail,
             test_repair_syncs_index_and_pages,
             test_recover_without_index_then_pages,
             test_middle_bad_line_fail_visible,
             test_archive_bad_line_fail_visible,
             test_journal_restart_after_turn_end,
             test_journal_truncated_last_line_recovery,
             test_journal_append_many_partial_failure]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__}: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nEventJournal 恢复测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\nEventJournal 恢复测试全部通过 ✅（{len(tests)} 项）")
