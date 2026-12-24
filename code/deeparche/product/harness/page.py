"""分页 v2 page kernel（PLAN-000476 P0 / PROP-000118；内部单源）。

本模块只定义**页面族与契约类型**，不读取事件/会话，也不改变任何现有
公开端点：

- 页面族 `PageKind`：`entity` / `event` / `interaction`；
- 统一返回 `PageResult[T, M]`：`items` 是稳定有序序列的本页切片，
  `page` 是该页面族的 typed `PageMeta`（不是扁平 universal page）；
- 游标 `PageCursor` 只指向边界（keyset / seq / unit / turn / step），
  不表达 offset；
- 请求按页面族分离：`EntityPageRequest` / `EventPageRequest` /
  `InteractionPageRequest`；三族的 `limit` 都表示**本页最小颗粒数**：
  实体行 / 原始事件 / `InteractionUnit`；
- `InteractionPageRequest.limit` 默认 20、范围 1..100；单 unit 多大都
  完整返回，本模块不引入 `max_bytes` / `PageBudget` / 8 MiB 页预算；
- 非分页集合不是 Page：`BoundedView` / `CompletionView` / `MetadataView`
  没有 cursor/limit，且不接受 `limit=0/None` 表示无界全量。

P0 只新增本模块与契约测试；旧页 DTO 与公开端点保持原行为，等后续阶段
按 PLAN-000476 迁移。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, Literal, TypeVar

from deeparche.product.orch.transcript_view import (
    INTERACTION_PAGE_DEFAULT_LIMIT,
    INTERACTION_PAGE_MAX_LIMIT,
    INTERACTION_PAGE_MIN_LIMIT,
)

if TYPE_CHECKING:
    from deeparche.product.harness.contracts import SessionSkipInfo

__all__ = [
    "BoundedView",
    "CURSOR_KINDS",
    "CompletionView",
    "CostPageMeta",
    "CursorKind",
    "EntityPageMeta",
    "EntityPageRequest",
    "EventPageMeta",
    "EventPageRequest",
    "INTERACTION_PAGE_DEFAULT_LIMIT",
    "INTERACTION_PAGE_MAX_LIMIT",
    "INTERACTION_PAGE_MIN_LIMIT",
    "InteractionPageMeta",
    "InteractionPageRequest",
    "InteractionUnit",
    "MetadataView",
    "PAGE_DIRECTIONS",
    "PAGE_KINDS",
    "PageCursor",
    "PageDirection",
    "PageKind",
    "PageMeta",
    "PageResult",
    "QueuePageMeta",
    "SessionPageMeta",
]

#: 页面族：metadata 不是 Page（见 `MetadataView`）。
PageKind = Literal["entity", "event", "interaction"]
PAGE_KINDS: frozenset[str] = frozenset({"entity", "event", "interaction"})

#: 游标边界类型（不是 offset）：实体 keyset / 事件 seq / 交互 unit /
#: cost turn / cost step。
CursorKind = Literal["keyset", "seq", "unit", "turn", "step"]
CURSOR_KINDS: frozenset[str] = frozenset(
    {"keyset", "seq", "unit", "turn", "step"})

#: 请求方向：backward = 更旧，forward = 更新。
PageDirection = Literal["forward", "backward"]
PAGE_DIRECTIONS: frozenset[str] = frozenset({"forward", "backward"})


def _require_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(
            f"{name} 必须是 bool，实际 {type(value).__name__}: {value!r}")
    return value


def _require_str(name: str, value: object, *, non_empty: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(
            f"{name} 必须是 str，实际 {type(value).__name__}: {value!r}")
    if non_empty and not value:
        raise ValueError(f"{name} 不能为空")
    return value


def _require_int(name: str, value: object, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{name} 必须是 int，实际 {type(value).__name__}: {value!r}")
    if value < minimum:
        raise ValueError(f"{name} 必须 >= {minimum}，实际 {value}")
    return value


@dataclass(frozen=True)
class PageCursor:
    """typed 分页游标（只指向边界，不允许 offset）。

    `kind` 决定 `value` 的含义：`keyset` 是不透明非空字符串；`seq` /
    `unit` / `turn` / `step` 是非负整数边界。`direction` 与请求方向同源，
    用于声明该游标继续翻页的方向。
    """

    kind: CursorKind
    value: str | int
    direction: PageDirection

    def __post_init__(self) -> None:
        if self.kind not in CURSOR_KINDS:
            raise ValueError(
                f"PageCursor.kind 必须是 {sorted(CURSOR_KINDS)} 之一，"
                f"实际 {self.kind!r}")
        if self.direction not in PAGE_DIRECTIONS:
            raise ValueError(
                f"PageCursor.direction 必须是 {sorted(PAGE_DIRECTIONS)} 之一，"
                f"实际 {self.direction!r}")
        if self.kind == "keyset":
            _require_str("PageCursor.value", self.value, non_empty=True)
            return
        _require_int("PageCursor.value", self.value, minimum=0)


@dataclass(frozen=True)
class PageMeta:
    """页面元数据基类（typed meta 子类承载各页面族自己的字段）。

    `has_more` 是“请求方向上还有下一页”；`next_cursor` 是继续同方向的
    唯一下一页游标，因此 `has_more=True` 必须携带游标，
    `has_more=False` 不得携带游标。`total` 是已知总数；未知为 None，
    不伪造。
    """

    kind: PageKind
    has_more: bool
    next_cursor: PageCursor | None
    total: int | None = None

    def __post_init__(self) -> None:
        if self.kind not in PAGE_KINDS:
            raise ValueError(
                f"PageMeta.kind 必须是 {sorted(PAGE_KINDS)} 之一，"
                f"实际 {self.kind!r}")
        _require_bool("PageMeta.has_more", self.has_more)
        if self.next_cursor is not None and not isinstance(
                self.next_cursor, PageCursor):
            raise ValueError(
                "PageMeta.next_cursor 必须是 PageCursor 或 None，"
                f"实际 {type(self.next_cursor).__name__}")
        if self.has_more and self.next_cursor is None:
            raise ValueError("PageMeta.has_more=True 必须携带 next_cursor")
        if not self.has_more and self.next_cursor is not None:
            raise ValueError("PageMeta.has_more=False 不得携带 next_cursor")
        if self.total is not None:
            _require_int("PageMeta.total", self.total, minimum=0)


T = TypeVar("T")
M = TypeVar("M", bound=PageMeta)


@dataclass(frozen=True)
class PageResult(Generic[T, M]):
    """统一分页返回：本页不可分对象 + typed PageMeta。

    `items` 必须是 tuple（保持顺序且不可变），`page` 必须是 `PageMeta`
    子类；`page.total` 若已知，不能小于本页 `items` 数。
    """

    items: tuple[T, ...]
    page: M

    def __post_init__(self) -> None:
        if not isinstance(self.items, tuple):
            raise ValueError(
                "PageResult.items 必须是 tuple，"
                f"实际 {type(self.items).__name__}")
        if not isinstance(self.page, PageMeta):
            raise ValueError(
                "PageResult.page 必须是 PageMeta（typed meta 子类），"
                f"实际 {type(self.page).__name__}")
        if self.page.total is not None and self.page.total < len(self.items):
            raise ValueError(
                "PageResult.page.total 不能小于本页 items 数，"
                f"total={self.page.total} items={len(self.items)}")


@dataclass(frozen=True)
class EventPageMeta(PageMeta):
    """事件页 meta（kind 固定 event；保留游标越界与快照信号）。

    `items` 是原始事件（完整 payload）；`limit` 是原始事件数。`truncated`
    表示请求游标早于日志最早 seq（游标越界信号，与展示字段裁切无关）；
    `snapshot_required` 是请求方需要重建快照的信号。二者都不改变事件
    内容，也不引入字节预算。
    """

    truncated: bool = False
    snapshot_required: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.kind != "event":
            raise ValueError(
                "EventPageMeta.kind 必须为 'event'，"
                f"实际 {self.kind!r}")
        _require_bool("EventPageMeta.truncated", self.truncated)
        _require_bool(
            "EventPageMeta.snapshot_required", self.snapshot_required)


@dataclass(frozen=True)
class InteractionPageMeta(PageMeta):
    """交互页 meta（kind 固定 interaction；方向化游标与页级投影）。

    `items` 是 `InteractionUnit`；`limit` 是 unit 数（默认 20，最大 100）。
    `direction` 与请求同源：backward 时 `has_more` 表示仍有更旧 unit，
    forward 时表示仍有更新 unit。`tool_timings` / `compaction_operations`
    是页级只读投影（与 Snapshot.state 同源），不引入字节预算。
    """

    direction: PageDirection = "backward"
    view_epoch: int = 0
    tool_timings: tuple[Mapping, ...] = ()
    compaction_operations: tuple[Mapping, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.kind != "interaction":
            raise ValueError(
                "InteractionPageMeta.kind 必须为 'interaction'，"
                f"实际 {self.kind!r}")
        if self.direction not in PAGE_DIRECTIONS:
            raise ValueError(
                "InteractionPageMeta.direction 必须是 "
                f"{sorted(PAGE_DIRECTIONS)} 之一，实际 {self.direction!r}")
        _require_int(
            "InteractionPageMeta.view_epoch", self.view_epoch, minimum=0)
        if not isinstance(self.tool_timings, tuple):
            raise ValueError(
                "InteractionPageMeta.tool_timings 必须是 tuple，"
                f"实际 {type(self.tool_timings).__name__}")
        if not isinstance(self.compaction_operations, tuple):
            raise ValueError(
                "InteractionPageMeta.compaction_operations 必须是 tuple，"
                f"实际 {type(self.compaction_operations).__name__}")


@dataclass(frozen=True)
class EntityPageMeta(PageMeta):
    """实体页 meta（kind 固定 entity；无额外字段）。"""

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.kind != "entity":
            raise ValueError(
                "EntityPageMeta.kind 必须为 'entity'，"
                f"实际 {self.kind!r}")


@dataclass(frozen=True)
class SessionPageMeta(EntityPageMeta):
    """会话实体页 meta（保留视图过滤与扫描诊断；total=total_known）。"""

    view: str = ""
    total_known: int = 0
    skipped: tuple[SessionSkipInfo, ...] = ()
    legacy_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        _require_str("SessionPageMeta.view", self.view, non_empty=False)
        _require_int(
            "SessionPageMeta.total_known", self.total_known, minimum=0)
        if self.total is not None and self.total != self.total_known:
            raise ValueError(
                "SessionPageMeta.total 必须等于 total_known，"
                f"total={self.total} total_known={self.total_known}")
        if not isinstance(self.skipped, tuple):
            raise ValueError(
                "SessionPageMeta.skipped 必须是 tuple，"
                f"实际 {type(self.skipped).__name__}")
        if not isinstance(self.legacy_ids, tuple):
            raise ValueError(
                "SessionPageMeta.legacy_ids 必须是 tuple，"
                f"实际 {type(self.legacy_ids).__name__}")
        if not isinstance(self.errors, tuple):
            raise ValueError(
                "SessionPageMeta.errors 必须是 tuple，"
                f"实际 {type(self.errors).__name__}")


@dataclass(frozen=True)
class QueuePageMeta(EntityPageMeta):
    """队列实体页 meta（depth = 精确 pending 总数；total=depth）。"""

    depth: int = 0

    def __post_init__(self) -> None:
        super().__post_init__()
        _require_int("QueuePageMeta.depth", self.depth, minimum=0)
        if self.total is not None and self.total != self.depth:
            raise ValueError(
                "QueuePageMeta.total 必须等于 depth，"
                f"total={self.total} depth={self.depth}")


@dataclass(frozen=True)
class CostPageMeta(EntityPageMeta):
    """成本实体页 meta（turns/steps 共用；diagnostics/partial/source 保留）。"""

    schema: int | None = None
    session_id: str = ""
    owner: str = "main"
    source: str = "derived"
    diagnostics: tuple[dict, ...] = ()
    partial: dict | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.schema is not None:
            _require_int("CostPageMeta.schema", self.schema, minimum=1)
        _require_str("CostPageMeta.session_id", self.session_id,
                     non_empty=False)
        _require_str("CostPageMeta.owner", self.owner, non_empty=False)
        _require_str("CostPageMeta.source", self.source, non_empty=False)
        if not isinstance(self.diagnostics, tuple):
            raise ValueError(
                "CostPageMeta.diagnostics 必须是 tuple，"
                f"实际 {type(self.diagnostics).__name__}")
        if self.partial is not None and not isinstance(self.partial, dict):
            raise ValueError(
                "CostPageMeta.partial 必须是 dict 或 None，"
                f"实际 {type(self.partial).__name__}")


@dataclass(frozen=True)
class InteractionUnit:
    """一条不可拆的交互单元（用户轮次锚定；允许 user-only/partial/control-only）。

    `records` 是本 unit 的完整可见记录（不拆 tool_call/tool_result、
    不拆 control/notice/compaction、不跨 reset/revert/branch）；本模块只
    校验结构完整性，不重新定义投影语义。
    """

    start_event_id: str
    end_event_id: str
    start_seq: int
    end_seq: int
    records: tuple[Mapping, ...]

    def __post_init__(self) -> None:
        _require_str(
            "InteractionUnit.start_event_id", self.start_event_id,
            non_empty=True)
        _require_str(
            "InteractionUnit.end_event_id", self.end_event_id,
            non_empty=True)
        _require_int(
            "InteractionUnit.start_seq", self.start_seq, minimum=0)
        _require_int("InteractionUnit.end_seq", self.end_seq, minimum=0)
        if self.start_seq > self.end_seq:
            raise ValueError(
                "InteractionUnit.start_seq 不能大于 end_seq，"
                f"实际 {self.start_seq} > {self.end_seq}")
        if not isinstance(self.records, tuple):
            raise ValueError(
                "InteractionUnit.records 必须是 tuple，"
                f"实际 {type(self.records).__name__}")
        if not self.records:
            raise ValueError("InteractionUnit.records 不能为空")
        for index, record in enumerate(self.records):
            if not isinstance(record, Mapping):
                raise ValueError(
                    f"InteractionUnit.records[{index}] 必须是 Mapping，"
                    f"实际 {type(record).__name__}")


@dataclass(frozen=True)
class EntityPageRequest:
    """实体页请求：`limit` = 实体行数（正整数；不是字节数）。"""

    limit: int
    cursor: PageCursor | None = None

    def __post_init__(self) -> None:
        _require_int("EntityPageRequest.limit", self.limit, minimum=1)
        if self.cursor is not None and not isinstance(
                self.cursor, PageCursor):
            raise ValueError(
                "EntityPageRequest.cursor 必须是 PageCursor 或 None，"
                f"实际 {type(self.cursor).__name__}")


@dataclass(frozen=True)
class EventPageRequest:
    """事件页请求：`limit` = 原始事件数（正整数；不是字节数）。"""

    limit: int
    cursor: PageCursor | None = None

    def __post_init__(self) -> None:
        _require_int("EventPageRequest.limit", self.limit, minimum=1)
        if self.cursor is not None and not isinstance(
                self.cursor, PageCursor):
            raise ValueError(
                "EventPageRequest.cursor 必须是 PageCursor 或 None，"
                f"实际 {type(self.cursor).__name__}")


@dataclass(frozen=True)
class InteractionPageRequest:
    """交互页请求：`limit` = `InteractionUnit` 数（默认 20，范围 1..100）。

    本请求没有 `max_bytes` / 页预算字段；单 unit 无论多大都完整返回，
    响应字节/流/压缩由 transport 负责。
    """

    direction: PageDirection = "backward"
    cursor: PageCursor | None = None
    limit: int = INTERACTION_PAGE_DEFAULT_LIMIT

    def __post_init__(self) -> None:
        if self.direction not in PAGE_DIRECTIONS:
            raise ValueError(
                "InteractionPageRequest.direction 必须是 "
                f"{sorted(PAGE_DIRECTIONS)} 之一，实际 {self.direction!r}")
        if self.cursor is not None and not isinstance(
                self.cursor, PageCursor):
            raise ValueError(
                "InteractionPageRequest.cursor 必须是 PageCursor 或 None，"
                f"实际 {type(self.cursor).__name__}")
        _require_int(
            "InteractionPageRequest.limit", self.limit,
            minimum=INTERACTION_PAGE_MIN_LIMIT)
        if self.limit > INTERACTION_PAGE_MAX_LIMIT:
            raise ValueError(
                "InteractionPageRequest.limit 不能超过 "
                f"{INTERACTION_PAGE_MAX_LIMIT}，实际 {self.limit}")


@dataclass(frozen=True)
class BoundedView(Generic[T]):
    """有已知硬上限的完整集合（不是 Page：无 cursor / 无 limit 参数）。

    `bound` 是集合的硬上限，`len(items)` 不得超过它；`total` 是已知总数
    且不得小于本视图条目数；`complete=True` 表示视图即完整集合，此时
    `total` 必须等于 `len(items)`。
    """

    items: tuple[T, ...]
    total: int
    complete: bool
    bound: int

    def __post_init__(self) -> None:
        if not isinstance(self.items, tuple):
            raise ValueError(
                "BoundedView.items 必须是 tuple，"
                f"实际 {type(self.items).__name__}")
        _require_int("BoundedView.total", self.total, minimum=0)
        _require_bool("BoundedView.complete", self.complete)
        _require_int("BoundedView.bound", self.bound, minimum=1)
        if len(self.items) > self.bound:
            raise ValueError(
                "BoundedView.items 数量不能超过 bound，"
                f"items={len(self.items)} bound={self.bound}")
        if self.total < len(self.items):
            raise ValueError(
                "BoundedView.total 不能小于 items 数，"
                f"total={self.total} items={len(self.items)}")
        if self.complete and self.total != len(self.items):
            raise ValueError(
                "BoundedView.complete=True 时 total 必须等于 items 数，"
                f"total={self.total} items={len(self.items)}")
        if not self.complete and self.total <= len(self.items):
            raise ValueError(
                "BoundedView.complete=False 时 total 必须大于 items 数，"
                f"total={self.total} items={len(self.items)}")


@dataclass(frozen=True)
class CompletionView(Generic[T]):
    """补全/候选集合（不是 Page：无 cursor，不套 PageResult）。

    `mode` 声明候选生成方式（如 complete / prefix / position）；`prefix`
    是过滤前缀，`position` 是输入光标位置（无则为 None）。候选集合需要
    完整或按前缀/位置过滤，不是稳定切片。
    """

    items: tuple[T, ...]
    mode: str
    prefix: str = ""
    position: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.items, tuple):
            raise ValueError(
                "CompletionView.items 必须是 tuple，"
                f"实际 {type(self.items).__name__}")
        _require_str("CompletionView.mode", self.mode, non_empty=True)
        _require_str("CompletionView.prefix", self.prefix, non_empty=False)
        if self.position is not None:
            _require_int(
                "CompletionView.position", self.position, minimum=0)


@dataclass(frozen=True)
class MetadataView(Generic[T]):
    """元数据小集合（不是 Page：无 cursor / 无 limit）。

    视图即完整元数据列表，`total` 必须等于 `items` 数；若未来出现无界
    增长，必须先定义新的硬上限或转为 EntityPage，不得用 `limit=0/None`
    静默变成无界列表。
    """

    items: tuple[T, ...]
    total: int

    def __post_init__(self) -> None:
        if not isinstance(self.items, tuple):
            raise ValueError(
                "MetadataView.items 必须是 tuple，"
                f"实际 {type(self.items).__name__}")
        _require_int("MetadataView.total", self.total, minimum=0)
        if self.total != len(self.items):
            raise ValueError(
                "MetadataView.total 必须等于 items 数（不是分页视图），"
                f"total={self.total} items={len(self.items)}")
