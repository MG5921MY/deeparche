"""T1 完整展示单元（PLAN-000458 / DEC-000143）。

锁定：
- 语义字段（text/tool_result/tool_arguments/compaction.summary）完整；
  超过 DISPLAY_FIELD_MAX_BYTES 也不裁切，不附加 truncated 标记；
- media_base64/data URL 不内联，part 上返回 media_ref（event.detail）；
- reset/revert/branch 边界、leading control、control-only 的完整 unit
  分组由生产单源 `split_display_units` 提供；
- 展示页读取以 unit 起点为边界，不拆 tool 批次与 notice/compaction。

运行：python tests/test_display_unit_integrity.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    KIND_BRANCH, KIND_RESET, KIND_REVERT, ContextManager)
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.transcript import (  # noqa: E402
    ROLE_ASSISTANT, ROLE_CONTROL, ROLE_TOOL, ROLE_USER, TranscriptRecord)
from deeparche.product.orch.transcript_view import (  # noqa: E402
    DISPLAY_FIELD_MAX_BYTES, MEDIA_REF_RETRIEVAL, DisplayUnit,
    display_record, split_display_units, TranscriptWindow)

_MEDIA_REF_FIELDS = frozenset({
    "event_id", "part_index", "kind", "media_type", "mime_type",
    "retrieval"})


def _record(event_id: str, kind: str, role: str, payload: dict | None = None,
            *, visible: bool = True) -> TranscriptRecord:
    return TranscriptRecord(
        event_id=event_id, ts="2026-12-17T00:00:00Z", kind=kind, role=role,
        payload=payload or {}, visible=visible)


def _user(event_id: str, text: str = "u") -> TranscriptRecord:
    return _record(event_id, "turn", ROLE_USER, {
        "turn": {"role": "user", "parts": [{"type": "text", "text": text}]}})


def _assistant(event_id: str, text: str = "a") -> TranscriptRecord:
    return _record(event_id, "turn", ROLE_ASSISTANT, {
        "turn": {"role": "assistant", "parts": [{"type": "text", "text": text}]}})


def _tool_call(event_id: str, call_id: str = "tc1") -> TranscriptRecord:
    return _record(event_id, "turn", ROLE_ASSISTANT, {
        "turn": {"role": "assistant", "parts": [{
            "type": "tool_call", "tool_call_id": call_id,
            "tool_name": "echo", "tool_arguments": {"x": 1}}]}})


def _tool_result(event_id: str, call_id: str = "tc1") -> TranscriptRecord:
    return _record(event_id, "turn", ROLE_TOOL, {
        "turn": {"role": "tool", "parts": [{
            "type": "tool_result", "tool_call_id": call_id,
            "tool_name": "echo", "tool_result": "r"}]}})


def _notice(event_id: str) -> TranscriptRecord:
    return _record(event_id, "notice", ROLE_USER, {
        "text": "notice", "notice_kind": "system"})


def _compaction(event_id: str) -> TranscriptRecord:
    return _record(event_id, "compaction", ROLE_USER, {
        "turn": {"role": "user", "kind": "compaction",
                 "parts": [{"type": "text", "text": "summary"}]},
        "compaction": {"index": 1, "source": "model", "summary": "summary"}})


def _control(event_id: str, kind: str) -> TranscriptRecord:
    return _record(event_id, kind, ROLE_CONTROL, {"kind": kind})


def _ids(unit: DisplayUnit) -> list[str]:
    return [record.event_id for record in unit.records]


def test_complete_fields_above_safety_threshold() -> None:
    """超过 4 MiB 的语义字段仍完整返回；不裁切/不附加标记。"""
    huge = "X" * (DISPLAY_FIELD_MAX_BYTES + 1)
    over_old_limit = "中" * ((DISPLAY_FIELD_MAX_BYTES // 4) + 1)
    args = {
        "path": "src/small.py",
        "content": over_old_limit,
        "nested": [{"patch": over_old_limit}],
        "count": 7,
        "flag": True,
    }
    payload = {
        "turn": {
            "role": "assistant",
            "parts": [
                {"type": "text", "text": huge},
                {"type": "reasoning", "text": over_old_limit},
                {"type": "tool_call", "tool_call_id": "c1",
                 "tool_name": "fake_write", "tool_arguments": args},
                {"type": "tool_result", "tool_call_id": "c1",
                 "tool_name": "fake_write", "tool_result": over_old_limit},
            ],
        },
        "compaction": {"index": 1, "source": "model",
                       "summary": over_old_limit},
    }
    record = _record("e-huge", "turn", ROLE_ASSISTANT, payload)
    out = display_record(record)
    assert "truncated" not in out and "truncated_fields" not in out
    parts = out["payload"]["turn"]["parts"]
    assert parts[0]["text"] == huge
    assert parts[1]["text"] == over_old_limit
    assert parts[2]["tool_arguments"] == args
    assert parts[3]["tool_result"] == over_old_limit
    assert out["payload"]["compaction"]["summary"] == over_old_limit
    # 可完整 JSON 往返（没有半截字符串/结构）。
    assert json.loads(json.dumps(out, ensure_ascii=False)) == out
    print("✅ 完整字段：超过 4 MiB 仍完整，无 truncated 标记")


def test_media_base64_and_data_url_refs() -> None:
    """media_base64/data URL 不内联；http(s) media_url 保留；引用可检索。"""
    base64_body = "M" * (64 * 1024)
    data_url = "data:image/png;base64,QUJD"
    payload = {
        "turn": {
            "role": "assistant",
            "parts": [
                {"type": "media", "media_base64": base64_body,
                 "media_path": "/tmp/a.png", "mime_type": "image/png"},
                {"type": "media", "media_url": data_url,
                 "mime_type": "image/jpeg"},
                {"type": "media", "media_url": "https://example/x.png",
                 "mime_type": "image/png"},
                {"type": "media", "media_base64": base64_body,
                 "media_url": "https://example/y.png",
                 "mime_type": "video/mp4"},
            ],
        }}
    out = display_record(_record("e-media", "turn", ROLE_ASSISTANT, payload))
    parts = out["payload"]["turn"]["parts"]
    first = parts[0]
    assert "media_base64" not in first and "media_url" not in first
    assert first["media_path"] == "/tmp/a.png"
    assert set(first["media_ref"]) == _MEDIA_REF_FIELDS
    assert first["media_ref"] == {
        "event_id": "e-media", "part_index": 0, "kind": "media",
        "media_type": "image", "mime_type": "image/png",
        "retrieval": MEDIA_REF_RETRIEVAL,
    }
    second = parts[1]
    assert "media_url" not in second
    assert second["media_ref"]["part_index"] == 1
    assert second["media_ref"]["media_type"] == "image"
    assert second["media_ref"]["mime_type"] == "image/jpeg"
    third = parts[2]
    assert third["media_url"] == "https://example/x.png"
    assert "media_ref" not in third
    fourth = parts[3]
    assert "media_base64" not in fourth
    assert fourth["media_url"] == "https://example/y.png"
    assert fourth["media_ref"]["media_type"] == "video"
    encoded = json.dumps(out, ensure_ascii=False)
    assert base64_body not in encoded
    assert data_url not in encoded
    print("✅ media_ref：base64/data URL 不内联；event.detail 检索")


def test_unit_grouping_boundaries_leading_control_only() -> None:
    """生产单源分组：user 起点/可见性边界/leading/control-only/tool 批次。"""
    records = [
        _notice("n0"),
        _user("u1"), _assistant("a1"), _tool_call("call1"),
        _notice("n1"), _tool_result("res1"),
        _control("meta1", "sys_turn_meta"), _compaction("comp1"),
        _user("u2"), _assistant("a2"),
        _control("reset1", KIND_RESET),
        _user("u3"), _assistant("a3"),
    ]
    units = split_display_units(records)
    assert [_ids(unit) for unit in units] == [
        ["n0", "u1", "a1", "call1", "n1", "res1", "meta1", "comp1"],
        ["u2", "a2"],
        ["reset1", "u3", "a3"],
    ]
    assert units[0].start_event_id == "n0"
    assert units[0].end_event_id == "comp1"
    assert units[1].start_event_id == "u2"
    assert "call1" in _ids(units[0]) and "res1" in _ids(units[0])
    assert "n1" in _ids(units[0]) and "comp1" in _ids(units[0])

    revert_units = split_display_units([
        _user("r1"), _control("revert1", KIND_REVERT), _user("r2"),
        _control("branch1", KIND_BRANCH), _user("r3")])
    assert [_ids(unit) for unit in revert_units] == [
        ["r1"], ["revert1", "r2"], ["branch1", "r3"]]

    control_only = split_display_units([
        _notice("c0"), _control("cmd0", "sys_command"),
        _compaction("comp0")])
    assert len(control_only) == 1
    assert _ids(control_only[0]) == ["c0", "cmd0", "comp0"]

    invisible = split_display_units([
        _user("v1"), _assistant("v2"),
        _record("v3", "turn", ROLE_USER, visible=False),
        _record("v4", "turn", ROLE_ASSISTANT, visible=False),
        _user("v5")])
    assert [_ids(unit) for unit in invisible] == [["v1", "v2"], ["v5"]]
    print("✅ unit 分组：user 起点/可见性边界/leading/control-only/tool 批次")


def test_display_pages_start_at_unit_boundary() -> None:
    """展示页读取：不拆 tool 批次；notice/compaction 不切页。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = ContextManager("SYS")
        journal = EventJournal(root, "s-page")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        leading = ctx.inject("leading-notice")
        u1 = ctx.add_user("u1").event_id
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a1")]))
        u2 = ctx.add_user("u2").event_id
        call = ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="tc-page", tool_name="echo",
            tool_arguments={"x": 1})]))
        ctx.inject("mid-notice")  # 工具批次未闭合：排队
        ctx.add_tool_result("tc-page", "echo", "r-page")  # 批次闭合即落 notice
        mid_notice = ctx.events[-1].event_id
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a2")]))
        comp = ctx.apply_compaction({
            "summary": "SUM", "source": "model", "index": 1,
            "tail_start_id": u2, "pinned_ids": [], "prefix_ids": []})
        ctx.flush_event_journal()
        journal.close()

        window = TranscriptWindow(
            EventJournal(root, "s-page", read_only=True),
            page_events=1, max_cached_pages=2, page_max_bytes=1)
        tail = window.tail()
        tail_ids = {record.event_id for record in tail.records}
        assert tail.records, "尾页为空"
        assert tail.records[0].event_id == u2, tail.records[0].event_id
        assert call.event_id in tail_ids
        assert mid_notice in tail_ids, "notice 被切出 unit"
        assert comp in tail_ids, "compaction 被切出 unit"
        for record in tail.to_dict()["records"]:
            assert "truncated" not in record
            assert "truncated_fields" not in record

        older = window.before(tail.before_cursor)
        assert older is not None and older.records
        older_ids = {record.event_id for record in older.records}
        assert older.records[0].event_id == leading, older.records[0].event_id
        assert u1 in older_ids and call.event_id not in older_ids
        assert older.before_cursor is None and older.has_more is False

        first_forward = window.after(0, 1)
        assert first_forward is not None and first_forward.records
        first_ids = {record.event_id for record in first_forward.records}
        assert first_forward.records[0].event_id == leading
        assert u1 in first_ids
        assert u2 not in first_ids, "leading unit 被切到下一页"

        newer = window.after(older.end_seq, 1)
        assert newer is not None and newer.records
        new_ids = {record.event_id for record in newer.records}
        assert newer.records[0].event_id == u2
        assert mid_notice in new_ids and comp in new_ids and call.event_id in new_ids
        print("✅ 展示页边界：unit 起点；tool/notice/compaction 不拆页")


def main() -> int:
    setup_stdout()
    tests = [
        test_complete_fields_above_safety_threshold,
        test_media_base64_and_data_url_refs,
        test_unit_grouping_boundaries_leading_control_only,
        test_display_pages_start_at_unit_boundary,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__}: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n完整展示单元: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n完整展示单元全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
