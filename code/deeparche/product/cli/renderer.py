"""
CLI 输出显示渲染器模块

本模块提供 CLI 输出的显示渲染功能。

设计原理：
- 统一显示层：实时对话和历史恢复共享相同渲染逻辑
- 解决问题：_run_stream 和 _render_history 各自实现显示逻辑 → 维护困难
- 设计方案：所有显示操作通过此方法，_run_stream 调用增量方法，_render_history 调用批量方法

核心组件：
- DisplayRenderer：统一显示层（实时 + 历史共享）
- StatusIndicator：Braille 动画用于加载状态

使用场景：
- 实时对话显示
- 历史恢复显示
- 工具调用/结果显示
- 思考内容显示
"""

from __future__ import annotations

import os
import sys
import threading
import time
import json
from typing import Any

from deeparche.product.cli.history import OutputHistory

# ANSI 颜色（单源——cli/colors.py；此处 re-export 保持既有 import 路径兼容）
from deeparche.product.cli.colors import DIM, BOLD, CYAN, GREEN, YELLOW, RED, RESET

#: ⚠ 遗留常量（C7 2026-10-16）：预览行数**单源**已改为
#: `display_state.preview_lines_for(mode)`（本模块渲染处已改用它）。
#: 保留此名仅为兼容既有引用，**不要新增使用**。
PREVIEW_LINES = 3


class StatusIndicator:
    """等待阶段状态指示器（2026-08-18 v4——终端标题通道渲染，v5 回退）。

    架构决策（2026-08-18 最终——用户实测定调）：
    - v1-v3：共享输出流 \\r 动画——覆盖/残留（废弃）
    - v5：ANSI 底部行"悬浮"——\\x1b[999;1H 定位**触发视图滚动**（视图
      推到缓冲区末尾——恢复光标后后续输出写在视图外——主输出被破坏
      ——废弃）
    - v4 标题通道（本实现）：等待状态渲染**终端标题栏**（独立系统状态
      ——主输出流零干扰——不破坏任何输出）。conhost/WT/VS Code 消费
      （控制台宿主订阅标题）；electerm（node-pty）不转发（无显示——
      但**不影响主输出**——干净降级）。
    - Windows：ctypes.SetConsoleTitleW；POSIX：OSC 0（\\x1b]0;...\\x07）
    - 多线程旋转 + stop 恢复原标题 + 非 tty 不设置

    接口 start(text)/update(text)/stop() 不变（main 事件循环零改动）。
    """

    CHARS = "⣾⣽⣻⢿⡿⣟⣯⣷"

    def __init__(self) -> None:
        """初始化状态指示器（标题通道）。"""
        self._active = False
        self._thread: threading.Thread | None = None
        self._idx = 0
        self._text = ""
        # 非 tty（管道）不设置标题（自动化输出干净）
        self._enabled = sys.stdout.isatty()
        self._orig_title = self._get_title()

    def start(self, text: str = "") -> None:
        """启动标题动画 + 阶段表述（text 如"等待模型响应…"）。"""
        if not self._enabled:
            return
        if self._thread and self._thread.is_alive():
            self._active = False
            self._thread.join(timeout=0.15)
            self._thread = None
        self._text = text
        self._active = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def update(self, text: str) -> None:
        """切换阶段表述（动画进行中动态改文本；未启动自动启动）。"""
        self._text = text
        if not self._active:
            self.start(text)

    def stop(self) -> None:
        """停止动画并恢复原标题。"""
        self._active = False
        if self._thread:
            self._thread.join(timeout=0.15)
            self._thread = None
        if not self._enabled:
            return
        self._set_title(self._orig_title)

    def _run(self) -> None:
        """标题旋转循环（标题通道——与主输出零冲突）。"""
        while self._active:
            char = self.CHARS[self._idx % len(self.CHARS)]
            title = f"{char} {self._text}" if self._text else char
            self._set_title(title)
            self._idx += 1
            time.sleep(0.1)

    # ---- 平台标题通道 ----

    @staticmethod
    def _set_title(title: str) -> None:
        """设置终端标题（Windows SetConsoleTitleW / POSIX OSC 0）。"""
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.SetConsoleTitleW(title)
            except Exception:
                pass  # 无控制台句柄等——静默（标题不可用时无碍）
        else:
            try:
                sys.stdout.write(f"\x1b]0;{title}\x07")
                sys.stdout.flush()
            except Exception:
                pass

    @staticmethod
    def _get_title() -> str:
        """读取原标题（stop 恢复用；POSIX 无法读——返回空=清空）。"""
        if sys.platform == "win32":
            try:
                import ctypes
                buf = ctypes.create_unicode_buffer(1024)
                ctypes.windll.kernel32.GetConsoleTitleW(buf, 1024)
                return buf.value
            except Exception:
                return ""
        return ""



# ============================================================
# DisplayRenderer — 统一显示层（实时 + 历史共享）
# ============================================================

class DisplayRenderer:
    """统一显示层——实时对话和历史恢复共享相同渲染逻辑。

    解决的问题：
    - _run_stream 和 _render_history 各自实现显示逻辑 → 维护困难
    - 功能不对称（timing/verbose/cost summary 仅在实时模式）
    - 修改一处容易忘记另一处

    设计方案：
    - 所有显示操作通过此方法
    - _run_stream 调用增量方法（reasoning_delta, text_delta）
    - _render_history 调用批量方法（reasoning_full, text_full）
    - 两者最终通过相同渲染逻辑
    """

    def _record(self, *args, **kwargs):
        """历史记录守卫（2026-08-13 P2：重放渲染不记录——防重复）。"""
        if self.record_history and self.history is not None:
            self.history.add(*args, **kwargs)

    def __init__(self, *, verbose: bool = False, history: OutputHistory | None = None,
                 record_history: bool = True,
                 display_mode: str | None = None) -> None:
        """初始化显示渲染器。

        参数：
            verbose: 是否详细模式（[display].verbose / /verbose——等价 verbose 档）
            history: 输出历史
            record_history: 是否记录历史（2026-08-13 P2：/sessions resume //revert 重放
                渲染共用同一 history——重放重复记录——重放时传 False）
            display_mode: 显示模式（compact/normal/verbose）——2026-08-13
                生产就绪接线：/display 命令只写 main 模块全局（set_display_mode），
                构造时由调用方传入当前值（每次 _run_stream 新建 renderer
                即生效）；None/非法值防御回退 normal
        """
        self.verbose = verbose
        self.history = history
        self.record_history = record_history
        # M14 完整接线（2026-08-13）：/display 真正生效——预览行数按实例
        # 模式（此前实例属性只初始化一次、"normal" 恒定——命令切换零效果）
        self.display_mode = (
            display_mode if display_mode in ("compact", "normal", "verbose")
            else "normal")
        self._reasoning_started = False
        self._reasoning_chars = 0

    # ---- 用户输入 ----

    def user_input(self, text: str) -> None:
        """显示用户输入。

        参数：
            text: 用户输入文本
        """
        sys.stdout.write(f"{DIM}> {RESET}{text}\n")
        sys.stdout.flush()

    # ---- 系统通知 / 命令记录（2026-10-17 存储 role 体系）----

    @staticmethod
    def _format_system_line(label: str, kind: str, text: str) -> str:
        """系统级卡片（**格式单源**——通知/内部记录绝不混入对话文本）。

        2026-10-22：从单行 DIM 升级为带边框的独立卡片；标题/后台状态属于
        UI 状态，不是对话记录（EventLog 字节不携带任何颜色/边框信息）。
        """
        tag = f" [{kind}]" if kind else ""
        body = str(text or "").strip()
        out = f"{CYAN}  ╭─ {label}{tag} ─{'─' * 28}{RESET}\n"
        for line in (body.splitlines() or [""]):
            out += f"{CYAN}  │{RESET} {DIM}{line}{RESET}\n"
        out += f"{CYAN}  ╰{'─' * (len(label) + len(tag) + 31)}{RESET}\n"
        return out

    @staticmethod
    def format_notice(kind: str, text: str) -> str:
        """系统通知行（**模型可见**一类——用户也可见：P1）。"""
        return DisplayRenderer._format_system_line("系统通知", kind, text)

    @staticmethod
    def format_internal(kind: str, text: str) -> str:
        """内部记录行（**用户可见、模型不可见**一类——P2）。"""
        return DisplayRenderer._format_system_line("系统记录", kind, text)

    def notice(self, text: str, kind: str = "") -> None:
        """显示**系统通知**（工具面变更 / 后台结果 / 热重载 / 续跑）。

        与用户输入**区分**：此前通知伪装 `role="user"` ⇒ 用户会看到自己"说"了
        `<system_notice …>` 裸标签（2026-10-13 的妥协）。现按存储 `role`/`kind`
        判别、剥壳取正文、DIM 缩进 + 来源标签，**无 `>` 前缀**。

        参数：
            text: 通知正文（**已剥壳**——调用方经 `system_notice.unwrap`）
            kind: 来源类别（skills / mcp / background / hot_reload / …）
        """
        sys.stdout.write(self.format_notice(kind, text))
        sys.stdout.flush()

    def internal(self, text: str, kind: str = "") -> None:
        """显示**内部记录**（标题命名 / 审批结果——用户可见、**模型不可见**）。

        2026-10-17 用户裁定：这类事件**给用户看**，与"给模型看的"分开；
        此前标题命名经 `warnings.warn`（后台线程 ⇒ stderr 带线程栈行）。
        """
        sys.stdout.write(self.format_internal(kind, text))
        sys.stdout.flush()

    @staticmethod
    def boundary_text(kind: str, text: str) -> str:
        """回合边界行 → 文本（**分派单点**——对话时与重放共用同一判定）。

        带 `BOUNDARY_INTERNAL_PREFIX` ⇒ **内部记录**样式（用户可见、模型不可见）；
        否则 ⇒ **系统通知**样式（`unwrap` 剥壳——通知存模型面向形态）。
        """
        from deeparche.product.orch.roles import BOUNDARY_INTERNAL_PREFIX
        from deeparche.product.orch.system_notice import unwrap

        if kind.startswith(BOUNDARY_INTERNAL_PREFIX):
            return DisplayRenderer.format_internal(
                kind[len(BOUNDARY_INTERNAL_PREFIX):], text)
        return DisplayRenderer.format_notice(kind, unwrap(text))

    def boundary_line(self, kind: str, text: str) -> None:
        """渲染一条回合边界行（对话时；与重放同一分派逻辑）。"""
        sys.stdout.write(self.boundary_text(kind, text))
        sys.stdout.flush()

    def command_line(self, text: str) -> None:
        """显示命令行（命令记录 `kind="input"`——审计与重放）。"""
        sys.stdout.write(f"{CYAN}$ {RESET}{str(text or '').strip()}\n")
        sys.stdout.flush()

    def command_output(self, text: str) -> None:
        """显示命令输出（命令记录 `kind="output"`）。"""
        body = str(text or "").rstrip()
        if not body:
            return
        for line in body.splitlines():
            sys.stdout.write(f"{DIM}  {line}{RESET}\n")
        sys.stdout.flush()

    # ---- 思考内容 ----

    def reasoning_delta(self, text: str) -> None:
        """实时思考增量。

        参数：
            text: 思考文本增量
        """
        self._reasoning_started = True
        self._reasoning_chars += len(text)
        sys.stdout.write(f"{DIM}{text}{RESET}")
        sys.stdout.flush()

    def reasoning_full(self, text: str) -> None:
        """完整思考（用于历史恢复）。

        参数：
            text: 完整思考文本
        """
        if text:
            self._reasoning_started = True
            self._reasoning_chars = len(text)
            sys.stdout.write(f"{DIM}{text}{RESET}\n")
            self._flush_reasoning()

    def _flush_reasoning(self) -> None:
        """刷新思考摘要行（内部实现——公开入口 flush_reasoning）。"""
        if self._reasoning_started:
            self._record("reasoning", f"({self._reasoning_chars} chars)")
            sys.stdout.write(f"{DIM}  thought ({self._reasoning_chars} chars){RESET}\n")
            sys.stdout.flush()
            self._reasoning_started = False
            self._reasoning_chars = 0

    @property
    def reasoning_active(self) -> bool:
        """思考段是否进行中（公开只读——2026-09-14 P7）。

        为什么：展示消费方（consume 事件回调）需要判断是否收尾思考段；
        此前跨模块直接读私有 _reasoning_started——内部实现（字段改名/
        语义调整）会静默破坏调用方。公开属性锁定该语义。
        """
        return self._reasoning_started

    def flush_reasoning(self) -> None:
        """收尾思考段（公开接口——2026-09-14 P7）。

        转调内部 _flush_reasoning（内部方法保留——reasoning_full 与既有
        调用方零改动）；供展示消费方打印思考摘要行，避免跨模块访问私有
        成员。
        """
        self._flush_reasoning()

    # ---- 文本 ----

    def text_delta(self, delta: str, *, first_chunk: bool = False) -> None:
        """实时文本增量。

        参数：
            delta: 文本增量
            first_chunk: 是否首个块
        """
        if first_chunk:
            delta = delta.lstrip()
        if delta:
            sys.stdout.write(delta)
            sys.stdout.flush()

    def text_full(self, text: str) -> None:
        """完整文本（用于历史恢复）。

        参数：
            text: 完整文本
        """
        if text:
            sys.stdout.write(text)
            sys.stdout.write("\n")
            sys.stdout.flush()
            if self.history:
                self._record("agent_reply", text)

    # ---- 工具调用 ----

    def tool_call(self, name: str, args: dict) -> None:
        """工具调用显示（实时 + 历史共享）。

        参数：
            name: 工具名称
            args: 工具参数
        """
        args_str = json.dumps(args, ensure_ascii=False)
        # 2026-08-17（显示修正——用户实测路径被截断）：80 字符对路径类
        # 参数太激进（长图片路径 90+ 字符被截断难查）；放宽至 500——
        # 非特别长的字段显示完整；仅超长（大 JSON/长文本）截断
        if len(args_str) > 500:
            args_str = args_str[:497] + "..."
        sys.stdout.write(f"\n{CYAN}  • {name}{RESET}({DIM}{args_str}{RESET})\n")
        sys.stdout.flush()
        if self.history:
            self._record("tool_call", f"{name}({args_str})", name=name)

    # ---- 工具结果 ----

    def tool_result(self, name: str, result: str, status: str = "ok",
                    duration_ms: int | None = None,
                    error_code: str = "") -> None:
        """工具结果显示（实时 + 历史共享）。

        参数：
            name: 工具名称
            result: 工具结果
            status: 状态
            duration_ms: 统一 execution 耗时毫秒（AgentLoop 测量；None =
                未实际执行——不显示）
            error_code: 结构化错误码（2026-08-14 dsh 借鉴 ①——非空时
                以 dim 标签显示；机器路由/审计另有落库旁路）
        """
        color = GREEN if status == "ok" else RED
        label = "ok" if status == "ok" else "fail"
        lines = result.splitlines()
        duration_str = (f" {duration_ms}ms"
                        if isinstance(duration_ms, int) else "")
        code_str = f"{DIM} [{error_code}]{RESET}" if error_code else ""
        # 2026-11-13（OUT-000233 T3 / DEC-000056）：append-only CLI 不重排
        # 事件，结果行补工具名——《调用列表 + 结果列表》可按名字关联。
        name_str = f"{name} | " if name else ""

        sys.stdout.write(f"{color}  └ {name_str}{label}{RESET} | {len(lines)} lines{DIM}{duration_str}{RESET}{code_str}\n")
        self._preview_lines(lines)

        if self.history:
            self._record("tool_result", result, name=name, status=status,
                         duration_ms=duration_ms, error_code=error_code)

    # ---- 辅助方法 ----

    def _preview_lines(self, lines: list[str]) -> None:
        """工具结果预览（由 verbose 控制）。

        参数：
            lines: 行列表
        """
        # M14：三档模式（verbose 全量 / normal 3 行 / compact 1 行）；
        # [display].verbose / /verbose 等价 verbose 档
        if self.verbose or self.display_mode == "verbose":
            for line in lines:
                sys.stdout.write(f"{DIM}    {line}{RESET}\n")
        else:
            # C7（2026-10-16）：预览行数**单源**——`display_state.PREVIEW_LINES`
            # （随 `/display` 档位更新）。此前用本模块自带的常量 ⇒ **不随模式变化**
            # （`/display verbose|compact` 对工具结果预览无效——`/display` 报的是
            # `display_state` 的值，实际渲染用本模块常量 ⇒ 声明与行为不一致）。
            # C7：按**实例档位**取预览行数（单源映射）——不读模块全局
            # （全局与实例可能不同步；测试 `test_display_mode_wiring` 覆盖）
            from deeparche.product.cli.display_state import preview_lines_for
            preview = preview_lines_for(self.display_mode)
            count = min(preview, len(lines))
            for line in lines[:count]:
                sys.stdout.write(f"{DIM}    {line}{RESET}\n")
            if len(lines) > count:
                sys.stdout.write(f"{DIM}    ... ({len(lines)} lines total){RESET}\n")
        sys.stdout.flush()

    def separator(self) -> None:
        """分隔线。"""
        _print_separator()

    def error(self, text: str) -> None:
        """错误显示。

        参数：
            text: 错误文本
        """
        sys.stdout.write(f"\n{RED}  error: {text}{RESET}\n")
        sys.stdout.flush()
        if self.history:
            self._record("error", text)

    def warn(self, text: str) -> None:
        """警告显示（非致命——B2 2026-09-12 事件分级）。

        参数：
            text: 警告文本
        """
        sys.stdout.write(f"\n{YELLOW}  warn: {text}{RESET}\n")
        sys.stdout.flush()
        if self.history:
            self._record("warn", text)

    def status(self, protocol: str, elapsed: float) -> None:
        """状态栏。

        参数：
            protocol: 协议名称
            elapsed: 耗时
        """
        sys.stdout.write(f"{DIM}  [{elapsed:.1f}s | {protocol}]{RESET}\n")
        sys.stdout.flush()


def render_compaction_card(mark) -> None:
    """渲染**压缩卡片**（历史视图里的压缩点——可辨识，且**不隐藏**内容）。

    CMP-2A：卡片只读 typed `compaction` 字段（index/source/summary），不解析
    任何 XML 标签；摘要正文仍**全文可见**——它代表之前的历史，不能藏。
    """
    src = {"model": "模型摘要"}.get(mark.source, "来源未知")
    title = f"上下文压缩 #{mark.index}（{src}）"
    head = "─" * max(6, 50 - len(title))
    print(f"{DIM}  ┌─ {title} {head}{RESET}")
    if getattr(mark, "schema_status", "") == "soft_fallback":
        print(f"{DIM}  │ 结构状态: soft_fallback（原文保留，未补段）{RESET}")
    for line in (mark.body or "").splitlines() or [""]:
        print(f"{DIM}  │{RESET} {line}")
    print(f"{DIM}  └{'─' * 52}{RESET}")


def _print_separator() -> None:
    """分隔线——动态宽度。"""
    width = _get_terminal_width()
    line = "─" * (width // 2 - 2)
    sys.stdout.write(f"{DIM}  {line}{RESET}\n")
    sys.stdout.flush()


def _get_terminal_width() -> int:
    """获取终端宽度。

    返回：
        终端宽度
    """
    try:
        return os.get_terminal_size().columns
    except Exception:
        return 80
