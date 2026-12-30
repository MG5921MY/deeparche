"""启动台统一渲染（2026-10-20 · item 2）。

## 为什么需要

`[事实]` 此前启动台由 5 个来源、3 种机制拼出来：
`describe_config_sources`（返回行）· `render_trust_display`（返回行 + 样式注入）·
`app.py` 的 `em(...)`（语义回调）· `core/sandbox` 的 `warnings.warn`（全局格式化）·
`banner.py` 的 28 个 `print`。⇒ **没有单一启动渲染器**：改一处版面要在多处同步，
"哪一行是谁打印的"无法从结构上回答。

本模块建立**单源**：

    StartupReport（数据） → render()（纯函数） → print_startup()（唯一打印点）

- 数据生产者**只产数据、不打印**；展示改动只改本模块（版面/配色/密度）。
- **密度轴** `quiet | normal | verbose` 是渲染参数（不是三套代码）：
  `--exec`/`--task` 自动 `quiet`（不污染脚本输出）；`[display].verbose / /verbose` 展开全量清单。
- **宽度感知**（`wcwidth`——中文/emoji 不破列）；非 TTY 默认 78 列。
- **缓存零影响**：本模块只在 stdout 渲染；`core/orch` 不 import `product/cli`，
  启动台文本**不会**进入 system/framework 字节。

## 配色语义（克制——色相只给语义，明度给结构）

- 结构（标题/标签/分隔线）：DIM
- 正常值：默认亮度
- `ok`（生效/已连接/存在）：GREEN
- `warn`（降级/失败但可继续）：YELLOW
- `err`：RED
- `accent`（模型/会话/工作区等"你在哪"锚点）：CYAN

## 扩展方式（"改展示不破链"）

- 加/删一行 ⇒ 改 `build_startup_report` 的数据（或调用方传值），不动渲染。
- 改版面/配色/密度 ⇒ 只改 `render`；数据契约不变。
- 新增数据源 ⇒ 让它返回数据，由 `build_startup_report` 组装；**禁止**在源里 print。
- 测试：`test_startup_report.py` 断言语义字段（不含 ANSI）+ 纯文本 golden。
"""

from __future__ import annotations

import re
import shutil
import sys
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from wcwidth import wcswidth

from deeparche.product.cli.colors import (BOLD, CYAN, DIM, GREEN, RED, RESET,
                                          YELLOW)

#: 语义级 → ANSI（唯一配色映射；Restyle 只改这里）。
_LEVEL_STYLE = {
    "info": "",
    "dim": DIM,
    "ok": GREEN,
    "warn": YELLOW,
    "err": RED,
    "accent": CYAN,
    "bold": BOLD,
}

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: 标签列宽（含两空格缩进）——两列行的第二列起点。
_LABEL_W = 15
_COL2 = 50

#: 启动 wordmark（纯展示；改字体/文案只改这两处——**快速调整**）。
_WORDMARK_TEXT = "DeepArche"
_WORDMARK_FONT = "slant"


@dataclass(frozen=True)
class Row:
    """一行键值（可选第二列——用于 `Thinking / Pricing` 这类并排信息）。"""

    label: str
    value: str
    level: str = "info"
    label2: str = ""
    value2: str = ""


@dataclass(frozen=True)
class Section:
    """一个语义分区（RUNTIME / SANDBOX / ...）。"""

    title: str
    rows: tuple[Row, ...] = ()
    note: str = ""
    list_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class Header:
    """标题行：产品/版本 + 会话/执行 + 协议。"""

    product: str
    version: str
    session: str
    protocol: str
    mode: str = "session"          # session | exec


@dataclass(frozen=True)
class StartupReport:
    """启动台**数据**（渲染器唯一输入；调用方/测试只依赖它，不依赖 ANSI）。"""

    header: Header
    sections: tuple[Section, ...] = ()
    hints: tuple[str, ...] = ()
    wordmark: tuple[str, ...] = ()


# ============================================================
# 渲染（纯函数）
# ============================================================

def _paint(text: str, level: str, color: bool) -> str:
    code = _LEVEL_STYLE.get(level, "")
    return f"{code}{text}{RESET}" if color and code else text


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


def _w(text: str) -> int:
    width = wcswidth(_plain(text))
    return width if width >= 0 else len(_plain(text))


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _w(text))


def _row_lines(row: Row, width: int, color: bool) -> list[str]:
    """一行（必要时按**显示宽度**换行——中文/长路径不溢出）。

    两列行（`Thinking / Pricing`）不换行（值都短）；单列长值（沙箱提示 /
    工作区路径）按 `width - 标签列` 字符宽度折行，续行悬挂对齐。
    """
    if row.label2:
        line = _paint(_pad(f"  {row.label}", _LABEL_W), "dim", color)
        line += _paint(row.value, row.level, color)
        gap = max(1, _COL2 - _LABEL_W - _w(row.value))
        line += " " * gap + _paint(_pad(row.label2, 9), "dim", color)
        line += _paint(row.value2, row.level, color)
        return [line.rstrip()]

    head = _paint(_pad(f"  {row.label}", _LABEL_W), "dim", color)
    value = _paint(row.value, row.level, color)
    if _LABEL_W + _w(row.value) <= width:
        return [(head + value).rstrip()]
    chunks = _fix_cjk_breaks(_wrap_display(
        row.value, max(20, width - _LABEL_W)))
    out = [(head + _paint(chunks[0], row.level, color)).rstrip()]
    pad = " " * _LABEL_W
    for chunk in chunks[1:]:
        out.append((pad + _paint(chunk, row.level, color)).rstrip())
    return out


_TOKEN = re.compile(
    r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef][\\/]?"           # CJK/全角：逐字（可带路径分隔）
    r"|[^\s\\/\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+[\\/]?"   # 拉丁词（可带路径分隔）
    r"|[\\/]+"                                                    # 独立路径分隔（开头/交界）
    r"|\s+"                                                       # 空白
)


#: CJK 禁则处理：开括号不得留在行尾、收括号/标点不得落在行首。
_CJK_OPEN = "（【「《〈“‘"
_CJK_CLOSE = "）】」》〉”’、。，；：！？"


def _fix_cjk_breaks(lines: list[str]) -> list[str]:
    """折行后处理（禁则）：开括号移到下一行、收括号贴回上一行。"""
    out: list[str] = []
    pending = ""
    for line in lines:
        line = pending + line
        pending = ""
        if out and line and line[0] in _CJK_CLOSE:
            out[-1] += line[0]
            line = line[1:].lstrip()
            if not line:
                continue
        if line and line[-1] in _CJK_OPEN:
            pending = line[-1]
            line = line[:-1].rstrip()
        if line:
            out.append(line)
    if pending:
        if out:
            out[-1] += pending
        else:
            out.append(pending)
    return out


def _wrap_display(text: str, limit: int) -> list[str]:
    """按**显示宽度**折行：拉丁词不拆、CJK 逐字、路径在 `\\`/`/` 后断开。

    为什么不用 `textwrap`：它按**字符数**计宽——中文/emoji 每字 2 列，会溢出；
    且会在英文单词/路径中间硬切（实测 `SubprocessSandb|ox`、`deeparc|he`）。
    """
    lines: list[str] = []
    current, current_w = "", 0
    for token in _TOKEN.findall(text):
        if token.isspace():
            if current:
                current += token
                current_w += _w(token)
            continue
        token_w = _w(token)
        if current and current_w + token_w > limit:
            lines.append(current.rstrip())
            current, current_w = "", 0
        if token_w > limit:                     # 超长单词：按显示宽度硬折
            for ch in token:
                cw = _w(ch) or 1
                if current and current_w + cw > limit:
                    lines.append(current.rstrip())
                    current, current_w = "", 0
                current += ch
                current_w += cw
            continue
        current += token
        current_w += token_w
    if current.strip():
        lines.append(current.rstrip())
    return lines or [""]


def _columns(items: tuple[str, ...], width: int, color: bool) -> list[str]:
    if not items:
        return []
    col_w = max(_w(x) for x in items) + 3
    cols = max(1, (width - 2) // col_w)
    padded = items + ("",) * ((-len(items)) % cols)
    out: list[str] = []
    for i in range(0, len(padded), cols):
        line = "".join(_pad(x, col_w) for x in padded[i:i + cols]).rstrip()
        out.append("  " + _paint(line, "dim", color))
    return out


def render(report: StartupReport, *, density: str = "normal",
           width: int = 78, color: bool = True) -> list[str]:
    """把 `StartupReport` 渲染为行（**纯函数**——无 I/O、无全局状态）。"""
    header = report.header
    if density == "quiet":
        return [_paint(
            f"{header.product} {header.version} · {header.mode} "
            f"{header.session} · {header.protocol}", "dim", color)]

    lines: list[str] = []
    wordmark = report.wordmark
    if wordmark and any(_w(line) > width for line in wordmark):
        wordmark = ()          # 窄终端：宁可不显示，也不溢出
    for line in wordmark:
        lines.append(_paint(line, "accent", color))

    left = _paint(f"{header.product} {header.version}", "bold", color)
    right = _paint(f"{header.mode} {header.session}", "dim", color)
    right2 = _paint(f" · {header.protocol}", "dim", color)
    gap = max(2, width - _w(left) - _w(right) - _w(right2))
    lines.append(left + " " * gap + right + right2)
    lines.append(_paint("─" * width, "dim", color))
    lines.append("")

    for section in report.sections:
        # 空分区跳过（例如 normal 密度下只有 `list_items` 的 TOOLS/COMMANDS）
        if not (section.rows or section.note
                or (section.list_items and density == "verbose")):
            continue
        lines.append(_paint(section.title, "dim", color))
        for row in section.rows:
            lines.extend(_row_lines(row, width, color))
        if section.note:
            lines.append("  " + _paint(section.note, "dim", color))
        if section.list_items and density == "verbose":
            lines.extend(_columns(section.list_items, width, color))
        lines.append("")

    lines.append(_paint("─" * width, "dim", color))
    for hint in report.hints:
        lines.append(_paint(hint, "dim", color))
    return lines


def print_startup(report: StartupReport, *, density: str = "normal",
                  width: int | None = None, color: bool | None = None) -> None:
    """**唯一打印点**（交互/脚本启动都经这里——禁止其它地方 print 启动台）。"""
    if width is None:
        width = shutil.get_terminal_size((78, 24)).columns
        width = max(60, min(120, width))
    if color is None:
        color = bool(getattr(sys.stdout, "isatty", lambda: False)())
    sys.stdout.write("\n".join(render(report, density=density, width=width,
                                      color=color)) + "\n")
    sys.stdout.flush()


# ============================================================
# 数据组装（从现有装配产物取数——不做 I/O、不打印）
# ============================================================

def _config_rows(work_dir: str, trust_paths: tuple[Any, ...]) -> tuple[Row, ...]:
    """CONFIG 分区：生效配置真源 / 各层状态 / 信任摘要（harness 投影单源）。

    各层根目录/存在性取自 Harness 投影的 `trust_paths`（= `config_paths`
    同源数据）；生效配置真源 = 首个"有任一配置文件"的层（本地级 > 用户级）——
    与来源判定同一优先级，不重新读盘、不新增第二配置源。未生效层标注
    shadowed/absent（不加载），避免把候选位置误读为加载合并。
    """
    rows: list[Row] = [Row(
        "Priority", "config source: local > user · only first existing layer loaded")]
    tiers: list[str] = []
    for cp in trust_paths:
        if cp.tier not in tiers:
            tiers.append(cp.tier)
    active_tier = next(
        (tier for tier in tiers
         if any(cp.exists for cp in trust_paths if cp.tier == tier)), "")
    by_tier: dict[str, list[Any]] = {}
    for cp in trust_paths:
        by_tier.setdefault(cp.tier, []).append(cp)
    for tier, label in (("本地级", "local"), ("用户级", "user")):
        cps = by_tier.get(tier) or []
        if not cps:
            continue
        active = tier == active_tier
        exists = any(cp.exists for cp in cps)
        status = ("effective (loaded)" if active
                  else ("shadowed (not loaded)" if exists
                        else "absent (not loaded)"))
        rows.append(Row(label, f"{status:<22}{cps[0].root}",
                        "ok" if active else "dim"))

    # 信任摘要（数据 = TrustDecision.paths；不是重新判定）
    tier_en = {"本地级": "local", "用户级": "user"}
    kind_en = {"配置": "config", "权限": "permission", ".env": ".env"}
    for i, tier in enumerate(tiers):
        cps = [cp for cp in trust_paths if cp.tier == tier]
        marks = " · ".join(
            f"{kind_en.get(cp.label, cp.label)} "
            f"{'✓' if cp.exists else '—'}" for cp in cps)
        all_ok = all(cp.exists for cp in cps)
        rows.append(Row("Trusted" if i == 0 else "",
                        f"{tier_en.get(tier, tier):<6}{marks}",
                        "ok" if all_ok else "dim"))
    return tuple(rows)


def snapshot_unavailable_notice(reason: str) -> tuple[str, str]:
    """快照降级警告（启动台 NOTICES 段）。

    语义固定：只说明"基线未建立、回滚不可用、会话继续、可调配置"，
    不携带 git 原文/路径/某次诊断的目录清单。
    """
    return (
        "⚠ 快照不可用（本会话）\n"
        "    快照基线未建立。\n"
        "    /checkpoint /sessions revert 不可用；会话继续。\n"
        "    可调整 [snapshot] 的预算、超时或排除规则，或禁用快照。",
        "warn",
    )


def _split_notices(notices: tuple[tuple[str, str], ...]):
    """把启动告警分成（沙箱提示, 其它提示）——沙箱提示归 SANDBOX 分区。"""
    sandbox: list[str] = []
    other: list[tuple[str, str]] = []
    for text, level in notices:
        body = text.strip()
        if "沙箱" in body:
            sandbox.append(body.replace("[沙箱] ", "", 1))
        else:
            other.append((body, level))
    return tuple(sandbox), tuple(other)


@lru_cache(maxsize=4)
def make_wordmark(text: str = _WORDMARK_TEXT,
                  font: str = _WORDMARK_FONT) -> tuple[str, ...]:
    """ASCII wordmark（pyfiglet；**懒加载**——非 TTY/quiet 不调用、不 import）。

    `[成本]` 纯 Python、零依赖；import 只在交互启动需要 wordmark 时发生
    （`--exec`/`--task`/非 TTY 走 `quiet`，不 import）。回退：pyfiglet 不可用/
    字体缺失 ⇒ 单行静态文案（**纯装饰**——不阻断启动，`[display].verbose / /verbose` 可见原因）。
    """
    try:
        import pyfiglet                     # 懒加载（非启动台不需要）
        art = pyfiglet.figlet_format(text, font=font)
        lines = tuple(ln.rstrip() for ln in art.rstrip("\n").splitlines())
        if lines:
            return lines
    except Exception:                                        # noqa: BLE001
        pass
    return (f"  {text}",)


def build_startup_report(
    *,
    version: str,
    session_id: str,
    exec_steps: tuple[str, ...] = (),
    active_spec: Any,
    start_model: str,
    pricing_source: str,
    thinking: bool,
    thinking_effort: str,
    verbose: bool,
    agent_name: str,
    agent_desc: str,
    subagent_configs: Any,
    subagent_policy: dict,
    approval_desc: str,
    sandbox_mode: str,
    notices: tuple[tuple[str, str], ...] = (),
    work_dir: str,
    trust_paths: tuple[Any, ...] = (),
    tools: tuple[str, ...] = (),
    skills_count: int = 0,
    commands: tuple[str, ...] = (),
    compaction: dict | None = None,
    mcp_results: tuple[Any, ...] = (),
    user_tools: tuple[str, ...] = (),
    wordmark: tuple[str, ...] = (),
    toml_config: dict | None = None,
) -> StartupReport:
    """组装启动台数据（**唯一组装点**——调用方只传数据，不排版）。"""
    mode = "exec" if exec_steps else "session"
    header = Header(
        product="DeepArche",
        version=version,
        session=(" → ".join(str(x) for x in exec_steps)
                 if exec_steps else session_id),
        protocol=str(getattr(active_spec, "protocol", "") or ""),
        mode=mode,
    )

    # 2026-11-12（PROP-000038 / OUT-000229）：能力摘要由统一 Descriptor 投影
    # （声明模态 + 协议状态 + context/output）；Model 行仍是 provider/model。
    from deeparche.orch.model_descriptor import build_model_descriptor
    from deeparche.product.orch.model_presentation import present_model
    _desc = build_model_descriptor(
        active_spec, start_model, toml_config,
        thinking=thinking, thinking_effort=thinking_effort)
    _cap = {f.key: f.value for f in present_model(_desc, "startup")}
    _cap_parts = [_cap.get("modalities") or ""]
    if _cap.get("context_window"):
        _cap_parts.append(f"ctx {_cap['context_window']}")
    if _cap.get("max_output_tokens") not in (None, "", "—"):
        _cap_parts.append(f"out {_cap['max_output_tokens']}")
    _capabilities_text = " · ".join(p for p in _cap_parts if p)

    def _effective_request_text() -> str:
        """启动台 Effective request：实际采样式请求参数（非能力声明）。"""
        parts: list[str] = []
        sampling = _desc.sampling
        if sampling is not None:
            for key in ("temperature", "top_p", "frequency_penalty",
                        "presence_penalty"):
                value = getattr(sampling, key, None)
                if value is not None:
                    parts.append(f"{key}={value}")
        if _desc.max_output_tokens is not None:
            parts.append(f"max_tokens={_desc.max_output_tokens}")
        if _desc.thinking:
            parts.append(f"thinking={_desc.thinking_effort or 'on'}")
        return " · ".join(parts) or "default"

    limits = ""
    if subagent_policy:
        limits = ("conc ≤" + str(subagent_policy.get("max_concurrent") or "∞")
                  + " · total ≤" + str(subagent_policy.get("max_total") or "∞"))
    runtime_rows = [
        Row("Model", f"{active_spec.id}/{start_model}", "accent"),
        Row("Capabilities", _capabilities_text, "info"),
        Row("Effective request", _effective_request_text(), "info"),
        Row("Endpoint", str(active_spec.base_url)),
        Row("Thinking", (f"on ({thinking_effort})" if thinking else "off"),
            "info", "Pricing", pricing_source or "—"),
        Row("Agent", f"{agent_name} · {agent_desc}", "info",
            "Prompt", "system"),
        Row("Subagents", ", ".join(sorted(subagent_configs)) or "(空)",
            "info", "Limits", limits or "—"),
        Row("Approval", approval_desc),
        Row("Protocol", str(active_spec.protocol), "info",
            "Verbose", "on" if verbose else "off"),
    ]

    sandbox_notices, other_notices = _split_notices(notices)
    mode_display = sandbox_mode
    if any("SubprocessSandbox" in n for n in sandbox_notices):
        mode_display = f"{sandbox_mode} → subprocess"
    sandbox_rows = [Row("Mode", mode_display)]
    for body in sandbox_notices:
        sandbox_rows.append(Row("Notice", body, "warn"))
    if sandbox_notices:
        sandbox_rows.append(Row(
            "Hint", "install Docker Desktop (Windows/WSL2) or Docker Engine",
            "dim"))

    capabilities = [
        Row("Tools", f"{len(tools)} registered · /tools"),
        Row("Skills", f"{skills_count} discovered · /skills"),
        Row("Commands", f"{len(commands)} · /help"),
    ]
    for item in mcp_results:
        try:
            name, ok, err = item
        except (TypeError, ValueError):
            continue
        capabilities.append(Row(
            "MCP", f"{name} 已连接" if ok else f"{name} 连接失败: {err}",
            "ok" if ok else "warn"))
    if user_tools:
        capabilities.append(Row("UserTools", ", ".join(user_tools), "ok"))

    comp = compaction or {}
    cache_rows = [
        Row("System", "prefix byte-stable"),
        Row("Compaction",
            f"soft {comp.get('soft', '—')} · hard {comp.get('hard', '—')} · "
            f"force {comp.get('force', '—')} · tail {comp.get('tail', '—')} · "
            f"turns {comp.get('turns', '—')}"),
    ]

    sections: list[Section] = [
        Section("RUNTIME", tuple(runtime_rows)),
        Section("SANDBOX", tuple(sandbox_rows)),
        Section("WORKSPACE", (Row("Path", work_dir, "accent"),)),
        Section("CONFIG", _config_rows(work_dir, trust_paths)),
        Section("CAPABILITIES", tuple(capabilities)),
        # 全量清单只在 verbose 密度渲染（normal 下渲染器跳过空分区）
        Section("TOOLS", list_items=tuple(tools)),
        Section("COMMANDS", list_items=tuple(commands)),
        Section("CACHE", tuple(cache_rows)),
    ]
    if other_notices:
        sections.append(Section(
            "NOTICES",
            tuple(Row("Notice", text, level) for text, level in other_notices)))

    return StartupReport(
        header=header,
        sections=tuple(sections),
        hints=(
            "Enter submit · Esc+Enter newline · Shift+Enter (WT CSI-u) · "
            "paste image auto-injected",
            "/help commands · /q quit",
        ),
        wordmark=wordmark,
    )
