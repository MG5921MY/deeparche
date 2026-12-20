"""T3 展示公共契约（PLAN-000458 / DEC-000143 / CONTRACT「展示问答对预算契约」）。

锁定：
- Snapshot / HistoryPage / SessionHistoryView 公共 DTO 文档、字段与页预算；
- 8 MiB 完整问答对预算：至少 1 个、预算内最多、候选超预算整对退出；
- CLI `/sessions show` 消费同一契约：无 truncated 标记，footer 说明页预算；
- media_ref/event.detail 完整；展示源不再有字段裁切路径。

运行：python tests/test_display_public_contract.py
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from dataclasses import fields
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import (  # noqa: E402
    scoped_user_config, setup_stdout)

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.orch.event_journal import EventJournal  # noqa: E402
from deeparche.orch.session import FileSessionStore  # noqa: E402
from deeparche.orch.transcript import DisplayProjector  # noqa: E402
from deeparche.product.api import SessionRef  # noqa: E402
from deeparche.product.api.display import (  # noqa: E402
    HistoryPage, Snapshot, event_detail_from_journal,
    history_page_from_window, snapshot_from_window)
from deeparche.product.harness.contracts import (  # noqa: E402
    SessionHistoryPage, SessionState)
from deeparche.product.orch.session_service import (  # noqa: E402
    SessionHistoryView, SessionService)
from deeparche.product.orch.transcript_view import (  # noqa: E402
    DISPLAY_FIELD_MAX_BYTES, DISPLAY_PAGE_MAX_BYTES, TranscriptWindow,
    display_unit_size_bytes, split_display_units)
from deeparche.tests.support.context_fixture import (  # noqa: E402
    prompt_spec_dict, write_large_payload_session)


def _project(root: Path, sid: str):
    journal = EventJournal(root, sid, read_only=True)
    try:
        events = list(journal.iter_events())
    finally:
        journal.close()
    records = DisplayProjector.project(events)
    return events, split_display_units(records)


def _unit_ids(unit) -> list[str]:
    return [record.event_id for record in unit.records]


def _record_ids(records) -> list[str]:
    return [str(record.event_id) for record in records]


def _dict_ids(records) -> list[str]:
    return [str(record["event_id"]) for record in records]


def _unit_has_text(unit, needle: str) -> bool:
    encoded = json.dumps([record.to_dict() for record in unit.records],
                         ensure_ascii=False)
    return needle in encoded


_CURSOR_WRONG_RELATIONS = (
    re.compile(
        r"(?:before_cursor|after_cursor|page\.cursor|snapshot\.cursor|cursor)"
        r"\s*(?:停在|落在|设为|等于|=|指向|取)\s*[^。；]{0,12}?候选"),
    re.compile(
        r"(?:before_cursor|after_cursor|page\.cursor|snapshot\.cursor|cursor)"
        r"\s*(?:到|至)\s*候选[^。；]{0,6}?(?:边界|起点)"),
)


def _normalize_doc(text: str) -> str:
    """去掉换行/缩进噪声，保留句/分句边界（语义断言，不是短语黑名单）。"""
    return re.sub(r"\s+", "", text or "")


def _before_cursor_doc_problems(text: str) -> list[str]:
    """before 文档语义：最旧选中 unit start + 下一次 before 进入候选。"""
    normalized = _normalize_doc(text)
    problems: list[str] = []
    if not re.search(
            r"before_cursor[^。；]{0,24}?(?:=|是|取|指向|落在)"
            r"[^。；]{0,64}?最旧选中[^。；]{0,64}?start_seq", normalized):
        problems.append("before_cursor 未定义为本页最旧选中 unit 的 start_seq")
    call = re.search(r"before\(before_cursor\)[^。；]{0,140}", normalized)
    window = call.group(0) if call else ""
    if ("候选" not in window or "更旧" not in window
            or ("进入" not in window and "包含" not in window)):
        problems.append(
            "before(before_cursor) 未说明会进入候选 unit（候选更旧）")
    if not re.search(r"has_more[^。；]{0,100}?更旧", normalized):
        problems.append("has_more 未说明仍有更旧历史")
    return problems


def _after_cursor_doc_problems(text: str) -> list[str]:
    """after 文档语义：最新选中 unit end + 下一次 after 进入候选。"""
    normalized = _normalize_doc(text)
    problems: list[str] = []
    if not re.search(
            r"after_cursor[^。；]{0,24}?(?:=|是|取|指向|落在)"
            r"[^。；]{0,64}?最新选中[^。；]{0,64}?end_seq", normalized):
        problems.append("after_cursor 未定义为本页最新选中 unit 的 end_seq")
    call = re.search(r"after\(after_cursor\)[^。；]{0,140}", normalized)
    window = call.group(0) if call else ""
    if ("候选" not in window or "更新" not in window
            or ("进入" not in window and "包含" not in window)):
        problems.append(
            "after(after_cursor) 未说明会进入候选 unit（候选更新）")
    if not re.search(
            r"has_more[^。；]{0,100}?更旧[^。；]{0,60}?不是", normalized):
        problems.append("after 页 has_more 未说明仍有更旧历史（不是有新候选）")
    return problems


def _cursor_relation_problems(text: str) -> list[str]:
    """cursor 与候选的错误关系（cursor=候选起点/边界）必须被拒绝。"""
    normalized = _normalize_doc(text)
    problems: list[str] = []
    for pattern in _CURSOR_WRONG_RELATIONS:
        if pattern.search(normalized):
            problems.append(f"cursor 被写成候选起点/边界：{pattern.pattern}")
    return problems


def test_public_dto_docs_and_no_truncation_path():
    """公共 DTO 文档/字段冻结；展示源无字段裁切与 CLI 裁切标记路径。"""
    package = code_dir / "deeparche"
    transcript = (package / "product" / "orch" / "transcript_view.py").read_text(
        encoding="utf-8")
    cli = (package / "product" / "orch" / "actions" / "session.py").read_text(
        encoding="utf-8")

    assert DISPLAY_PAGE_MAX_BYTES == 8 * 1024 * 1024
    assert DISPLAY_FIELD_MAX_BYTES == 4 * 1024 * 1024
    assert DISPLAY_FIELD_MAX_BYTES < DISPLAY_PAGE_MAX_BYTES
    assert "DISPLAY_PAGE_MAX_BYTES = 8 * 1024 * 1024" in transcript
    assert "DISPLAY_FIELD_MAX_BYTES = 4 * 1024 * 1024" in transcript
    assert "bounded_display_record" not in transcript
    assert "truncated_fields" not in transcript
    assert 'rec.get("truncated")' not in cli
    assert "记录已裁剪" not in cli

    for cls in (Snapshot, HistoryPage, SessionHistoryPage,
                SessionHistoryView):
        doc = cls.__doc__ or ""
        assert "完整" in doc, (cls.__name__, doc)
        assert "8 MiB" in doc, (cls.__name__, doc)
    state_doc = SessionState.__doc__ or ""
    assert "snapshot.cursor" in state_doc and "可不同" in state_doc, state_doc
    names = [field.name for field in fields(SessionHistoryView)]
    assert names == [
        "session_id", "error", "detail", "resolution", "meta", "checkpoint",
        "cursor", "before_cursor", "after_cursor", "has_more", "records",
        "tool_timings", "view_epoch",
    ], names
    print("✅ 公共 DTO 文档/字段；无字段裁切/CLI 旧裁切标记路径")


def test_public_page_budget_max_units_and_cursor():
    """Snapshot/HistoryPage：预算内最多；候选整对退出；cursor 只落 unit 边界。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = ContextManager("SYS")
        journal = EventJournal(root, "s1")
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        ctx.add_user("q1")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a1" + "x" * 500)]))
        ctx.add_user("q2")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a2" + "x" * 500)]))
        ctx.add_user("q3")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a3" + "x" * 2000)]))
        ctx.add_user("q4")
        ctx.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="tc-t3", tool_name="echo",
            tool_arguments={"x": 1})]))
        ctx.add_tool_result("tc-t3", "echo", "r-t3" + "y" * 2000)
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="a4" + "x" * 2000)]))
        ctx.flush_event_journal()
        journal.close()

        events, units = _project(root, "s1")
        assert len(units) == 4, [len(unit.records) for unit in units]
        seq = {str(event["event_id"]): int(event["seq"]) for event in events}
        sizes = [display_unit_size_bytes(unit) for unit in units]
        budget = sizes[2] + sizes[3]
        assert sizes[1] > 0

        ref = SessionRef(str(root.parent), "s1", 1)
        journal = EventJournal(root, "s1", read_only=True)
        try:
            window = TranscriptWindow(
                journal, page_events=3, max_cached_pages=2,
                page_max_bytes=budget)
            tail = window.tail()
            assert _record_ids(tail.records) == (
                _unit_ids(units[2]) + _unit_ids(units[3]))
            snap = snapshot_from_window(window, ref)
            hist = history_page_from_window(window, ref)
            expected = _unit_ids(units[2]) + _unit_ids(units[3])
            assert _dict_ids(snap.state["transcript"]) == expected
            assert _dict_ids(hist.records) == expected
            assert snap.cursor == seq[units[3].end_event_id]
            assert hist.cursor == snap.cursor
            assert snap.before_cursor == seq[units[2].start_event_id]
            assert hist.before_cursor == snap.before_cursor
            assert snap.has_more is True and hist.has_more is True
            assert hist.after_cursor is None
            assert snap.latest_seq == int(events[-1]["seq"])
            for record in snap.state["transcript"]:
                assert "truncated" not in record
                assert "truncated_fields" not in record
            assert _unit_has_text(units[3], "r-t3")
            assert _unit_has_text(units[3], "tc-t3")

            older = window.before(snap.before_cursor)
            assert older is not None
            combined = _record_ids(older.records) + expected
            full = [record.event_id
                    for unit in units for record in unit.records]
            assert combined == full, "公共分页出现重复/漏页"
        finally:
            journal.close()
    print("✅ Snapshot/HistoryPage：预算内最多；候选整对退出；cursor 边界")


def test_public_session_show_default_budget_and_cli_footer():
    """SessionService.show + CLI：默认 8 MiB；候选整对退出；无裁切标记。"""
    from deeparche.product.orch.actions import cmd_sessions
    from deeparche.tests.test_commands_side_effects import make_ctx

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        store = FileSessionStore(work / "sessions")
        ctx = ContextManager("SYS")
        journal = store.open_journal("big-t3")
        try:
            ctx.attach_event_journal(journal)
            ctx.ensure_epoch("SYS", [])
            old_text = "O" * 4_300_000
            new_result = "R" * 4_300_000
            ctx.add_user("q-old")
            ctx.add_assistant(Turn(role="assistant", parts=[
                Part(type="text", text=old_text)]))
            ctx.add_user("q-new")
            ctx.add_assistant(Turn(role="assistant", parts=[Part(
                type="tool_call", tool_call_id="tc-big", tool_name="echo",
                tool_arguments={"n": 1})]))
            ctx.add_tool_result("tc-big", "echo", new_result)
            ctx.flush_event_journal()
        finally:
            journal.close()
        store.save_index(
            "big-t3", system_prompt="SYS",
            system_spec=prompt_spec_dict("SYS"), cost_data={},
            checkpoint={"agent": "code"}, message_count=4,
            count_is_estimate=False)

        _events, units = _project(work / "sessions", "big-t3")
        assert len(units) == 2, [len(unit.records) for unit in units]
        assert display_unit_size_bytes(units[0]) + display_unit_size_bytes(
            units[1]) > DISPLAY_PAGE_MAX_BYTES

        with scoped_user_config(prefix="t3_public_show_"):
            service = SessionService(store, work_dir=str(work))
            page = service.show("big-t3", limit=20)
            assert not page.error, page
            assert _dict_ids(page.records) == _unit_ids(units[1])
            assert page.has_more is True
            assert page.before_cursor is not None
            for record in page.records:
                assert "truncated" not in record
                assert "truncated_fields" not in record
            encoded = json.dumps(page.records, ensure_ascii=False)
            assert new_result in encoded
            assert "tc-big" in encoded

            older = service.show(
                "big-t3", before_cursor=page.before_cursor, limit=20)
            assert not older.error, older
            assert _dict_ids(older.records) == _unit_ids(units[0])
            assert older.has_more is False
            assert older.before_cursor is None
            assert old_text in json.dumps(older.records, ensure_ascii=False)

        cli_ctx = make_ctx(str(work), store=store)
        cli_ctx.work_dir = str(work)
        lines: list[str] = []
        real_emit = cli_ctx.emit
        cli_ctx.emit = lambda text, level="": lines.append(str(text))
        try:
            with scoped_user_config(prefix="t3_public_cli_"):
                result = cmd_sessions(cli_ctx, "show big-t3 --limit 20")
        finally:
            cli_ctx.emit = real_emit
            cli_journal = getattr(cli_ctx.context, "event_journal", None)
            if cli_journal is not None:
                cli_journal.close()
        assert result.ok, (result, lines)
        out = "\n".join(lines)
        assert "只读显示最近一页" in out, out
        assert "8 MiB" in out and "完整问答对页预算" in out, out
        assert "记录已裁剪" not in out, out
        assert "[user] q-new" in out, out
        assert "[assistant]" in out, out
        store.close()
    print("✅ session.show/CLI：默认 8 MiB；候选整对退出；无裁切标记")


def test_public_media_ref_and_event_detail():
    """SessionHistoryView：大媒体不内联；event.detail 返回原始完整事件。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = FileSessionStore(root)
        info = write_large_payload_session(store, "media-t3")
        with scoped_user_config(prefix="t3_public_media_"):
            service = SessionService(store, work_dir=str(root))
            page = service.show("media-t3", limit=50)
        assert not page.error, page
        media = next(record for record in page.records
                     if record["event_id"] == info["event_ids"]["media"])
        part = media["payload"]["turn"]["parts"][0]
        assert "media_base64" not in part and "media_url" not in part
        media_ref = part["media_ref"]
        assert media_ref["event_id"] == info["event_ids"]["media"]
        assert media_ref["kind"] == "media"
        assert media_ref["retrieval"] == "event.detail"

        journal = store.open_journal("media-t3", read_only=True)
        try:
            envelope = event_detail_from_journal(
                journal, SessionRef(str(root.parent), "media-t3", 1),
                media_ref["event_id"])
        finally:
            journal.close()
        raw_part = envelope.payload["turn"]["parts"][0]
        assert raw_part["media_base64"] == info["raw"]["big_media"]
        store.close()
    print("✅ 公共 media_ref/event.detail：不内联；原始媒体完整")


def test_cursor_contract_doc_semantics():
    """公开 cursor 文档：before=最旧选中 start_seq；after=最新选中 end_seq。

    守卫做正向语义断言（角色 + continuation），不是短语黑名单；负向
    fixture 把 cursor 写成候选起点/终点必须失败。
    """
    from deeparche.product.api.runtime import ProductRuntime
    from deeparche.product.orch.transcript_view import select_units_by_budget

    package = code_dir / "deeparche"
    contract = (package / "CONTRACT.md").read_text(encoding="utf-8")
    start = contract.index("### 3. 候选超预算（冻结）")
    end = contract.index("### 5. media_ref 与 event.detail", start)
    contract_section = contract[start:end]

    extending = (package / "docs" / "extending.md").read_text(
        encoding="utf-8")
    start = extending.index("`Snapshot.transcript` 是**尾页**")
    end = extending.index("### 命令展示可见性", start)
    extending_section = extending[start:end]

    integration = (package / "docs" / "integration.md").read_text(
        encoding="utf-8")
    start = integration.index("- **完整展示记录**")
    end = integration.index("- **展示分页 scope**", start)
    integration_section = integration[start:end]

    before_docs = {
        "display.Snapshot": Snapshot.__doc__ or "",
        "ProductRuntime.session_snapshot":
            ProductRuntime.session_snapshot.__doc__ or "",
        "TranscriptWindow.tail": TranscriptWindow.tail.__doc__ or "",
        "TranscriptWindow.before": TranscriptWindow.before.__doc__ or "",
    }
    after_docs = {
        "TranscriptWindow.after": TranscriptWindow.after.__doc__ or "",
    }
    full_docs = {
        "display.HistoryPage": HistoryPage.__doc__ or "",
        "display.history_page_from_window":
            history_page_from_window.__doc__ or "",
        "ProductRuntime.history_page":
            ProductRuntime.history_page.__doc__ or "",
        "transcript_view.select_units_by_budget":
            select_units_by_budget.__doc__ or "",
        "CONTRACT §3/§4": contract_section,
        "docs/extending.md": extending_section,
        "docs/integration.md": integration_section,
    }

    problems: dict[str, list[str]] = {}
    for name, doc in before_docs.items():
        found = _before_cursor_doc_problems(doc)
        if found:
            problems[name] = found
    for name, doc in after_docs.items():
        found = _after_cursor_doc_problems(doc)
        if found:
            problems[name] = found
    for name, doc in full_docs.items():
        found = (_before_cursor_doc_problems(doc)
                 + _after_cursor_doc_problems(doc))
        if found:
            problems[name] = found
    for name, doc in {**before_docs, **after_docs, **full_docs}.items():
        found = _cursor_relation_problems(doc)
        if found:
            problems.setdefault(name, []).extend(found)
    assert not problems, problems

    wrong_before = (
        "before_cursor = 候选 unit 的 start_seq；"
        "下一次 before(before_cursor) 从候选 unit 之后开始。")
    assert _before_cursor_doc_problems(wrong_before), (
        "负向 fixture 未被语义断言识别：cursor=候选起点")
    assert _cursor_relation_problems(wrong_before), (
        "负向 fixture 未被 cursor 关系检查识别：cursor=候选起点")
    wrong_after = (
        "after_cursor 停在候选 unit 的 end_seq；"
        "下一次 after(after_cursor) 从候选之后开始。")
    assert _after_cursor_doc_problems(wrong_after), (
        "负向 fixture 未被语义断言识别：after cursor=候选终点")
    assert _cursor_relation_problems(wrong_after), (
        "负向 fixture 未被 cursor 关系检查识别：after cursor=候选终点")
    print("✅ cursor 契约文档语义；负向 fixture（候选起点/终点）被拒绝")


def main() -> int:
    setup_stdout()
    tests = [
        test_public_dto_docs_and_no_truncation_path,
        test_public_page_budget_max_units_and_cursor,
        test_public_session_show_default_budget_and_cli_footer,
        test_public_media_ref_and_event_detail,
        test_cursor_contract_doc_semantics,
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
        print(f"\n展示公共契约: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n展示公共契约全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
