"""
CLI 显示模式状态（B3 2026-09-12——跨模块单源）。

/display 命令修改显示模式；渲染器构造与任务分派读取。此前为 main 模块级
全局（CLI 拆分后跨模块 `from ... import DISPLAY_MODE` 会得到导入期副本——
必须经本模块属性/函数读取，保证 /display 即时生效）。
"""

from __future__ import annotations

DEFAULT_PREVIEW_LINES = 3

# 显示模式词表（**单源**，2026-10-03）：命令校验（repl 的 `/display`）与补全候选
# （`command_args` 的 display_modes 数据）都取本常量——此前词表在补全器里另写
# 一份，改成"补全搬走"就是把漂移换了个位置。
DISPLAY_MODES: tuple[str, ...] = ("compact", "normal", "verbose")

# 显示模式（"compact" | "normal" | "verbose"）
DISPLAY_MODE = "normal"
PREVIEW_LINES = DEFAULT_PREVIEW_LINES


#: 预览行数（档位 → 行数）——**单源映射**（C7 2026-10-16）：渲染器
#: （`renderer.DisplayRenderer.tool_result`）与 `/display` 展示都取本函数。
#: 此前映射逻辑只存在于 `set_display_mode`，而渲染器用**自己的模块常量**
#: ⇒ 构造 `DisplayRenderer(display_mode="compact")` 时预览行数不生效
#: （实例属性与模块全局**不同步**——同一事实两路状态）。
#: 未知档位 ⇒ `DEFAULT_PREVIEW_LINES`（= "回 normal"）。
PREVIEW_LINES_BY_MODE = {
    "compact": 1,
    "verbose": 999,
}


def preview_lines_for(mode: str) -> int:
    """给定档位 → 工具结果预览行数（**单源**）。未知档位 ⇒ 默认（回 normal）。"""
    return PREVIEW_LINES_BY_MODE.get(mode, DEFAULT_PREVIEW_LINES)


def set_display_mode(mode: str) -> None:
    """设置显示模式（**未知值回 normal**——与 `preview_lines_for` 同源）。

    C7（2026-10-16）：此前 docstring 承诺"未知值回 normal"但**未实现**
    （未知值只改 `DISPLAY_MODE`、`PREVIEW_LINES` 保持旧值）。
    """
    global DISPLAY_MODE, PREVIEW_LINES
    DISPLAY_MODE = mode if mode in DISPLAY_MODES else "normal"
    PREVIEW_LINES = preview_lines_for(DISPLAY_MODE)


def apply_command(args: str) -> tuple[bool, str]:
    """执行 `/display` 参数（REPL 本地命令的**唯一判定/文案源**）。

    A2（2026-11-30）：无参 = 显示当前模式（成功）；`compact|normal|verbose`
    单参数 = 切换（成功）；其它（未知档位/多余参数，含 `status`）= 可见错误，
    且**不改变**当前模式（不再静默显示当前）。

    返回 `(ok, 文本)`；文本不含 ANSI 颜色，由调用方按 `ok` 着色。
    """
    words = str(args or "").split()
    if not words:
        return True, (f"  当前模式: {DISPLAY_MODE}"
                      f" (预览 {PREVIEW_LINES} 行)\n"
                      "  用法: /display compact|normal|verbose")
    if len(words) == 1 and words[0] in DISPLAY_MODES:
        mode = words[0]
        set_display_mode(mode)
        return True, (f"  显示模式: {mode}"
                      f" (预览 {preview_lines_for(mode)} 行)")
    return False, (f"  未知显示模式: {' '.join(words)}（当前模式保持 "
                   f"{DISPLAY_MODE}）\n"
                   "  用法: /display compact|normal|verbose")
