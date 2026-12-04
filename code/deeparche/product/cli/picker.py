"""
可复用交互式选择器

对齐 Kilo DialogSelect 的生产级接口：传入选项数组即可渲染，
内置方向键选择、数字快捷选择、输入过滤；非 tty 自动回退编号输入。

用法：
    from deeparche.product.cli.picker import SelectOption, interactive_select

    value = interactive_select(
        "选择会话",
        [
            SelectOption(title="07-31 22:23 重构 revert", value="ses_xxx", footer="23 msgs"),
            SelectOption(title="07-30 09:12 调研", value="ses_yyy"),
        ],
    )
    # value = 选中项的 value；用户取消返回 None

特性：
- ↑/↓/j/k 移动，Enter 确认，Esc/Ctrl+C 取消
- 数字键 1-9 直接选中（过滤为空时）
- 输入字符过滤（不区分大小写，匹配 title），Backspace 删除，Ctrl+U 清空
- 多列网格布局（ls 式列排序，中文宽度感知）：选项再多也整体可见，行级滚动跟随选中
- 当前选中项详情（footer）显示在 filter 行尾部
- 非 tty 环境自动回退：打印编号列表 + 输入编号
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Sequence

# ANSI 颜色（单源——cli/colors.py；此处 re-export 保持既有 import 路径兼容）
from deeparche.product.cli.colors import DIM, YELLOW, RESET


@dataclass(frozen=True)
class SelectOption:
    """选择器条目（对齐 Kilo DialogSelectOption：title/value/footer）。

    后续扩展字段（gutter 图标、分组等）在此添加，不影响已有调用方。
    """

    title: str
    value: str
    footer: str = ""


def interactive_select(
    title: str,
    options: Sequence[SelectOption],
    *,
    hint: str = "↑↓ 选择  回车 确认  Esc 取消",
) -> str | None:
    """交互式选择：返回选中项 value；取消返回 None。"""
    items = list(options)
    if not items:
        return None
    # 需要真实控制台（stdin+stdout 均 tty）；重定向/管道时回退编号输入
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            import prompt_toolkit  # noqa: F401
        except ImportError:
            return _fallback_picker(title, items)
        return _run_picker(title, items, hint)
    return _fallback_picker(title, items)


# ── 多列网格布局（模块级纯函数，便于测试）───────────────────────────
def _cwidth(ch: str) -> int:
    """字符显示宽度（中文等宽字符按 2 列计算）。"""
    try:
        from wcwidth import wcwidth

        return max(0, wcwidth(ch))
    except ImportError:
        return 2 if ord(ch) > 0x2E80 else 1


def _truncate(text: str, width: int) -> str:
    """按显示宽度截断（避免中文字符半截）。"""
    out: list[str] = []
    used = 0
    for ch in text:
        cw = _cwidth(ch)
        if used + cw > width:
            break
        out.append(ch)
        used += cw
    return "".join(out)


def _pad(text: str, width: int) -> str:
    """按显示宽度补齐到 width（不截断）。"""
    return text + " " * max(0, width - sum(_cwidth(c) for c in text))


def _grid_rows(
    items: list[SelectOption],
    index: int,
    max_lines: int,
    term_cols: int,
) -> list[list[tuple[str, str]]]:
    """多列网格渲染（ls 式列排序）：充分利用终端宽度，行数紧凑，
    选项再多也能整体可见；行级滚动跟随选中项。

    返回每行 = [(style, text), ...]（一行内多个 fragment 水平拼接）。
    """
    if not items:
        return [[("class:muted", "  （无匹配）")]]
    max_title = max(sum(_cwidth(c) for c in o.title) for o in items)
    col_width = max(18, min(max_title + 3, 48))
    cols = max(1, term_cols // col_width)
    rows = (len(items) + cols - 1) // cols
    start_row = max(0, min(index // cols - max_lines + 1, max(0, rows - max_lines)))
    out: list[list[tuple[str, str]]] = []
    for r in range(start_row, min(rows, start_row + max_lines)):
        line: list[tuple[str, str]] = []
        for c in range(cols):
            i = r * cols + c
            if i >= len(items):
                break
            o = items[i]
            selected = i == index
            text = (">" if selected else " ") + o.title
            line.append(("class:selected" if selected else "", _pad(_truncate(text, col_width - 1), col_width - 1)))
        out.append(line)
    return out


# ── prompt_toolkit 实现 ──────────────────────────────────────────────
def _run_picker(title: str, items: list[SelectOption], hint: str) -> str | None:
    import shutil

    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.styles import Style

    state: dict = {"index": 0, "filter": ""}
    result: list[str | None] = [None]
    term = shutil.get_terminal_size()
    max_lines = max(4, term.lines - 6)
    term_cols = max(40, term.columns)

    def visible() -> list[SelectOption]:
        f = state["filter"].lower()
        if not f:
            return items
        return [o for o in items if f in o.title.lower()]

    def clamp_index() -> None:
        n = len(visible())
        if n == 0:
            state["index"] = 0
        elif state["index"] >= n:
            state["index"] = n - 1

    def body() -> list[tuple[str, str]]:
        """多列网格 → 扁平 fragment 列表（FormattedTextControl 要求扁平结构，
        行间以 \\n 分隔）。"""
        rows = _grid_rows(visible(), state["index"], max_lines, term_cols)
        flat: list[tuple[str, str]] = []
        for i, line in enumerate(rows):
            if i > 0:
                flat.append(("", "\n"))
            flat.extend(line)
        return flat

    def sel_footer() -> str:
        """当前选中项的详情（显示在 filter 行尾部）。"""
        vis = visible()
        if vis and 0 <= state["index"] < len(vis):
            return vis[state["index"]].footer
        return ""

    kb = KeyBindings()

    @kb.add("up")
    @kb.add("k")
    def _up(_event) -> None:
        if state["index"] > 0:
            state["index"] -= 1

    @kb.add("down")
    @kb.add("j")
    def _down(_event) -> None:
        if state["index"] < len(visible()) - 1:
            state["index"] += 1

    @kb.add("enter")
    def _enter(event) -> None:
        vis = visible()
        if vis:
            result[0] = vis[state["index"]].value
        event.app.exit()

    @kb.add("escape")
    @kb.add("c-c")
    def _cancel(event) -> None:
        result[0] = None
        event.app.exit()

    @kb.add("backspace")
    def _backspace(_event) -> None:
        state["filter"] = state["filter"][:-1]
        clamp_index()

    @kb.add("c-u")
    def _clear(_event) -> None:
        state["filter"] = ""
        clamp_index()

    from prompt_toolkit.keys import Keys

    @kb.add(Keys.Any)
    def _type(event) -> None:
        ch = event.key_sequence[0].key
        if len(ch) == 1 and ch.isprintable():
            if ch.isdigit() and not state["filter"]:
                vis = visible()
                n = int(ch)
                if 1 <= n <= len(vis):
                    result[0] = vis[n - 1].value
                    event.app.exit()
                    return
            state["filter"] += ch
            clamp_index()

    app = Application(
        layout=Layout(
            HSplit(
                [
                    Window(
                        FormattedTextControl(lambda: [("class:title", title)]),
                        height=Dimension(min=1),
                        dont_extend_height=True,
                    ),
                    Window(FormattedTextControl(body), height=Dimension(min=1, max=max_lines)),
                    Window(
                        FormattedTextControl(
                            lambda: [("class:hint", "filter: " + state["filter"] + "▏")]
                            + ([("class:muted", "   " + sel_footer())] if sel_footer() else [])
                        ),
                        height=Dimension(min=1),
                        dont_extend_height=True,
                    ),
                    Window(
                        FormattedTextControl(lambda: [("class:hint", hint)]),
                        height=Dimension(min=1),
                        dont_extend_height=True,
                    ),
                ]
            )
        ),
        key_bindings=kb,
        full_screen=False,
        style=Style.from_dict(
            {
                "title": "bold",
                "selected": "bold reverse",
                "muted": "italic",
                "hint": "italic",
            }
        ),
    )
    try:
        app.run()
    except KeyboardInterrupt:
        return None
    except Exception as exc:
        # 兜底：任何终端/嵌套异常 → 降级编号列表（功能始终可用），并打印诊断信息
        print(f"{DIM}  交互选择不可用（{type(exc).__name__}: {exc}），降级为编号选择{RESET}")
        return _fallback_picker(title, items)
    return result[0]


# ── 非 tty 回退：编号列表 + 输入 ─────────────────────────────────────
def _fallback_picker(title: str, items: list[SelectOption]) -> str | None:
    print(f"{DIM}  {title}{RESET}")
    for i, o in enumerate(items, 1):
        line = f"  {i:>2}. {o.title}"
        if o.footer:
            line += f"{DIM}  [{o.footer}]{RESET}"
        print(line)
    try:
        raw = input(f"{DIM}  输入编号（回车取消）: {RESET}").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not raw:
        return None
    if raw.isdigit() and 1 <= int(raw) <= len(items):
        return items[int(raw) - 1].value
    print(f"{YELLOW}  无效编号{RESET}")
    return None
