"""分页 v2 page kernel 契约（PLAN-000476 / PROP-000118 / DEC-000147）。

锁定：
- PageKind / PageCursor 合法性：页面族只允许 entity/event/interaction；
  cursor 只允许 keyset/seq/unit/turn/step 边界与非负值；
- PageResult 不可变、items 顺序保持，page 必须是 typed PageMeta 子类；
- Entity 族 typed meta：Session/Queue/Cost 自有字段与 total 同源；
- Event 族 typed meta：kind 固定 event，保留 truncated/snapshot_required；
- EventPage items 为原始事件，无旧 EventBatch 顶层双形；
- InteractionPageRequest limit 默认 20、范围 1..100；
  Entity/Event limit 为正整数；bool 一律拒绝；
- PageMeta/PageRequest 不携带 max_bytes/PageBudget/8 MiB 页预算字段；
- InteractionUnit 结构完整（不拆 unit；records 非空）；
- 非分页集合用 BoundedView/CompletionView/MetadataView，无 cursor/limit；
- 旧 Page DTO 已删除：无 alias/双形/公共导出（P4）。

运行：python tests/test_pagination_v2_contract.py
"""

from __future__ import annotations

import dataclasses
import importlib
import sys
from pathlib import Path
from typing import get_args

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.product.harness import page as page_module  # noqa: E402
from deeparche.product.harness.page import (  # noqa: E402
    CURSOR_KINDS, INTERACTION_PAGE_DEFAULT_LIMIT,
    INTERACTION_PAGE_MAX_LIMIT, INTERACTION_PAGE_MIN_LIMIT, BoundedView,
    CompletionView, CostPageMeta, CursorKind, EntityPageMeta,
    EntityPageRequest, EventPageMeta, EventPageRequest,
    InteractionPageMeta, InteractionPageRequest, InteractionUnit,
    MetadataView,
    PAGE_DIRECTIONS, PAGE_KINDS, PageCursor, PageDirection, PageKind,
    PageMeta, PageResult, QueuePageMeta, SessionPageMeta)

#: P4 删除的旧 Page DTO / alias（不得再被导入或导出）。
_LEGACY_PAGE_NAMES = (
    "WorkspacePage", "SessionPage", "QueuePage", "ApprovalPage",
    "BackupsPage", "CostTurnsPage", "CostStepsPage", "HistoryPage",
    "SessionHistoryPage", "EventBatch", "StateNamespacePage",
)


def _raises(fn, *args, **kwargs) -> bool:
    try:
        fn(*args, **kwargs)
    except (ValueError, TypeError, ImportError):
        return True
    return False


def _field_names(cls) -> tuple[str, ...]:
    return tuple(field.name for field in dataclasses.fields(cls))


def test_page_kind_and_cursor_validation() -> None:
    assert set(get_args(PageKind)) == PAGE_KINDS
    assert set(get_args(CursorKind)) == CURSOR_KINDS
    assert set(get_args(PageDirection)) == PAGE_DIRECTIONS
    assert PAGE_KINDS == {"entity", "event", "interaction"}
    for kind in ("entity", "event", "interaction"):
        meta = PageMeta(kind=kind, has_more=False, next_cursor=None)
        assert meta.kind == kind
    assert _raises(
        PageMeta, kind="metadata", has_more=False, next_cursor=None)

    for kind, value in (("keyset", "opaque-token"), ("seq", 0),
                        ("unit", 42), ("turn", 3), ("step", 7)):
        for direction in ("forward", "backward"):
            cursor = PageCursor(kind=kind, value=value, direction=direction)
            assert cursor.kind == kind
            assert cursor.value == value
            assert cursor.direction == direction

    assert PAGE_DIRECTIONS == {"forward", "backward"}
    assert _raises(PageCursor, kind="offset", value=1, direction="forward")
    assert _raises(PageCursor, kind="seq", value=1, direction="sideways")
    assert _raises(PageCursor, kind="keyset", value=1, direction="forward")
    assert _raises(PageCursor, kind="keyset", value="", direction="forward")
    assert _raises(PageCursor, kind="seq", value="1", direction="forward")
    assert _raises(PageCursor, kind="seq", value=-1, direction="forward")
    assert _raises(PageCursor, kind="seq", value=True, direction="forward")
    print("✅ PageKind / PageCursor 合法性")


def test_page_meta_cursor_and_total_invariants() -> None:
    cursor = PageCursor(kind="seq", value=9, direction="forward")
    meta = PageMeta(kind="event", has_more=True, next_cursor=cursor, total=10)
    assert meta.has_more is True and meta.next_cursor is cursor

    assert _raises(
        PageMeta, kind="event", has_more=True, next_cursor=None)
    assert _raises(
        PageMeta, kind="event", has_more=False, next_cursor=cursor)
    assert _raises(
        PageMeta, kind="event", has_more=1, next_cursor=None)
    assert _raises(
        PageMeta, kind="event", has_more=False, next_cursor=object())
    assert _raises(
        PageMeta, kind="event", has_more=False, next_cursor=None, total=-1)
    assert _raises(
        PageMeta, kind="event", has_more=False, next_cursor=None, total=True)
    print("✅ PageMeta has_more / next_cursor / total 不变量")


def test_page_result_immutable_and_order_preserved() -> None:
    meta = PageMeta(kind="entity", has_more=False, next_cursor=None, total=3)
    result = PageResult(items=("a", "b", "c"), page=meta)
    assert result.items == ("a", "b", "c")
    assert result.page is meta
    try:
        result.items = ()
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("PageResult 必须是不可变 dataclass")
    try:
        result.page = PageMeta(
            kind="entity", has_more=False, next_cursor=None)
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("PageResult.page 必须是不可变字段")

    assert _raises(PageResult, items=["a", "b"], page=meta)
    assert _raises(PageResult, items=("a",), page={"kind": "entity"})
    assert _raises(
        PageResult, items=("a", "b"),
        page=PageMeta(kind="entity", has_more=False, next_cursor=None,
                      total=1))
    assert _field_names(PageResult) == ("items", "page")
    print("✅ PageResult 不可变、顺序保持、page 为 typed meta")


def test_interaction_limit_bounds_and_direction() -> None:
    assert INTERACTION_PAGE_MIN_LIMIT == 1
    assert INTERACTION_PAGE_DEFAULT_LIMIT == 20
    assert INTERACTION_PAGE_MAX_LIMIT == 100
    default = InteractionPageRequest()
    assert default.direction == "backward"
    assert default.limit == INTERACTION_PAGE_DEFAULT_LIMIT
    assert default.cursor is None

    cursor = PageCursor(kind="unit", value=100, direction="backward")
    for limit in (1, 20, 100):
        request = InteractionPageRequest(
            direction="forward", cursor=cursor, limit=limit)
        assert request.limit == limit
        assert request.direction == "forward"
        assert request.cursor is cursor

    for bad_limit in (0, -1, 101, True, False, None, 20.0, "20"):
        assert _raises(InteractionPageRequest, limit=bad_limit), bad_limit
    assert _raises(InteractionPageRequest, direction="sideways")
    assert _raises(InteractionPageRequest, cursor="unit:1")
    try:
        default.limit = 1
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("InteractionPageRequest 必须是不可变 dataclass")
    print("✅ InteractionPageRequest limit 1..100（默认 20）与方向")


def test_interaction_page_meta_structure() -> None:
    unit = InteractionUnit(
        start_event_id="e1", end_event_id="e2",
        start_seq=1, end_seq=2, records=({"kind": "user"},))
    cursor = PageCursor(kind="unit", value=1, direction="backward")
    meta = InteractionPageMeta(
        kind="interaction", has_more=True, next_cursor=cursor,
        direction="backward", view_epoch=3,
        tool_timings=({"call_id": "c1", "duration_ms": 4},),
        compaction_operations=({"status": "completed"},))
    result = PageResult(items=(unit,), page=meta)
    assert result.items == (unit,)
    assert result.page.direction == "backward"
    assert result.page.view_epoch == 3
    assert result.page.tool_timings == ({"call_id": "c1", "duration_ms": 4},)
    assert result.page.compaction_operations == ({"status": "completed"},)

    assert _raises(
        InteractionPageMeta, kind="event", has_more=False,
        next_cursor=None)
    assert _raises(
        InteractionPageMeta, kind="interaction", has_more=False,
        next_cursor=None, direction="sideways")
    assert _raises(
        InteractionPageMeta, kind="interaction", has_more=False,
        next_cursor=None, view_epoch=-1)
    assert _raises(
        InteractionPageMeta, kind="interaction", has_more=False,
        next_cursor=None, tool_timings=[])
    assert _raises(
        InteractionPageMeta, kind="interaction", has_more=False,
        next_cursor=None, compaction_operations=[{}])
    try:
        meta.view_epoch = 4
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("InteractionPageMeta 必须不可变")
    assert not any("byte" in name or "budget" in name
                   for name in _field_names(InteractionPageMeta))
    print("✅ InteractionPageMeta：direction/view_epoch/页级投影；无字节预算")


def test_entity_event_limit_positive_integers() -> None:
    for request_cls in (EntityPageRequest, EventPageRequest):
        cursor = PageCursor(kind="keyset", value="k", direction="backward")
        request = request_cls(limit=1, cursor=cursor)
        assert request.limit == 1 and request.cursor is cursor
        assert request_cls(limit=500).cursor is None
        for bad_limit in (0, -1, True, False, None, 1.0, "1"):
            assert _raises(request_cls, limit=bad_limit), (
                request_cls.__name__, bad_limit)
        assert _raises(request_cls, limit=1, cursor="k")
        try:
            request.limit = 2
        except dataclasses.FrozenInstanceError:
            pass
        else:
            raise AssertionError(f"{request_cls.__name__} 必须不可变")
    print("✅ Entity/EventPageRequest limit 正整数")


def test_no_byte_budget_fields_or_page_budget_type() -> None:
    meta_fields = set(_field_names(PageMeta))
    assert meta_fields == {"kind", "has_more", "next_cursor", "total"}
    assert not any("byte" in name or "budget" in name
                   for name in meta_fields)
    assert not hasattr(page_module, "PageBudget")
    for cls in (EntityPageRequest, EventPageRequest, InteractionPageRequest,
                PageResult, BoundedView, CompletionView, MetadataView):
        names = set(_field_names(cls))
        assert not any("byte" in name or "budget" in name for name in names)
        assert "max_bytes" not in names
    assert "max_bytes" not in _field_names(InteractionPageRequest)
    print("✅ 无 max_bytes / PageBudget / 8 MiB 页预算字段")


def test_interaction_unit_integrity() -> None:
    unit = InteractionUnit(
        start_event_id="e1",
        end_event_id="e3",
        start_seq=10,
        end_seq=12,
        records=({"kind": "user"}, {"kind": "assistant"}),
    )
    assert unit.start_seq == 10 and unit.end_seq == 12
    assert len(unit.records) == 2

    assert _raises(
        InteractionUnit, "", "e3", 10, 12, ({"kind": "user"},))
    assert _raises(
        InteractionUnit, "e1", "", 10, 12, ({"kind": "user"},))
    assert _raises(
        InteractionUnit, "e1", "e3", 13, 12, ({"kind": "user"},))
    assert _raises(
        InteractionUnit, "e1", "e3", -1, 12, ({"kind": "user"},))
    assert _raises(
        InteractionUnit, "e1", "e3", True, 12, ({"kind": "user"},))
    assert _raises(InteractionUnit, "e1", "e3", 10, 12, [{"kind": "user"}])
    assert _raises(InteractionUnit, "e1", "e3", 10, 12, ())
    assert _raises(InteractionUnit, "e1", "e3", 10, 12, ("record",))
    try:
        unit.records = ()
    except dataclasses.FrozenInstanceError:
        pass
    else:
        raise AssertionError("InteractionUnit 必须是不可变 dataclass")
    print("✅ InteractionUnit 结构完整且不可变")


def test_non_page_views_have_no_cursor_or_limit() -> None:
    for cls in (BoundedView, CompletionView, MetadataView):
        names = set(_field_names(cls))
        assert not names & {"limit", "cursor", "has_more", "next_cursor"}

    bounded = BoundedView(
        items=("a", "b"), total=2, complete=True, bound=200)
    assert bounded.items == ("a", "b") and bounded.bound == 200
    partial = BoundedView(items=(1, 2, 3), total=5, complete=False, bound=3)
    assert partial.complete is False
    assert _raises(BoundedView, ("a", "b"), 5, True, 3)
    assert _raises(BoundedView, ("a",), 1, True, 0)
    assert _raises(BoundedView, (), -1, True, 1)
    assert _raises(BoundedView, (), 0, 1, 1)
    assert _raises(BoundedView, ("a",), 1, False, 2)
    assert _raises(BoundedView, [], 0, True, 1)
    assert _raises(BoundedView, (), 0, True, 1, limit=0)

    completion = CompletionView(
        items=("alpha", "beta"), mode="prefix", prefix="a", position=1)
    assert completion.mode == "prefix"
    assert _raises(CompletionView, (), "")
    assert _raises(CompletionView, (), "prefix", prefix=1)
    assert _raises(CompletionView, (), "position", position=-1)
    assert _raises(CompletionView, (), "position", position=True)
    assert _raises(CompletionView, (), "prefix", limit=0)

    metadata = MetadataView(items=("k1", "k2"), total=2)
    assert metadata.total == len(metadata.items)
    assert _raises(MetadataView, ("k1",), 2)
    assert _raises(MetadataView, (), -1)
    assert _raises(MetadataView, [], 0)
    assert _raises(MetadataView, (), 0, limit=0)
    print("✅ BoundedView/CompletionView/MetadataView 无 cursor/limit")


def test_typed_entity_meta_shapes() -> None:
    """Entity 族 typed meta：kind 固定、total 与 total_known/depth 同源。"""
    cursor = PageCursor(kind="keyset", value="k", direction="forward")
    entity = EntityPageMeta(
        kind="entity", has_more=True, next_cursor=cursor, total=3)
    assert entity.kind == "entity" and entity.total == 3
    assert _raises(
        EntityPageMeta, kind="event", has_more=False, next_cursor=None)

    session = SessionPageMeta(
        kind="entity", has_more=False, next_cursor=None,
        view="all", total_known=2, total=2,
        skipped=(), legacy_ids=("old",), errors=())
    assert session.total == session.total_known == 2
    assert session.legacy_ids == ("old",)
    assert _raises(
        SessionPageMeta, kind="entity", has_more=False, next_cursor=None,
        total=1, total_known=2)

    queue = QueuePageMeta(
        kind="entity", has_more=True, next_cursor=cursor,
        total=5, depth=5)
    assert queue.depth == queue.total == 5
    assert _raises(
        QueuePageMeta, kind="entity", has_more=False, next_cursor=None,
        total=4, depth=5)

    cost = CostPageMeta(
        kind="entity", has_more=False, next_cursor=None, schema=1,
        session_id="s1", owner="main", source="history",
        diagnostics=({"kind": "partial"},), partial={"reason": "x"})
    assert cost.schema == 1 and cost.source == "history"
    assert cost.diagnostics[0]["kind"] == "partial"
    assert cost.partial == {"reason": "x"}
    assert _raises(
        CostPageMeta, kind="entity", has_more=False, next_cursor=None,
        diagnostics=[], )
    print("✅ Entity 族 typed meta（Session/Queue/Cost 自有字段）")


def test_typed_event_meta_shapes() -> None:
    """Event 族 typed meta：kind 固定、seq 游标、truncated 信号。"""
    cursor = PageCursor(kind="seq", value=42, direction="forward")
    event = EventPageMeta(
        kind="event", has_more=True, next_cursor=cursor,
        truncated=True, snapshot_required=True)
    assert event.kind == "event" and event.next_cursor is cursor
    assert event.truncated is True and event.snapshot_required is True
    assert _field_names(EventPageMeta) == (
        "kind", "has_more", "next_cursor", "total", "truncated",
        "snapshot_required")
    assert _raises(
        EventPageMeta, kind="entity", has_more=False, next_cursor=None)
    for bad in (1, "x", None):
        assert _raises(
            EventPageMeta, kind="event", has_more=False, next_cursor=None,
            truncated=bad), bad
        assert _raises(
            EventPageMeta, kind="event", has_more=False, next_cursor=None,
            snapshot_required=bad), bad
    assert not any(
        "byte" in name or "budget" in name
        for name in _field_names(EventPageMeta))
    print("✅ Event 族 typed meta（seq 游标 + truncated/snapshot_required）")


def test_event_page_result_has_no_legacy_batch_fields() -> None:
    """EventPage 只有 items/page；无旧 EventBatch 顶层字段双形。"""
    meta = EventPageMeta(
        kind="event", has_more=False, next_cursor=None,
        truncated=False, snapshot_required=False)
    page = PageResult(items=("raw-event",), page=meta)
    assert page.items == ("raw-event",) and page.page is meta
    for legacy in ("events", "next_cursor", "truncated",
                   "snapshot_required", "has_more", "max_bytes"):
        assert not hasattr(page, legacy), legacy
    print("✅ EventPage 无旧 EventBatch 顶层双形字段")


def test_entity_page_result_has_no_legacy_top_level_fields() -> None:
    """Entity 页只有 items/page；无旧 sessions/turns/steps/depth 顶层双形。"""
    meta = SessionPageMeta(
        kind="entity", has_more=False, next_cursor=None,
        view="all", total_known=1, total=1)
    page = PageResult(items=("row",), page=meta)
    assert page.items == ("row",) and page.page is meta
    for legacy in ("sessions", "turns", "steps", "depth", "total_known",
                   "next_before_turn_id", "next_before_step_id",
                   "next_before_seq", "max_bytes"):
        assert not hasattr(page, legacy), legacy
    assert _field_names(page.page.__class__) == (
        "kind", "has_more", "next_cursor", "total", "view", "total_known",
        "skipped", "legacy_ids", "errors")
    print("✅ Entity PageResult 无旧顶层双形字段")


def test_legacy_page_dtos_removed() -> None:
    """P4：旧 Page DTO/alias 已删除，无公共导出/双形/兼容层。"""
    modules = (
        "deeparche.product.api",
        "deeparche.product.api.display",
        "deeparche.product.harness",
        "deeparche.product.harness.contracts",
        "deeparche.product.harness.state_access",
    )
    for module_name in modules:
        module = importlib.import_module(module_name)
        for legacy in _LEGACY_PAGE_NAMES:
            assert not hasattr(module, legacy), (module_name, legacy)
            if module_name.endswith(("api", "harness")):
                exported = getattr(module, "__all__", ())
                assert legacy not in exported, (module_name, legacy)
    from deeparche.product.orch import transcript_view
    assert not hasattr(transcript_view, "DISPLAY_FIELD_MAX_BYTES")
    assert not hasattr(transcript_view, "DISPLAY_PAGE_MAX_BYTES")
    assert not hasattr(transcript_view, "page_max_bytes")
    print("✅ 旧 Page DTO 已删除（无 alias/双形/公共导出）")


def main() -> int:
    setup_stdout()
    tests = [
        test_page_kind_and_cursor_validation,
        test_page_meta_cursor_and_total_invariants,
        test_page_result_immutable_and_order_preserved,
        test_interaction_limit_bounds_and_direction,
        test_interaction_page_meta_structure,
        test_entity_event_limit_positive_integers,
        test_no_byte_budget_fields_or_page_budget_type,
        test_interaction_unit_integrity,
        test_non_page_views_have_no_cursor_or_limit,
        test_typed_entity_meta_shapes,
        test_typed_event_meta_shapes,
        test_event_page_result_has_no_legacy_batch_fields,
        test_entity_page_result_has_no_legacy_top_level_fields,
        test_legacy_page_dtos_removed,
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
        print(f"\n分页 v2 契约: {len(tests) - failed}/{len(tests)} 通过，"
              f"{failed} 失败")
        return 1
    print(f"\n分页 v2 契约全部通过 ✅（{len(tests)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
