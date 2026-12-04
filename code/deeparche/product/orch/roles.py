"""存储 role 词表（**产品自持**——2026-10-17）。

为什么在本层
------------
底座（`core` / `orch`）只提供**机制**，不持有 role 词表：

- `core/context.build_messages`：只序列化**协议** role（`TURN_ROLES`），
  未映射即报错（fail-loud，出网边界兜底）；
- 协议 role 只进入 EventLog 投影；展示层不重建 Context，
  非协议 role 不进模型视图（底座不解释其语义）；

⇒ "哪些内部 role 存在、各是什么语义"属**产品**。本模块是产品侧**唯一**的
role 词表与消息形状来源（实时落盘 / WAL / 渲染共用同一实现）。

协议冲突（**新增内部 role 前必查**）
-----------------------------------
内部 role 名**不得**与 LLM 协议已占用名相交（否则协议解析歧义）。
占用名登记在 `core.context.PROTOCOL_RESERVED_NAMES`；自检见
`assert_no_protocol_conflict`（装配期调用——冲突**必须可见**）。
"""

from __future__ import annotations

from typing import Any

from deeparche.core.context import PROTOCOL_RESERVED_NAMES
from deeparche.orch.messages import stamp_message

#: 命令记录 role —— **模型不可见**（非协议 role，不进入 EventLog 投影）。
COMMAND_ROLE = "command"

#: 命令记录 kind（两条：命令本身 / 其输出；由 `call_id` 配对）。
#: 对齐 `assistant.tool_calls` ↔ `tool` 结果的既有粒度：调用与结果分离，
#: 长输出不污染命令本身。
COMMAND_KINDS = ("input", "output")

#: **通用内部记录** role —— 用户可见、**模型不可见**（2026-10-17 用户裁定：
#: "标题播报属于给用户看的，模型不可见"）。与 `COMMAND_ROLE` 同族（均非协议
#: role ⇒ 底座通用跳过）；`COMMAND_ROLE` 是命令专用（用户裁定），本 role 是
#: 其余内部事件的**通用路线**。
INTERNAL_ROLE = "internal"

#: 内部记录 kind（取值域——新增即登记）。
INTERNAL_KINDS = ("title", "approval", "cost", "continuation", "compaction")

#: 系统通知的判别字段：通知存 `role="user"`（**模型必须可见**——工具面变了
#: 模型不能继续用旧工具名）＋本字段标注来源类别 ⇒ 回退点 / 自动命名 / 渲染
#: 按它排除"这不是真人发言"。kind 取值自持于 `system_notice.KINDS`。
NOTICE_KIND_FIELD = "kind"

#: 内部 role 词表（新增即登记于此——冲突自检据此）。
INTERNAL_ROLES = (COMMAND_ROLE, INTERNAL_ROLE)

#: 回合边界展示行的**通道前缀**（`flush_turn_boundary` 返回的 `kind`）：
#: 带此前缀 = **内部记录**（用户可见、模型不可见）⇒ 展示层走 `internal` 样式；
#: 不带 = 系统通知（模型可见）⇒ 走 `notice` 样式并**剥壳**。
#: 单点判定见 `product.cli.renderer.render_boundary_line`。
BOUNDARY_INTERNAL_PREFIX = "internal:"


def assert_no_protocol_conflict() -> None:
    """内部 role 与协议占用名**零相交**（装配/自检调用——冲突必须可见）。

    Raises:
        ValueError: 存在相交（新增 role 名与协议 role/内容块名撞名）
    """
    clash = set(INTERNAL_ROLES) & PROTOCOL_RESERVED_NAMES
    if clash:
        raise ValueError(
            f"内部 role 与 LLM 协议占用名冲突：{sorted(clash)}——"
            f"换名（协议占用见 core.context.PROTOCOL_RESERVED_NAMES）")


def command_message(kind: str, content: str, *, command_name: str = "",
                    arg: str = "", call_id: str = "") -> dict:
    """命令记录消息（**形状单源**——实时落盘 / WAL / 渲染共用）。

    Args:
        kind: `input`（命令本身）/ `output`（其输出）
        content: 命令文本或输出正文
        command_name: 命令名（如 `/revert`——`kind=input` 时有意义）
        arg: 命令参数原文
        call_id: 配对标识（`input` 与 `output` 由它配对）

    Returns:
        存储消息 dict（`role=COMMAND_ROLE` + `stamp_message` 的 ts/id）
    """
    if kind not in COMMAND_KINDS:
        raise ValueError(f"未知命令 kind={kind!r}（合法：{COMMAND_KINDS}）")
    msg: dict[str, Any] = {"role": COMMAND_ROLE, "kind": kind,
                           "content": content or ""}
    if command_name:
        msg["command_name"] = command_name
    if arg:
        msg["arg"] = arg
    if call_id:
        msg["call_id"] = call_id
    return stamp_message(msg)


def notice_message(kind: str, text: str) -> dict:
    """系统通知消息（**形状单源**——注入 / 落盘 / 渲染共用）。

    `content` 存**模型面向形态**（含 `<system_notice …>` 包裹）：该包裹是
    "这是通知不是用户发言"的判别标记（认知偏差修复），模型侧**必须**看到；
    存储直接存该形态 ⇒ 与模型所见一致。展示层按 `kind` 渲染并 `unwrap` 剥壳。
    """
    from deeparche.product.orch.system_notice import wrap

    return stamp_message({"role": "user", NOTICE_KIND_FIELD: str(kind or ""),
                          "content": wrap(kind, text)})


def internal_message(kind: str, text: str, **extra: Any) -> dict:
    """内部记录消息（**用户可见、模型不可见**——形状单源）。

    `role=INTERNAL_ROLE` 是**非协议 role** ⇒ EventLog 投影通用跳过
    ⇒ 不进模型上下文（P2）；渲染按 `kind` 分流 ⇒ **记录即用户可见**（P1）。

    Args:
        kind: 事件类别（`title` / `approval` / `cost`——`INTERNAL_KINDS`）
        text: 展示正文（一行摘要）
        extra: 附加结构化字段（并入落盘记录——事后可精确断言）
    """
    if kind not in INTERNAL_KINDS:
        raise ValueError(
            f"未知内部记录 kind={kind!r}（合法：{INTERNAL_KINDS}）")
    msg: dict[str, Any] = {"role": INTERNAL_ROLE, "kind": kind,
                           "content": text or ""}
    msg.update(extra)
    return stamp_message(msg)


__all__ = [
    "COMMAND_ROLE", "COMMAND_KINDS", "INTERNAL_ROLE", "INTERNAL_KINDS",
    "INTERNAL_ROLES", "NOTICE_KIND_FIELD", "assert_no_protocol_conflict",
    "command_message", "internal_message", "notice_message",
]
