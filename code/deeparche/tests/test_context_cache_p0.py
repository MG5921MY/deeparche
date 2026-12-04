"""P0 上下文缓存守卫（C0–C4 / R2–R6；2026-10-21）。

日常回归（三档）：
- 默认跑 `red_cases.py`（A/B/C/D）+ `coverage_cases.py`（生成器边界，秒级）；
- **默认压力守卫 50 轮**（`stress_300.py --turns 50`，约 0.5s——随并行闸门调度）；
- `DACH_SLOW_CACHE=1` ⇒ **200 轮**长尾状态累积；
- 3000 轮 soak 仅手动：`python code/deeparche/tests/conditional/stress_300.py --turns 3000`。
- 本地单测覆盖 typed prune/compaction/revert、notice 批次、并发写、
  resume 缺事件报错、clear=ResetEvent。

红牌/生成器/压测脚本位于包内 `code/deeparche/tests/support/cache_p0/` 与
`code/deeparche/tests/conditional/`（不进发行包）；本文件只负责
把它接入日常闸门。耗时长的 300 轮由环境变量显式开启，避免保守主义。
"""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path

from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # noqa: F401 —— 钉扎 scratch
from deeparche.core.context import ContextManager
from types import SimpleNamespace
from deeparche.core.environment import NO_WINDOW_FLAGS
from deeparche.core.types import Part, Turn, Usage


def _run(script: Path) -> None:
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as exc:
        assert exc.code in (None, 0), f"{script.name} 失败：exit={exc.code}"


def test_context_cache_p0_red_cases():
    _run(Path(__file__).parent / "support" / "cache_p0" / "red_cases.py")


def test_context_cache_p0_generator_coverage():
    """生成器覆盖度（日常秒级）：大结果 prune / 并发 Notice / 极端字符+多模态 / 取消 partial。"""
    _run(Path(__file__).parent / "support" / "cache_p0" / "coverage_cases.py")


def test_context_cache_p0_stress_guard():
    """日常 50 轮 / DACH_SLOW_CACHE=1 ⇒ 200 轮；3000 轮仅手动 soak。"""
    slow = os.environ.get("DACH_SLOW_CACHE") == "1"
    turns = 200 if slow else 50
    root = Path(__file__).resolve().parents[3]
    script = Path(__file__).parent / "conditional" / "stress_300.py"
    report = Path(scratch_path("cache_guard_")) / f"guard_{turns}.json"
    cmd = [sys.executable, str(script), "--turns", str(turns),
           "--progress-every", str(turns), "--report", str(report)]
    proc = subprocess.run(cmd, cwd=str(root), text=True,
                          capture_output=True, timeout=120,
                          creationflags=NO_WINDOW_FLAGS)
    assert proc.returncode == 0, (
        f"cache stress guard 失败（turns={turns}, rc={proc.returncode}）\n"
        f"{(proc.stdout or '')[-800:]}\n{(proc.stderr or '')[-800:]}")
    print(f"✅ cache stress guard {turns} 轮（report={report.name}）")


def test_context_cache_p0_unbounded_soak_diagnostic():
    """无压缩长跑只诊断（gate=False）；短轮次接入日常闸门。"""
    import json

    root = Path(__file__).resolve().parents[3]
    script = Path(__file__).parent / "conditional" / "soak_unbounded.py"
    report = Path(scratch_path("unbounded_")) / "soak_unbounded.json"
    cmd = [sys.executable, str(script), "--turns", "40",
           "--progress-every", "40", "--report", str(report)]
    proc = subprocess.run(cmd, cwd=str(root), text=True,
                          capture_output=True, timeout=60,
                          creationflags=NO_WINDOW_FLAGS)
    assert proc.returncode == 0, (
        f"unbounded soak 诊断失败\n{(proc.stdout or '')[-800:]}\n"
        f"{(proc.stderr or '')[-800:]}")
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["gate"] is False, data
    assert data["events"] > 0 and data["context_turns"] > 0, data
    assert data["rss_peak_mb"] >= 0, data
    print(f"✅ unbounded soak 诊断（40 轮，gate=False，"
          f"events={data['events']}）")


def test_r0_usage_and_text_are_not_shadow_turns():
    """R0：usage/文本修订不得写回投影 Turn；修订必须是 append-only 事件。"""
    c = ContextManager("SYS")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="raw")]))
    c.build_messages()
    before = len(c.events)
    c.set_last_usage(Usage(input_tokens=10, output_tokens=2))
    assert len(c.events) == before, "usage 不得写入 EventLog"
    assert c.latest_usage() is not None, "usage 元数据应可由 UsageLedger 读取"
    c.set_assistant_text("clean")
    assert c.build_messages()[-1]["content"] == "clean"
    assert c.events[0].payload["turn"]["parts"][0]["text"] == "raw", \
        "旧 assistant payload 不得被改写"


def test_empty_assistant_serializes_content_empty_string():
    """空 assistant（无 tool_calls）序列化为 content:""，不得压成 null。"""
    c = ContextManager("SYS")
    c.add_user("hi")
    c.add_assistant(Turn(role="assistant", parts=[]))
    msg = c.build_messages(mark_sent=False)[-1]
    assert msg == {"role": "assistant", "content": ""}, msg


def test_tool_calls_only_assistant_serializes_content_null():
    """仅 tool_calls 的 assistant 保持标准形状 content:null。"""
    c = ContextManager("SYS")
    c.add_user("hi")
    c.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="call_1", tool_name="do",
             tool_arguments={"x": 1})]))
    c.add_tool_result("call_1", "do", "ok")
    msgs = c.build_messages(mark_sent=False)
    msg = next(m for m in msgs if m["role"] == "assistant")
    assert msg["content"] is None, msg
    assert msg["tool_calls"][0]["id"] == "call_1", msg


def test_reasoning_only_assistant_serializes_content_empty_string():
    """reasoning-only assistant：content:"" 且保留 reasoning_content。"""
    c = ContextManager("SYS")
    c.add_user("hi")
    c.add_assistant(Turn(role="assistant", parts=[
        Part(type="reasoning", text="think")]))
    msg = c.build_messages(mark_sent=False)[-1]
    assert msg == {"role": "assistant", "content": "",
                   "reasoning_content": "think"}, msg


def test_r0_event_payload_is_deep_immutable():
    """R0：事件 payload 深冻结，外部不可改写 log。"""
    c = ContextManager("SYS")
    c.add_user("u1")
    ev = c.events[0]
    try:
        ev.payload["turn"]["role"] = "assistant"
    except TypeError:
        pass
    else:
        raise AssertionError("事件 payload 仍可写")
    from deeparche.core.context import SystemPromptSpec
    c.apply_system_spec(SystemPromptSpec.from_sections({"identity": "SYS2"}))
    assert c.events[0].payload["turn"]["role"] == "user"


def test_r0_notice_after_parallel_tool_batch():
    """R0：多个 tool_calls 中途 inject 不得插入批次；投影放到批次后。"""
    c = ContextManager("SYS")
    c.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="t", tool_arguments={}),
        Part(type="tool_call", tool_call_id="c2", tool_name="t", tool_arguments={}),
    ]))
    c.add_tool_result("c1", "t", "r1")
    c.inject("NOTICE")
    c.add_tool_result("c2", "t", "r2")
    msgs = c.build_messages(mark_sent=False)
    assert [m["role"] for m in msgs] == ["system", "assistant", "tool", "tool", "user"]
    assert "NOTICE" in (msgs[-1]["content"] or "")

def test_r2_typed_events_no_view_snapshot():
    """R2：compaction/revert 都是 typed 事件；绝不产生 view_snapshot。"""
    c = ContextManager("SYS")
    c.add_user("old")
    c.add_tool_result("c1", "t", "X" * 100)

    c.add_user("recent")
    recent_id = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="recent-a")]))
    c.apply_compaction({"summary": "sum", "source": "model",
                        "tail_start_id": recent_id, "pinned_ids": [],
                        "prefix_ids": [], "index": 1})
    kinds = [e.kind for e in c.events]
    assert "view_snapshot" not in kinds
    texts = [x.text or "" for x in c.turns]
    assert texts[0] == "sum" and "recent" in texts[1]

    # revert 分支：目标之前的视图 + 新追加内容
    c.add_user("after")
    c.apply_revert(recent_id)
    assert all("after" not in (x.text or "") for x in c.turns)
    c.add_user("branch")
    assert any("branch" in (x.text or "") for x in c.turns)


def test_r4_notice_never_inside_tool_batch():
    """R4：notice 只在最后一条 tool 响应之后 append/投影。"""
    c = ContextManager("SYS")
    c.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="t", tool_arguments={}),
        Part(type="tool_call", tool_call_id="c2", tool_name="t", tool_arguments={}),
    ]))
    c.add_tool_result("c1", "t", "r1")
    c.inject("NOTICE")
    assert "NOTICE" not in [x.text for x in c.turns], "批次未闭合不得投影 notice"
    assert "sys_notice" not in [e.kind for e in c.events], "批次未闭合不得 append notice"
    c.add_tool_result("c2", "t", "r2")
    assert [e.kind for e in c.events].count("sys_notice") == 1
    msgs = c.build_messages(mark_sent=False)
    assert [m["role"] for m in msgs] == ["system", "assistant", "tool", "tool", "user"]
    assert "NOTICE" in (msgs[-1]["content"] or "")


def test_r4_timeline_writer_serial_concurrency():
    """R4：TimelineWriter 串行写入——并发 append 无重复 seq/事件丢失。"""
    import threading
    c = ContextManager("SYS")

    def worker(i: int) -> None:
        c.add_user(f"u{i}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    seqs = [e.seq for e in c.events]
    assert len(seqs) == 24 and len(set(seqs)) == 24, seqs
    assert len(c.turns) == 24


def test_r5_resume_refuses_missing_events():
    """R5：非空会话缺 EventLog 时必须报错，禁止 messages_log 回退。"""
    from deeparche.orch.resume import rebuild_core
    loaded = {"system_prompt": "sys",
              "messages": [{"role": "user", "content": "hi"}],
              "checkpoint": {}}
    try:
        rebuild_core(loaded, loaded["messages"], 1, loop=None, tools=None)
    except ValueError as exc:
        assert "events.jsonl" in str(exc)
    else:
        raise AssertionError("缺事件时 resume 不得静默回退")


def test_r6_clear_is_reset_event_and_no_shadow():
    """R6：clear append ResetEvent（不换 log）；影子集合已删除。"""
    c = ContextManager("SYS")
    c.add_user("u1")
    before = len(c.events)
    c.clear()
    assert len(c.events) == before + 1
    assert c.events[-1].kind == "sys_reset"
    assert c.turns == []
    assert not hasattr(c, "_notice_persisted")
    assert not hasattr(c, "_last_view")




def _fake_session_ctx(context, messages_log):
    # P4 复核（选项 A）：事件感知 fake——save_index 记录 + 真实 FileSessionStore
    import tempfile
    from pathlib import Path

    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore

    store = FileSessionStore(
        sessions_dir=Path(tempfile.mkdtemp(prefix="cc_p0_")) / "sessions")
    _journal = EventJournal(store.sessions_dir, "sess-a")
    context.attach_event_journal(_journal)
    saved = {}

    class _Mgr:
        sessions_dir = store.sessions_dir

        def save_index(self, sid, **kw):
            saved["sid"] = sid
            saved["kw"] = kw
            from deeparche.tests.support.context_fixture import prompt_spec_dict
            kw.setdefault("system_spec",
                          prompt_spec_dict(str(kw.get("system_prompt") or "")))
            return store.save_index(sid, **kw)

        def load_window(self, sid):
            return store.load_window(sid)

        def recover_window(self, sid):
            return store.recover_window(sid)

        def list_sessions(self):
            return store.list_sessions()

        def set_name(self, sid, name):
            return store.set_name(sid, name)

        def reserve_sid(self, sid):
            return store.reserve_sid(sid)

    ctx = SimpleNamespace(
        context=context,
        messages_log=messages_log,
        current_session_id="sess-a",
        session=SimpleNamespace(system_message="SYS",
                                checkpoint={"baseline": ""}),
        session_mgr=_Mgr(),
        cost_tracker=None,
    )
    return ctx, saved


def test_p0_compact_event_survives_save_resume():
    """P0-1：/compact 的 typed 事件经 save_session 落盘，重启后不丢。"""
    from deeparche.product.orch.actions.base import save_session

    c = ContextManager("SYS")
    c.add_user("old")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="old-a")]))
    c.add_user("recent")
    recent_id = c.turns[-1].event_id
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="recent-a")]))
    c.apply_compaction({"summary": "sum", "source": "model",
                        "tail_start_id": recent_id, "pinned_ids": [],
                        "prefix_ids": [], "index": 1})
    msgs = [{"role": "user", "content": "old",
             "event_id": c.turns[1].event_id},
            {"role": "assistant", "content": "old-a"},
            {"role": "user", "content": "recent"},
            {"role": "assistant", "content": "recent-a"}]
    ctx, saved = _fake_session_ctx(c, msgs)
    save_session(ctx)
    cp = saved["kw"]["checkpoint"]
    _evs = [e.to_dict() for e in c.events]
    assert any(e["kind"] == "sys_compaction" for e in _evs), _evs
    assert not any(e["kind"] == "sys_context_window" for e in _evs), _evs
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.orch.resume import rebuild_core
    _loop = AgentLoop(llm=None, context=ContextManager("SYS"),
                      tools=ToolRegistry())
    resumed, _ = rebuild_core(
        {"system_prompt": "SYS", "messages": msgs, "events": _evs,
         "checkpoint": cp},
        msgs, len(msgs), loop=_loop, tools=ToolRegistry())
    texts = [x.text or "" for x in resumed.turns]
    assert texts[0] == "sum", texts
    assert any("recent" in x for x in texts), texts
    assert not any("old-a" in x for x in texts), texts
    # Phase 3a：resume 后模型窗口/字节与保存前一致；缓存保持窗口有界。
    import json
    _canon = lambda m: json.dumps(m, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":"))
    assert _canon(resumed.build_messages(mark_sent=False)) == _canon(
        c.build_messages(mark_sent=False))
    assert resumed.context_window is not None
    _window_ids = set(resumed.context_window.event_ids)
    assert set(resumed._usage) <= _window_ids
    assert resumed._sent_ids <= _window_ids
    assert resumed._delivered_ids <= _window_ids
    assert len(resumed._turns_cache or []) == len(resumed.turns)


def test_p1_revert_event_survives_save_resume():
    """P1-1：/revert 的 typed RevertEvent 经 save_session 落盘。"""
    from deeparche.product.orch.actions.base import save_session

    c = ContextManager("SYS")
    c.add_user("u1")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a1")]))
    c.add_user("u2")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a2")]))
    turns = c.turns
    msgs = [{"role": "user", "content": "u1", "event_id": turns[0].event_id},
            {"role": "assistant", "content": "a1", "event_id": turns[1].event_id},
            {"role": "user", "content": "u2", "event_id": turns[2].event_id},
            {"role": "assistant", "content": "a2", "event_id": turns[3].event_id}]
    c.apply_revert(turns[1].event_id)  # 保留 u1/a1
    ctx, saved = _fake_session_ctx(c, msgs)
    save_session(ctx)
    cp = saved["kw"]["checkpoint"]
    _evs = [e.to_dict() for e in c.events]
    assert any(e["kind"] == "sys_branch" for e in _evs), _evs
    resumed = ContextManager.from_events(
        "SYS", _evs, usage_ledger=cp.get("usage_ledger"))
    texts = [x.text or "" for x in resumed.turns]
    assert "u1" in texts and "a1" in texts and "u2" not in texts, texts


def test_p1_usage_ledger_survives_save_resume():
    """P1-4：UsageLedger 与 EventLog 同步持久化，重启可恢复。"""
    from deeparche.product.orch.actions.base import save_session
    from deeparche.core.types import Usage

    c = ContextManager("SYS")
    c.add_user("u")
    c.add_assistant(Turn(role="assistant", parts=[Part(type="text", text="a")]))
    c.set_last_usage(Usage(input_tokens=1234, output_tokens=56),
                     Usage(input_tokens=1234, output_tokens=56))
    ctx, saved = _fake_session_ctx(c, [])
    save_session(ctx)
    cp = saved["kw"]["checkpoint"]
    assert cp["usage_ledger"], cp
    resumed = ContextManager.from_events(
        "SYS", [e.to_dict() for e in c.events], usage_ledger=cp["usage_ledger"])
    assert resumed.latest_usage().input_tokens == 1234
    assert any(r.get("total") is not None
               for r in resumed.usage_records().values())


def test_r3_projection_registry_extension():
    """Phase 3：新事件类型只需注册处理器，无需改 _project_turns 中心分支。"""
    from deeparche.core.context import ContextManager, register_projection
    from deeparche.core.types import Part, Turn

    def _handle(state, ev, i):
        state.out.append(Turn(role="user",
                              parts=[Part(type="text", text="CUSTOM-EVENT")],
                              event_id=ev.event_id))

    register_projection("custom-event")(_handle)
    c = ContextManager("SYS")
    c._writer.append("custom-event", {"x": 1})
    assert any("CUSTOM-EVENT" in (t.text or "") for t in c.turns), c.turns
    print("✅ 投影注册表：新事件只注册即投影（中心零 if/elif 修改）")


def test_p0_windowed_load_no_full_events():
    """Phase 3b：windowed load 只读窗口+tail；from_window 字节与保存前一致。"""
    import json
    import tempfile
    from pathlib import Path

    import deeparche.orch.event_journal as journal_mod
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    store = FileSessionStore(
        Path(tempfile.mkdtemp(prefix="win_load_")) / "sessions")
    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, "win")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    user_ids: dict[str, str] = {}
    for i in range(6):
        ctx.add_user(f"u{i}")
        user_ids[f"u{i}"] = str(ctx.turns[-1].event_id)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"a{i}")]),
            usage=Usage(input_tokens=10 + i, output_tokens=1))
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": user_ids["u4"], "pinned_ids": [],
        "prefix_ids": [],
    })
    before = json.dumps(ctx.build_messages(mark_sent=False),
                        ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"))
    ledger = ctx.export_usage()
    ctx.flush_event_journal()
    journal.close()
    store.save_index("win", system_prompt="SYS",
                     system_spec=prompt_spec_dict("SYS"),
                     checkpoint={"usage_ledger": ledger},
                     cost_data={}, message_count=12, count_is_estimate=False)

    original = journal_mod.load_events

    def _boom(*args, **kwargs):
        raise AssertionError("windowed load 调用了 load_events")

    journal_mod.load_events = _boom
    try:
        loaded = store.load_window("win")
        recovered = store.recover_window("win")
    finally:
        journal_mod.load_events = original
    assert loaded is not None and recovered is not None
    assert loaded["windowed"] is True
    texts = []
    for ev in loaded["events"]:
        if ev.get("kind") != "turn":
            continue
        turn = (ev.get("payload") or {}).get("turn") or {}
        for part in turn.get("parts") or []:
            if part.get("type") == "text":
                texts.append(str(part.get("text") or ""))
    assert "u0" not in texts, "折叠历史不得进入窗口事件"
    resumed = ContextManager.from_window(
        "SYS", loaded["events"], loaded["context_window"],
        usage_ledger=ledger, archive=loaded["event_archive"])
    after = json.dumps(resumed.build_messages(mark_sent=False),
                       ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"))
    assert after == before, "windowed resume 模型字节漂移"
    assert resumed.context_window is not None
    print("✅ windowed load 不调用 load_events；from_window 字节一致")


def test_session_load_uses_last_epoch():
    """R4（0.45.8）：多 epoch 会话以**最后** epoch 为权威（SessionStore.load_window）。"""
    import tempfile
    from pathlib import Path

    from deeparche.core.context import ContextManager, SystemPromptSpec
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.session import FileSessionStore

    store = FileSessionStore(Path(tempfile.mkdtemp(prefix="last_epoch_"))
                             / "sessions")
    ctx = ContextManager(
        "A", spec=SystemPromptSpec.from_sections({"identity": "A"}))
    journal = EventJournal(store.sessions_dir, "s1")
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("A", [])
    ctx.flush_event_journal()
    # system 变化 → 第二 epoch（真实 transition 路径）
    ctx.apply_system_spec(SystemPromptSpec.from_sections({"identity": "B"}))
    ctx.flush_event_journal()
    journal.close()
    store.save_index("s1", system_prompt="A", message_count=0, count_is_estimate=False)
    loaded = store.load_window("s1")
    assert loaded is not None
    assert loaded["system_prompt"] == "B", loaded["system_prompt"][:80]
    print("✅ 多 epoch 会话：SessionStore.load_window 取最后 epoch 的 system")


def test_cache_epoch_ignores_ambient_recommended_tools():
    """缓存纪元守卫固定 recommended_tools，不随 PATH 工具探测变化。"""
    import shutil
    from unittest.mock import patch
    from deeparche.scripts.check_cache_epoch import compute_epoch

    baseline = compute_epoch()["system_norm_sha256"]
    real_which = shutil.which

    def fake_which(name):
        if name in {"rg", "fd", "jq", "git"}:
            return None
        return real_which(name)

    with patch("shutil.which", side_effect=fake_which):
        hidden = compute_epoch()["system_norm_sha256"]

    assert hidden == baseline, "缓存纪元不得随环境工具探测变化"


if __name__ == "__main__":
    setup_stdout()
    test_context_cache_p0_red_cases()
    test_context_cache_p0_generator_coverage()
    test_context_cache_p0_stress_guard()
    test_context_cache_p0_unbounded_soak_diagnostic()
    for _fn in (
        test_r0_usage_and_text_are_not_shadow_turns,
        test_empty_assistant_serializes_content_empty_string,
        test_tool_calls_only_assistant_serializes_content_null,
        test_reasoning_only_assistant_serializes_content_empty_string,
        test_r0_event_payload_is_deep_immutable,
        test_r0_notice_after_parallel_tool_batch,
        test_r2_typed_events_no_view_snapshot,
        test_r4_notice_never_inside_tool_batch,
        test_r4_timeline_writer_serial_concurrency,
        test_r5_resume_refuses_missing_events,
        test_r6_clear_is_reset_event_and_no_shadow,
        test_p0_compact_event_survives_save_resume,
        test_p1_revert_event_survives_save_resume,
        test_p1_usage_ledger_survives_save_resume,
        test_r3_projection_registry_extension,
        test_p0_windowed_load_no_full_events,
        test_session_load_uses_last_epoch,
        test_cache_epoch_ignores_ambient_recommended_tools,
    ):
        _fn()
        print(f"✅ {_fn.__name__}")
    print("P0 本地守卫全部通过 ✅")
