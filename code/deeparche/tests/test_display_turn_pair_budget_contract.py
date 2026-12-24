"""分页 v2 交互页契约（PLAN-000476 / PROP-000118 / DEC-000147）。

锁定：
- 完整展示单元边界（user 起点；reset/revert/branch 边界；leading control）；
- assistant/tool/control/turn_meta/notice/compaction 归属同一 unit，不拆；
- InteractionPage 的唯一页预算是 limit = InteractionUnit 数
  （默认 20，范围 1..100）；没有 max_bytes/8 MiB 页选择；
- 单 unit 无论多大都完整返回；候选超 limit 留在下一页，不裁切/不跳过；
- before/after 分页连续（无重复/无 gap）；cursor 只落完整 unit 边界；
- media_ref/event.detail；DISPLAY_FIELD_MAX_BYTES 已删除（P4）。

本文件是交互页的**可执行契约模型**：unit 分组已迁移到生产单源
（`product.orch.transcript_view.split_display_units`）；测试只提供
unit 尺寸/seq 的合成数据与 cursor/has_more 的契约断言。

运行：python tests/test_display_turn_pair_budget_contract.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.context import (  # noqa: E402
    KIND_BRANCH, KIND_RESET, KIND_REVERT)
from deeparche.orch.transcript import (  # noqa: E402
    ROLE_ASSISTANT, ROLE_CONTROL, ROLE_TOOL, ROLE_USER, TranscriptRecord)
from deeparche.product.orch.transcript_view import split_display_units  # noqa: E402

#: 测试用“旧 8 MiB 页预算”尺寸 fixture：只用于证明单 unit 超旧阈值也完整
#: 返回；生产侧没有该常量，也不以字节选择页面。
_LEGACY_PAGE_FIXTURE_BYTES = 8 * 1024 * 1024

#: media_ref 冻结字段（DEC-000143 D3）。
MEDIA_REF_FIELDS = frozenset({
    "event_id", "part_index", "kind", "media_type", "mime_type", "retrieval"})

_CONTRACT_MARKER = "## 分页契约 v2（DEC-000147 / PLAN-000476 / PROP-000118）"


def _contract_section() -> str:
    contract = Path(__file__).resolve().parent.parent / "CONTRACT.md"
    content = contract.read_text(encoding="utf-8")
    assert _CONTRACT_MARKER in content, "CONTRACT 缺少分页 v2 契约节"
    return content[content.index(_CONTRACT_MARKER):]


# ----------------------------------------------------------------------
# 契约参考模型（测试内；T1/T2 由生产单源取代）
# ----------------------------------------------------------------------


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


def split_units(records) -> list[tuple[TranscriptRecord, ...]]:
    """可见 records → 完整 unit（T1 生产单源；测试侧只做 tuple 适配）。

    生产实现：`product.orch.transcript_view.split_display_units`。
    """
    return [unit.records for unit in split_display_units(records)]


def unit_size_bytes(unit: tuple[TranscriptRecord, ...]) -> int:
    """冻结预算口径：records JSON（UTF-8；紧凑/排序）字节数。"""
    raw = json.dumps([record.to_dict() for record in unit],
                     ensure_ascii=False, separators=(",", ":"),
                     sort_keys=True)
    return len(raw.encode("utf-8"))


@dataclass(frozen=True)
class _SizedUnit:
    """预算选择测试用 unit（size_bytes 模拟真实序列化字节）。"""

    start_seq: int
    end_seq: int
    size_bytes: int
    name: str


def _sized(start_seq: int, size_bytes: int, name: str) -> _SizedUnit:
    return _SizedUnit(start_seq=start_seq, end_seq=start_seq + 10,
                      size_bytes=size_bytes, name=name)


def _names(units) -> list[str]:
    return [unit.name for unit in units]


def _select_before(units, limit: int):
    """unit 数选择模型（新→旧取前 limit 个）→ (正序, 下一更旧候选, cursor, has_more)。"""
    newest_first = list(reversed(units))
    selected_rev = newest_first[:limit]
    rejected = (newest_first[limit]
                if len(newest_first) > limit else None)
    selected = list(reversed(selected_rev))
    older = [unit for unit in units
             if selected and unit.start_seq < selected[0].start_seq]
    has_more = bool(older)
    cursor = selected[0].start_seq if (selected and older) else None
    return selected, rejected, cursor, has_more


def _select_after(units, limit: int, cursor_seq: int):
    """unit 数选择模型（旧→新取前 limit 个）→ (正序, 下一更新候选, after_cursor)。"""
    candidates = [unit for unit in units if unit.start_seq > cursor_seq]
    selected = candidates[:limit]
    rejected = candidates[limit] if len(candidates) > limit else None
    newer = candidates[limit:]
    after_cursor = selected[-1].end_seq if (selected and newer) else None
    return selected, rejected, after_cursor


def _media_ref(event_id: str, part_index: int, *, media_type: str,
               mime_type: str) -> dict:
    """T0 media_ref 形状（T1 由生产实现取代）。"""
    return {"event_id": event_id, "part_index": int(part_index),
            "kind": "media", "media_type": media_type,
            "mime_type": mime_type, "retrieval": "event.detail"}


# ----------------------------------------------------------------------
# 契约测试
# ----------------------------------------------------------------------


def test_contract_document_frozen() -> None:
    """CONTRACT 分页 v2 节存在，页面族/limit/无字节预算/视图文本完整。"""
    section = _contract_section()
    required = [
        "PageResult",
        "PageMeta",
        "PageCursor",
        "InteractionUnit",
        "EntityPage",
        "EventPage",
        "InteractionPage",
        "默认 20",
        "1..100",
        "没有 max_bytes",
        "transport",
        "至少 1 个",
        "不裁切",
        "不跳过",
        "before_cursor",
        "after_cursor",
        "has_more",
        "media_ref",
        'retrieval="event.detail"',
        "event.detail",
        "event.since",
        "BoundedView",
        "CompletionView",
        "MetadataView",
        "supersede",
        "8 MiB",
        "DISPLAY_FIELD_MAX_BYTES",
        "WebUI",
    ]
    for token in required:
        assert token in section, f"CONTRACT 缺冻结文本: {token!r}"
    print("✅ CONTRACT：页面族/limit/cursor/media/视图冻结文本完整")


def test_unit_grouping_keeps_turn_metadata() -> None:
    """user 回合内的 assistant/tool/control/notice/compaction 不拆。"""
    records = [
        _notice("n0"),
        _user("u1"),
        _assistant("a1"),
        _tool_call("call1"),
        _tool_result("res1"),
        _control("meta1", "sys_turn_meta"),
        _control("cmd1", "sys_command"),
        _notice("n1"),
        _compaction("comp1"),
        _user("u2"),
        _assistant("a2"),
    ]
    units = split_units(records)
    assert len(units) == 2, [_names(u) for u in units]
    first = [record.event_id for record in units[0]]
    second = [record.event_id for record in units[1]]
    assert first == ["n0", "u1", "a1", "call1", "res1", "meta1",
                     "cmd1", "n1", "comp1"], first
    assert second == ["u2", "a2"], second
    assert "call1" in first and "res1" in first, "tool 批次被拆"
    assert "comp1" in first, "compaction 展示元数据被拆出 unit"
    print("✅ 完整 unit：tool/control/notice/compaction 元数据同 unit")


def test_visibility_boundary_starts_new_unit() -> None:
    """reset/revert/branch 结束前 unit，并作为下一个 unit 的首记录。"""
    records = [
        _user("u1"), _assistant("a1"),
        _control("reset1", KIND_RESET),
        _user("u2"), _assistant("a2"),
        _control("branch1", KIND_BRANCH),
        _user("u3"), _assistant("a3"),
    ]
    units = split_units(records)
    assert [[r.event_id for r in unit] for unit in units] == [
        ["u1", "a1"],
        ["reset1", "u2", "a2"],
        ["branch1", "u3", "a3"],
    ], [[r.event_id for r in unit] for unit in units]

    revert_units = split_units([
        _user("r1"), _control("revert1", KIND_REVERT), _user("r2")])
    assert [[r.event_id for r in unit] for unit in revert_units] == [
        ["r1"], ["revert1", "r2"]], revert_units
    print("✅ reset/revert/branch：边界不合并，边界记录归下一 unit")


def test_leading_control_and_control_only_session() -> None:
    """开头 notice/control 归第一个 user；全无 user 时组成控制 unit。"""
    leading = split_units([_notice("n0"), _user("u1"), _assistant("a1")])
    assert [[r.event_id for r in unit] for unit in leading] == [
        ["n0", "u1", "a1"]], leading

    control_only = split_units([
        _notice("n0"),
        _control("cmd0", "sys_command"),
        _control("meta0", "sys_turn_meta"),
        _compaction("comp0"),
    ])
    assert len(control_only) == 1, control_only
    assert [r.event_id for r in control_only[0]] == [
        "n0", "cmd0", "meta0", "comp0"], control_only
    print("✅ leading control / 无 user 会话：控制 unit 不丢弃")


def test_invisible_records_excluded() -> None:
    """visible=False / 被 revert 移除的记录不进入任何 unit。"""
    records = [
        _user("u1"), _assistant("a1"),
        _record("u2", "turn", ROLE_USER, visible=False),
        _record("a2", "turn", ROLE_ASSISTANT, visible=False),
        _user("u3"), _assistant("a3"),
    ]
    units = split_units(records)
    ids = [r.event_id for unit in units for r in unit]
    assert ids == ["u1", "a1", "u3", "a3"], ids
    assert len(units) == 2, units
    print("✅ 不可见记录不进入 unit")


def test_unit_size_is_utf8_bytes() -> None:
    """unit 展示记录 JSON 的字节口径（诊断；不是页预算）。"""
    unit = (_user("u1", "中文🙂"),)
    raw = json.dumps([record.to_dict() for record in unit],
                     ensure_ascii=False, separators=(",", ":"),
                     sort_keys=True)
    assert unit_size_bytes(unit) == len(raw.encode("utf-8"))
    assert unit_size_bytes(unit) > len(raw), "字节口径误按字符数计算"
    print("✅ unit 字节口径：JSON 序列化 UTF-8（非页预算）")


def test_limit_selects_max_units_and_tail_boundary() -> None:
    """unit 数预算：最多 limit 个完整 unit；cursor 落选中边界。"""
    mib = 1024 * 1024
    units = [_sized(100, 2 * mib, "U1"), _sized(200, 3 * mib, "U2"),
             _sized(300, 2 * mib, "U3")]
    selected, rejected, cursor, has_more = _select_before(units, 2)
    assert _names(selected) == ["U2", "U3"], _names(selected)
    assert rejected is units[0] and cursor == units[1].start_seq and has_more

    all_selected, rejected, cursor, has_more = _select_before(units, 3)
    assert _names(all_selected) == ["U1", "U2", "U3"], _names(all_selected)
    assert rejected is None and cursor is None and not has_more
    print("✅ unit 数预算：最多 limit 个；cursor/候选边界正确")


def test_single_oversized_unit_returned_whole() -> None:
    """单 unit 无字节上限：limit=1 时整对返回，不裁切。"""
    mib = 1024 * 1024
    newest = _sized(200, 9 * mib, "U5")
    older = _sized(100, 1 * mib, "U4")
    selected, rejected, cursor, has_more = _select_before(
        [older, newest], 1)
    assert _names(selected) == ["U5"], _names(selected)
    assert selected[0].size_bytes > _LEGACY_PAGE_FIXTURE_BYTES
    assert rejected is older, "更旧候选应保留给下一页"
    assert cursor == newest.start_seq and has_more
    assert "U4" not in _names(selected), "候选被错误并入/跳过处理"

    selected, rejected, cursor, has_more = _select_before([newest], 1)
    assert _names(selected) == ["U5"] and rejected is None
    assert cursor is None and not has_more
    print("✅ 单 unit 超大：整对返回，无字节预算")


def test_candidate_overflow_stops_without_skip() -> None:
    """超过 limit 的候选留在下一页；不跳过、不重复。"""
    mib = 1024 * 1024
    units = [_sized(100, 1 * mib, "U1"), _sized(200, 4 * mib, "U2"),
             _sized(300, 3 * mib, "U3"), _sized(400, 2 * mib, "U4")]
    selected, rejected, cursor, has_more = _select_before(units, 2)
    assert _names(selected) == ["U3", "U4"], _names(selected)
    assert rejected is units[1] and rejected.name == "U2"
    assert cursor == units[2].start_seq and has_more
    assert "U1" not in _names(selected), "不得跳过候选去取更老 unit"

    next_selected, next_rejected, next_cursor, next_has_more = (
        _select_before(units[:2], 2))
    assert _names(next_selected) == ["U1", "U2"], _names(next_selected)
    assert next_rejected is None and next_cursor is None
    assert not next_has_more
    combined = _names(selected) + _names(next_selected)
    assert combined == ["U3", "U4", "U1", "U2"], combined
    assert len(set(combined)) == len(combined), "分页出现重复 unit"
    print("✅ 候选超 limit：留在下一页、不跳过、cursor/has_more 边界")


def test_middle_oversized_unit_not_skipped() -> None:
    """中间超大 unit：按 unit 数分页，不跳过。"""
    mib = 1024 * 1024
    units = [_sized(100, 1 * mib, "U1"), _sized(200, 9 * mib, "U2"),
             _sized(300, 2 * mib, "U3"), _sized(400, 3 * mib, "U4")]
    page1, rejected1, cursor1, more1 = _select_before(units, 2)
    assert _names(page1) == ["U3", "U4"], _names(page1)
    assert rejected1 is units[1] and cursor1 == units[2].start_seq and more1

    page2, rejected2, cursor2, more2 = _select_before(units[:2], 2)
    assert _names(page2) == ["U1", "U2"], _names(page2)
    assert page2[1].size_bytes > _LEGACY_PAGE_FIXTURE_BYTES
    assert rejected2 is None and cursor2 is None and not more2
    combined = _names(page1) + _names(page2)
    assert combined == ["U3", "U4", "U1", "U2"], combined
    print("✅ 中间超大 unit：不跳过；按 unit 数分页")


def test_after_pages_contiguous() -> None:
    """after 分页：候选新 unit 留在下一次 after 起点，无重复/无 gap。"""
    mib = 1024 * 1024
    units = [_sized(100, 2 * mib, "U1"), _sized(200, 3 * mib, "U2"),
             _sized(300, 4 * mib, "U3"), _sized(400, 1 * mib, "U4")]
    page1, rejected1, after1 = _select_after(units, 2, 0)
    assert _names(page1) == ["U1", "U2"], _names(page1)
    assert rejected1 is units[2] and after1 == units[1].end_seq
    assert after1 in {unit.end_seq for unit in units}, "after_cursor 不在边界"

    page2, rejected2, after2 = _select_after(units, 2, after1)
    assert _names(page2) == ["U3", "U4"], _names(page2)
    assert rejected2 is None and after2 is None
    combined = _names(page1) + _names(page2)
    assert combined == ["U1", "U2", "U3", "U4"], combined
    assert len(set(combined)) == len(combined), "after 分页重复 unit"
    assert page2[0] is rejected1, "下一页起点不是被 limit 拒绝的候选"
    print("✅ after 分页连续：候选边界续读，无重复/无 gap")


def test_cursor_only_on_unit_boundary() -> None:
    """before/after cursor 只落完整 unit 起点/终点。"""
    mib = 1024 * 1024
    units = [_sized(100, 2 * mib, "U1"), _sized(200, 4 * mib, "U2"),
             _sized(300, 2 * mib, "U3")]
    selected, _rejected, before_cursor, _has_more = _select_before(units, 1)
    starts = {unit.start_seq for unit in units}
    ends = {unit.end_seq for unit in units}
    assert [u.name for u in selected] == ["U3"], selected
    assert before_cursor in starts, before_cursor

    page, _rejected2, after_cursor = _select_after(units, 1, 0)
    assert [u.name for u in page] == ["U1"], page
    assert after_cursor in ends, after_cursor
    page2, _rejected3, after_cursor2 = _select_after(units, 1, after_cursor)
    assert [u.name for u in page2] == ["U2"], page2
    assert after_cursor2 in ends, after_cursor2
    print("✅ cursor 只落完整 unit 边界")


def test_media_ref_contract() -> None:
    """media_ref 字段冻结；大 base64 不内联，原始数据走 event.detail。"""
    big = "T" * (4 * 1024 * 1024 + 1024)
    ref = _media_ref("evt-media", 2, media_type="image",
                     mime_type="image/png")
    assert set(ref) == MEDIA_REF_FIELDS, ref
    assert ref["kind"] == "media" and ref["retrieval"] == "event.detail"
    assert isinstance(ref["part_index"], int) and ref["part_index"] >= 0
    serialized = json.dumps(ref, ensure_ascii=False)
    assert "media_base64" not in serialized
    assert "base64" not in serialized.lower()
    assert big not in serialized
    section = _contract_section()
    assert "media_ref" in section and 'retrieval="event.detail"' in section
    assert "大 media_base64 不进入展示页" in section
    assert "只有传输硬限制才允许把" in section
    assert "不得返回半截字段" in section
    print("✅ media_ref/event.detail：不内联大 base64，不返回半截")


def test_no_legacy_field_byte_budget() -> None:
    """P4：DISPLAY_FIELD_MAX_BYTES/PAGE_MAX_BYTES 已删除，不再有假阈值。"""
    from deeparche.product.orch import transcript_view
    assert not hasattr(transcript_view, "DISPLAY_FIELD_MAX_BYTES")
    assert not hasattr(transcript_view, "DISPLAY_PAGE_MAX_BYTES")
    assert not hasattr(transcript_view, "page_max_bytes")
    assert not hasattr(transcript_view, "select_units_by_budget")
    section = _contract_section()
    assert "DISPLAY_FIELD_MAX_BYTES" in section
    assert "已删除" in section
    assert "不再以 8 MiB 选择页面" in section
    print("✅ 4 MiB/8 MiB 遗留常量已删除（无假告警/无页预算）")


def main() -> int:
    setup_stdout()
    tests = [
        test_contract_document_frozen,
        test_unit_grouping_keeps_turn_metadata,
        test_visibility_boundary_starts_new_unit,
        test_leading_control_and_control_only_session,
        test_invisible_records_excluded,
        test_unit_size_is_utf8_bytes,
        test_limit_selects_max_units_and_tail_boundary,
        test_single_oversized_unit_returned_whole,
        test_candidate_overflow_stops_without_skip,
        test_middle_oversized_unit_not_skipped,
        test_after_pages_contiguous,
        test_cursor_only_on_unit_boundary,
        test_media_ref_contract,
        test_no_legacy_field_byte_budget,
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
        print(f"\n交互页契约: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n交互页契约全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
