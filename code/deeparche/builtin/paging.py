"""分页渲染小助手（builtin 共享单源——2026-09-15）。

背景（用户定稿）：清单/检索类工具必须支持**分批查看**（top/offset）——
否则模型"一次查不完 → 反复查同一段（走死路）"。三件事统一在这里：

1. 切片（`top<=0` = 不限=全部一页——默认开放）；
2. **计数头**（"共 N 个；本页 X–Y"——模型知道总量与所处位置）；
3. **续查页脚**（给出可直接复用的下一段调用参数）；页脚**保底**——预算
   受限时先裁条目、不裁页脚（对齐 file_read 的"页脚预算余量"做法）。

不做：状态、IO、业务条目渲染（条目文本由调用方格式化后传入）。
"""

from __future__ import annotations


def paginate(items: list, *, top: int = 0,
             offset: int = 0) -> tuple[list, int, int]:
    """切片。

    Args:
        items: 全量条目
        top: 本页条数（<=0 = 不限=全部一页）
        offset: 起始序号（0-based；越界收敛到总数）

    Returns:
        (本页条目, 总数, 归一化 offset)
    """
    total = len(items)
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    if offset > total:
        offset = total
    try:
        top = int(top or 0)
    except (TypeError, ValueError):
        top = 0
    if top > 0:
        return items[offset:offset + top], total, offset
    return items[offset:], total, offset


def _footer(total: int, end: int, template: str) -> str:
    """续查页脚（无剩余条目/无模板 = 空）。"""
    if not template or end >= total:
        return ""
    return "继续：" + template.format(offset=end)


def render_page(page_items: list[str], *, total: int, offset: int = 0,
                unit: str = "个", budget: int = 0,
                continue_hint: str = "",
                empty_text: str = "") -> str:
    """渲染分页文本：计数头 + 条目 + 续查页脚（页脚保底）。

    Args:
        page_items: 本页条目文本（已格式化；不含计数头/页脚）
        total: 总数
        offset: 本页起始（0-based）
        unit: 计数单位
        budget: 结果预算（字符数；0 = 不限）——超预算**先裁条目**，
            页脚与计数头保底（不被内核截断吃掉）
        continue_hint: 续查调用模板（`{offset}` 占位；空 = 无页脚）
        empty_text: 总数为 0 时的整段文本（给"如何配置"等引导）

    Returns:
        分页文本
    """
    if total == 0:
        return empty_text or f"（共 0 {unit}）"

    def _header(shown: int) -> str:
        if shown <= 0:
            return (f"（共 {total} {unit}；本页未显示——结果预算不足，"
                    f"用 offset 继续）")
        return f"（共 {total} {unit}；本页 {offset + 1}–{offset + shown}）"

    # 预算保底（2026-09-15）：按"头 + 条目 + 页脚"整包判断，先裁条目；
    # 页脚与计数头不被裁（否则内核截断会吃掉"怎么继续"——模型走死路）
    kept = list(page_items)
    truncated = False
    if budget and budget > 0:
        while kept and (
                len("\n".join([_header(len(kept))] + kept))
                + len(_footer(total, offset + len(kept), continue_hint))
                + 1) > budget:
            kept.pop()
            truncated = True
    lines = [_header(len(kept))] + kept
    if truncated:
        lines.append("（本页因结果预算截断——用 offset 继续）")
    footer = _footer(total, offset + len(kept), continue_hint)
    out = "\n".join(lines)
    return f"{out}\n{footer}" if footer else out
