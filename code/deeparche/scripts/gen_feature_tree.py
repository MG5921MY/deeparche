#!/usr/bin/env python3
"""
功能实现树生成器（2026-08-16——方案 B+C 落地：生成器 + 校验器 + 单文件树）。

背景：ARCHITECTURE.md 手工分层树 48 小时内即漂移（orch/hooks_loader.py
缺失未更新）。本脚本把"事实层"（模块清单/命令/工具/参数/配置键/公开
API/测试套件）从代码与 example.toml 直接采集渲染——零人工维护；
观点层（理论/职责详述/为什么）保留在 ARCHITECTURE.md 人工区。

用法（在 code/deeparche 目录）：
    python scripts/gen_feature_tree.py              # 打印渲染结果
    python scripts/gen_feature_tree.py --write      # 写回 ARCHITECTURE.md 生成区
    python scripts/gen_feature_tree.py --check      # 漂移检测（退出码非零 = 漂移）
    python scripts/gen_feature_tree.py --mermaid docs/architecture.mmd   # Mermaid 可选输出

校验器：scripts/check_feature_tree.py（= --check；挂全量回归）。
"""
from __future__ import annotations

import html
import ast
import shutil
import argparse
import re
import sys
import tempfile
try:
    from deeparche.scripts.scratch import scratch_dir
except ImportError:  # 直接以脚本路径运行时（无 PYTHONPATH）
    import sys as _sys
    from pathlib import Path as _Path
    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent.parent))
    from deeparche.scripts.scratch import scratch_dir

import tomllib
from pathlib import Path

# Windows 控制台 UTF-8（跨平台输出）
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CODE_DIR = Path(__file__).resolve().parent.parent          # code/deeparche
REPO_CODE = CODE_DIR.parent                                # code/（sys.path 插入）
ARCH_FILE = CODE_DIR / "ARCHITECTURE.md"
# T8b 2026-10-06：示例资产收进包内 `examples/config/`（权威基准随包——
# 源码检出与安装后是同一条路径，不再需要"仓库根"特例）
EXAMPLE_TOML = CODE_DIR / "examples" / "config" / "deeparche.example.toml"
MARK_START = "<!-- FEATURE-TREE:START -->"
MARK_END = "<!-- FEATURE-TREE:END -->"
#: 内置工具描述显示上限（只影响生成文档；命令 help / 模块 docstring 仍 80）。
BUILTIN_TOOL_DESC_LIMIT = 200

# 层 → 展示名与说明（树的分组顺序）
# 2026-08-16：TUI 归档（code/archived/tui——冻结重设计；发行包不含）
# 2026-09-12（平台/产品分层）：平台=core/llm/orch/builtin（零约定）；
#   产品=product（编排/服务契约/展示；第一个产品：harness/CLI）
LAYERS = [
    ("core", "内核（引擎——零外部依赖）"),
    ("llm", "协议（LLM 适配——只依赖 core）"),
    ("orch", "平台·通用编排（装配/会话/子代理/服务契约——依赖 core+llm，零约定）"),
    ("builtin", "平台·通用工具（只依赖 core.tools——约定工具归 product/tools）"),
    ("product", "产品层（产品编排/服务契约/展示——第一个产品：harness/CLI）"),
    ("scripts", "工具脚本（检查器/生成器/基准——零运行路径）"),
]

# 层徽章与配色（阶段 1/2 美观化——Markdown emoji + Mermaid classDef + HTML 色板）
LAYER_BADGES = {
    "core": "🧠",
    "llm": "🔌",
    "orch": "🎛️",
    "builtin": "🧰",
    "product": "📦",
    "scripts": "🛠️",
}
LAYER_COLORS = {  # mermaid classDef / HTML 用（每层一色——深色主题可读）
    "core": "#3b82f6",
    "llm": "#06b6d4",
    "orch": "#22c55e",
    "builtin": "#78716c",
    "product": "#e11d48",
    "scripts": "#94a3b8",
}

# 环境变量（DACH_*——派生定制与严格模式；位置见各源文件注释）
ENV_VARS = [
    ("DACH_CONFIG_FILE", "两级 toml 文件名覆盖（默认 deeparche.toml；须为系统环境变量）", "product/orch/config.py"),
    ("DACH_LOCAL_DIR", "本地级配置目录名覆盖（默认 .deeparche；须为系统环境变量）", "product/orch/config.py"),
    ("DACH_STRICT_INVARIANTS", "不变量双态开关（=1 时 fail-fast 抛错；默认 warn）", "core/invariants.py"),
]


def collect_modules() -> list[tuple[str, str, str]]:
    """采集分层模块清单：{层, 模块名, 功能一句话（docstring 首行）}。

    S2 2026-09-12（平台/产品分层）：支持一层子包（orch/service、
    product/{orch,api,cli,tools}）——子包模块名以 "子包/文件名" 呈现。
    """
    rows: list[tuple[str, str, str]] = []
    for layer, _desc in LAYERS:
        pkg_dir = CODE_DIR / layer
        if not pkg_dir.is_dir():
            continue
        targets = sorted(pkg_dir.glob("*.py")) + sorted(pkg_dir.glob("*/*.py"))
        for py in targets:
            if py.name == "__init__.py" or "__pycache__" in str(py):
                continue
            rel = py.relative_to(pkg_dir).as_posix()
            rows.append((layer, rel, _doc_first_line(py)))
    return rows


def _doc_first_line(py: Path) -> str:
    """模块 docstring 首行（取第一段有意义文本，单行截断）。"""
    try:
        src = py.read_text(encoding="utf-8")
    except Exception:
        return ""
    m = re.match(r'\s*(?:""")', src)
    if not m:
        return ""
    # 首行 docstring（""" 同行或下一行）
    if src[m.end():].startswith("\n"):
        rest = src[m.end():]
        m2 = re.search(r"\n(.*?)(\n|$)", rest)
        first = (m2.group(1) if m2 else "").strip()
    else:
        first = src[m.end():].split("\n", 1)[0].strip().rstrip('"""').strip()
    return (first or "")[:80]


def collect_commands() -> list[tuple[str, str]]:
    """业务命令（api register_commands 运行时注册——单一事实源——
    2026-08-25：CommandDef 注册进 ToolRegistry）。"""
    sys.path.insert(0, str(REPO_CODE))
    from deeparche.product.api.commands import register_commands
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    register_commands(reg)
    rows: list[tuple[str, str]] = []
    for spec in sorted(reg.list_commands(), key=lambda s: s.name):
        rows.append((spec.name, spec.help))
    return rows


def collect_builtin_tools() -> list[tuple[str, str]]:
    """内置工具注册面（运行时注册——产品工具面：通用 + 约定接线；
    subagent 工具族注：展示层注入）。"""
    sys.path.insert(0, str(REPO_CODE))
    from deeparche.product.tools.registry import register_product_tools
    from deeparche.core.tools import ToolRegistry

    reg = ToolRegistry()
    # 回收（2026-10-10）：work_dir 仅供注册期使用（读 description 后无用）——
    # 此前从不删除，实测积了 41 个 `gen_tree_*`（无界累积）。
    work = tempfile.mkdtemp(prefix="gen_tree_", dir=str(scratch_dir()))
    try:
        try:
            register_product_tools(
                reg, work_dir=work,
                tools_config={}, media_exts=None, sandbox_runner=None)
        except Exception as exc:  # 环境异常（如 shell 探测失败）——降级空表不崩溃
            print(f"warning: 内置工具运行时注册失败（降级空表）: {exc}",
                  file=sys.stderr)
            return []
        rows: list[tuple[str, str]] = []
        for name in sorted(reg.names):
            spec = reg.get(name)
            # 先归一化后裁剪（边界跨平台对齐；超长显示省略号，不硬截断）
            rows.append((name, _clip_builtin_tool_desc(spec.description or "")))
        return rows
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _clip_builtin_tool_desc(text: str) -> str:
    """内置工具描述显示裁剪（200 上限；超长带省略号，不无提示硬截断）。"""
    text = _platform_neutral(text)
    if len(text) <= BUILTIN_TOOL_DESC_LIMIT:
        return text
    return text[:BUILTIN_TOOL_DESC_LIMIT - 1].rstrip() + "…"


#: 明确平台 shell 的展示名（= `core.environment.shell_display_name()` 全值面）。
#: 只匹配**括号内的完整标识**——不归一普通文本（如 "（sh 脚本）"）。
_SHELL_DISPLAY_NAMES = (
    "PowerShell 7+",
    "Windows PowerShell 5.1",
    "cmd.exe",
    "pwsh",
    "powershell",
    "cmd",
    "bash",
    "sh",
    "zsh",
    "fish",
    "dash",
    "ksh",
)


def _platform_neutral(text: str) -> str:
    """平台词归一化（跨平台树一致——实测：shell_execute 描述随
    `detect_shell_name()` 变化：Windows = PowerShell 7+ / WSL = bash /
    Linux = sh / macOS = zsh——同一工具多种描述会误报漂移）。"""
    pattern = "（(?:" + "|".join(
        re.escape(name) for name in _SHELL_DISPLAY_NAMES) + ")）"
    return re.sub(pattern, "（平台 shell）", text)


def _ast_text(node) -> str:
    """把 help= 的静态字符串/JoinedStr 转为文本；动态表达式用 … 占位。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                parts.append("…")
        return "".join(parts)
    return ""


def collect_cli_args() -> list[tuple[str, str]]:
    """AST 解析 main.py 的 add_argument；不 import CLI（零初始化/副作用）。"""
    src = (CODE_DIR / "product" / "cli" / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    # 模块级字符串常量（help 单源）；collector 不 import CLI 主模块。
    constants: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        text = _ast_text(node.value)
        if not text:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                constants[target.id] = text
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add_argument"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and first.value.startswith("--")):
            continue
        if first.value in seen:
            continue
        help_text = ""
        for kw in node.keywords:
            if kw.arg == "help":
                if (isinstance(kw.value, ast.Name)
                        and kw.value.id in constants):
                    help_text = constants[kw.value.id]
                else:
                    help_text = _ast_text(kw.value)
                break
        rows.append((first.value, help_text))
        seen.add(first.value)
    return rows


def _render_toml_keys(data: dict, prefix: str = "", out: list[str] | None = None,
                      depth: int = 0) -> list[str]:
    """渲染 example.toml 的节/键树（只列名——值从略）。"""
    out = out if out is not None else []
    indent = "    " * depth
    for key, value in data.items():
        if isinstance(value, dict):
            out.append(f"{indent}[{prefix}{key}]")
            _render_toml_keys(value, f"{prefix}{key}.", out, depth + 1)
        elif isinstance(value, list):
            out.append(f"{indent}{key} = [...]（{len(value)} 项）")
        else:
            val = str(value)
            out.append(f"{indent}{key} = {val[:40]}")
    return out


def collect_config_keys() -> list[str]:
    """配置键（example.toml 静态解析——用户定调的权威基准）。"""
    with open(EXAMPLE_TOML, "rb") as f:
        cfg = tomllib.load(f)
    return _render_toml_keys(cfg)


def collect_public_api() -> list[tuple[str, str]]:
    """公开 API（deeparche/__init__.py 惰性导出表 _LAZY——AST 解析）。

    A′1 2026-09-12：顶层改 PEP 562 惰性导出后，以 _LAZY 表为准
    （此前正则扫 from-import——多行/条件导入会漏计）。
    """
    import ast as _ast
    src = (CODE_DIR / "__init__.py").read_text(encoding="utf-8")
    tree = _ast.parse(src)
    rows: list[tuple[str, str]] = []
    for node in _ast.walk(tree):
        value = None
        target = None
        if isinstance(node, _ast.AnnAssign) and isinstance(node.target, _ast.Name):
            target, value = node.target.id, node.value
        if target == "_LAZY" and isinstance(value, _ast.Dict):
            for key, val in zip(value.keys, value.values):
                module = val.elts[0].value  # "deeparche.<...>"
                rows.append((key.value, module.removeprefix("deeparche.")))
    return sorted(rows)


def collect_tests() -> list[str]:
    return [p.name for p in sorted((CODE_DIR / "tests").glob("test_*.py"))]


def _mermaid() -> str:
    """Mermaid 渲染（依赖图 + 模块分组）——可选输出，与 MD 同源。"""
    lines = ["graph TD", "  subgraph 依赖方向[平台/产品依赖方向]",
             '    core["core 内核"] --> llm["llm 协议"]',
             '    llm --> orch["orch 通用编排"]',
             '    orch --> product["product 产品层（orch/api/cli）"]',
             '    core -.-> builtin["builtin 通用工具（回调注入——orch 不依赖）"]',
             "  end"]
    for layer, desc in LAYERS:
        mods = [(name, doc) for l, name, doc in collect_modules() if l == layer]
        if not mods:
            continue
        lines.append(f"  subgraph {layer}[{desc}]")
        for name, _doc in mods:
            base = name[:-3].replace("/", "_").replace("-", "_")
            lines.append(f'    {layer}_{base}["{name}"]')
        lines.append("  end")
    return "\n".join(lines)


def _mermaid_deps() -> str:
    """依赖图（阶段 2 美观化——每层一色 classDef；横向流 LR）。"""
    rows = ["graph LR", "%% 层配色（classDef——每层一色，一眼区分层身份）"]
    for layer, color in LAYER_COLORS.items():
        rows.append(f"  classDef c_{layer} fill:{color},stroke:{color},"
                    f"color:#fff,stroke-width:1px")
    rows.extend([
        "  n_core[\"🧠 core 内核\"]:::c_core --> n_llm[\"🔌 llm 协议\"]:::c_llm",
        "  n_llm --> n_orch[\"🎛️ orch 编排\"]:::c_orch",
        "  n_orch --> n_api[\"🖥️ api 展示服务\"]:::c_api",
        "  n_api --> n_cli[\"⌨️ cli 命令行\"]:::c_cli",
        "  n_core -. 回调注入 .-> n_builtin[\"🧰 builtin 内置工具\"]:::c_builtin",
        '  n_cli -. 同步维护 .-> n_scripts["🛠️ scripts 检查/生成"]:::c_scripts',
    ])
    return "\n".join(rows)


def _mermaid_mindmap() -> str:
    """模块树 mindmap（阶段 2——树形辐射布局；层→模块两级，功能不进图）。"""
    rows = ["mindmap", "  root((DeepArche 功能实现树))"]
    for layer, desc in LAYERS:
        mods = [n for l, n, _ in collect_modules() if l == layer]
        if not mods:
            continue
        rows.append(f"    {layer} {desc}")
        for name in mods:
            rows.append(f"      {name}")
    return "\n".join(rows)


def _md_cell(value) -> str:
    """Markdown 表格单元转义：HTML 特殊字符 + 竖线 + 换行。"""
    text = html.escape(str(value), quote=False)
    return text.replace("|", "\\|").replace("\n", " ")


def _md_summary(value, limit: int = 120) -> str:
    """Markdown 表格摘要：先截断原文，再转义（避免切断实体）。"""
    text = str(value).replace("\n", " ")
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return _md_cell(text)


def render() -> str:
    """渲染生成区完整内容（MD + 内嵌 Mermaid）。"""
    out: list[str] = []

    out.append("### 分层模块树")
    out.append("")
    out.append(f"*由 gen_feature_tree.py 生成（{len(collect_modules())} 个模块）——"
               "模块 docstring 首行 = 功能一句话；每层折叠块，点击展开*")
    out.append("")
    for layer, desc in LAYERS:
        mods = [m for m in collect_modules() if m[0] == layer]
        if not mods:
            continue
        badge = LAYER_BADGES.get(layer, "")
        out.append(f"<details open><summary>{badge} <b>{layer}/</b> —— {desc}"
                   f"（{len(mods)} 模块）</summary>")
        out.append("")
        out.append("| 模块 | 功能 |")
        out.append("|------|------|")
        for _, name, doc in mods:
            out.append(f"| {_md_cell(name)} | {_md_cell(doc or '—')} |")
        out.append("")
        out.append("</details>")
        out.append("")

    cmds = collect_commands()
    out.append(f"### 接入点总览")
    out.append("")
    out.append(f"#### 业务命令（api CommandRegistry——{len(cmds)} 个）")
    out.append("")
    out.append("| 命令 | 说明 |")
    out.append("|------|------|")
    for name, help_text in cmds:
        out.append(f"| `{_md_cell(name)}` | {_md_cell(help_text)} |")
    out.append("")

    tools = collect_builtin_tools()
    out.append(f"#### 模型可见工具（builtin 注册面——{len(tools)} 个）")
    out.append("")
    out.append("> subagent 工具族（subagent/subagent_wait/subagent_status/subagent_cancel/"
               "subagent_session/subagent_list/subagent_cancel_all——2026-08-19 管理工具集完备）"
               "经展示层回调注入；MCP 工具（mcp__{name}__{tool}）随配置动态。")
    out.append("")
    out.append("| 工具 | 说明 |")
    out.append("|------|------|")
    for name, desc in tools:
        out.append(f"| `{_md_cell(name)}` | {_md_cell(desc)} |")
    out.append("")

    args = collect_cli_args()
    out.append(f"#### CLI 参数（--xxx——{len(args)} 个）")
    out.append("")
    out.append("| 参数 | 说明 |")
    out.append("|------|------|")
    for flag, help_text in args:
        out.append(f"| `{_md_cell(flag)}` | {_md_summary(help_text or '—')} |")
    out.append("")

    out.append("#### 配置键（deeparche.example.toml——权威基准；来源唯一：本地级 > 用户级）")
    out.append("")
    out.append("```")
    out.extend(collect_config_keys())
    out.append("```")
    out.append("")

    out.append("#### 环境变量（DACH_*——派生定制）")
    out.append("")
    out.append("| 变量 | 说明 | 定义处 |")
    out.append("|------|------|--------|")
    for var, desc, loc in ENV_VARS:
        out.append(f"| `{_md_cell(var)}` | {_md_cell(desc)} | {_md_cell(loc)} |")
    out.append("")

    api = collect_public_api()
    out.append(f"#### 公开 API（deeparche/__init__.py 显式导出——{len(api)} 个符号）")
    out.append("")
    out.append("| 符号 | 来源模块 |")
    out.append("|--------|----------|")
    for name, mod in api:
        out.append(f"| `{_md_cell(name)}` | {_md_cell(mod)} |")
    out.append("")

    tests = collect_tests()
    out.append(f"#### 测试套件（{len(tests)} 个——run_all_tests.ps1 一键全量）")
    out.append("")
    for t in tests:
        out.append(f"- {t}")
    out.append("")

    out.append("### Mermaid（脚本渲染——手工勿改）")
    out.append("")
    out.append("**依赖图（每层一色）**：")
    out.append("")
    out.append("```mermaid")
    out.append(_mermaid_deps())
    out.append("```")
    out.append("")
    out.append("**模块树 mindmap（层→模块两级辐射布局）**：")
    out.append("")
    out.append("```mermaid")
    out.append(_mermaid_mindmap())
    out.append("```")
    return "\n".join(out)


def _module_doc_full(name: str, layer: str) -> str:
    """模块 docstring 全文（截断——HTML 详情面板用）。"""
    py = CODE_DIR / layer / name
    try:
        src = py.read_text(encoding="utf-8")
    except Exception:
        return ""
    m = re.match(r'\s*"""\s*\n?(.*?)\n?\s*"""', src, re.S)
    if not m:
        return ""
    return m.group(1).strip()[:600]


def _html_data() -> dict:
    """HTML 内嵌数据（确定性——无时间戳/随机；check 校验用同一函数）。"""
    layers = []
    for layer, desc in LAYERS:
        mods = [(n, d, _module_doc_full(n, layer))
                for l, n, d in collect_modules() if l == layer]
        if not mods:
            continue
        layers.append({
            "name": layer, "desc": desc,
            "badge": LAYER_BADGES.get(layer, ""),
            "color": LAYER_COLORS.get(layer, "#888"),
            "modules": [{"name": n, "doc": d, "full": f}
                        for n, d, f in mods],
        })
    return {
        "layers": layers,
        "commands": collect_commands(),
        "tools": collect_builtin_tools(),
        "cli_args": collect_cli_args(),
        "config_keys": collect_config_keys(),
        "env_vars": [{"var": v, "desc": d, "loc": l}
                     for v, d, l in ENV_VARS],
        "public_api": collect_public_api(),
        "tests": collect_tests(),
    }


_HTML_CSS = """
:root{--paper:#f6f1e8;--paper-2:#fffdf8;--ink:#201e1a;--muted:#6e675d;
--line:#d7cec0;--accent:#7c4a32;--code:#ece5d8;--nav-w:276px}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{background:var(--paper);color:var(--ink);font:15px/1.65
system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
max-width:1560px;margin:0 auto;padding:0 28px 48px}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:3px}
h1,h2,h3{font-family:ui-serif,Georgia,"Songti SC",serif;font-weight:600;
line-height:1.2;letter-spacing:.01em}
header.doc-header{padding:34px 0 20px;border-bottom:1px solid var(--line)}
.kicker{font:11px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;
letter-spacing:.14em;text-transform:uppercase;color:var(--accent)}
h1{font-size:clamp(30px,4vw,48px);margin:8px 0 10px}
.lede{max-width:780px;color:var(--muted);font-size:15px}
.meta-row{display:flex;flex-wrap:wrap;gap:6px 22px;margin:18px 0 0;
font:11px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;color:var(--muted)}
.meta-row b{color:var(--ink);font-size:15px;font-weight:600;margin-right:3px}
.search-bar{position:sticky;top:0;z-index:20;background:var(--paper);
padding:11px 0;border-bottom:1px solid var(--line);display:flex;gap:8px;
align-items:center}
.search{flex:1;min-width:0;padding:9px 12px;border:1px solid var(--line);
border-radius:2px;background:var(--paper-2);color:var(--ink);font-size:14px;
outline:none;transition:border-color .15s}
.search:focus{border-color:var(--accent)}
.search-clear{cursor:pointer;background:transparent;border:1px solid var(--line);
color:var(--muted);border-radius:2px;padding:8px 11px;font-size:12px}
.search-clear:hover{color:var(--accent);border-color:var(--accent)}
.hit-count{font:11px ui-monospace,"Cascadia Mono",Consolas,monospace;
color:var(--muted);white-space:nowrap}
.doc-shell{display:grid;grid-template-columns:var(--nav-w) minmax(0,1fr) 214px;
gap:28px;align-items:start;margin-top:24px}
.side-nav{position:sticky;top:64px;max-height:calc(100vh - 84px);overflow:auto;
border-right:1px solid var(--line);padding-right:12px}
.side-nav .layer{margin:0 0 10px}
.layer-toggle{display:flex;align-items:center;gap:7px;width:100%;text-align:left;
background:var(--paper);border:0;border-bottom:1px solid var(--line);
padding:5px 0;cursor:pointer;position:sticky;top:0;z-index:2;
font:11px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;color:var(--ink)}
.layer-toggle:hover,.group-toggle:hover{color:var(--accent)}
.layer-toggle .layer-num{color:var(--accent)}
.layer-toggle .count,.group-toggle .count{margin-left:auto;font-size:10px;
color:var(--muted)}
.layer-toggle .chevron{width:10px;color:var(--muted);font-size:10px}
.layer-toggle[aria-expanded="true"] .chevron{transform:rotate(90deg)}
.layer-body{padding:2px 0 5px}
.module-group{margin:0 0 4px}
.group-toggle{display:flex;align-items:center;gap:5px;width:100%;text-align:left;
background:none;border:0;padding:3px 0 3px 8px;cursor:pointer;
font:11px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;color:var(--muted)}
.group-toggle .group-name{color:var(--ink)}
.group-toggle .chevron{width:9px;font-size:9px;color:var(--muted)}
.group-toggle[aria-expanded="true"] .chevron{transform:rotate(90deg)}
.group-body{padding-left:12px}
.side-nav .module{display:block;width:100%;text-align:left;background:none;
border:0;border-left:2px solid transparent;color:var(--ink);padding:3px 0 3px
12px;cursor:pointer;font:11.5px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis;transition:
background .15s,border-color .15s,color .15s}
.side-nav .module:hover,.side-nav .module.active{background:#f0eadf;
border-left-color:var(--accent);color:var(--accent)}
.side-nav .module mark{background:#ead8c2;color:inherit}
main{min-width:0}
.doc-section{padding:22px 0 26px;border-bottom:1px solid var(--line);
scroll-margin-top:72px}
h2{font-size:24px;margin:0 0 12px;display:flex;gap:10px;align-items:baseline}
.section-num{font:11px/1 ui-monospace,"Cascadia Mono",Consolas,monospace;
color:var(--accent);letter-spacing:.08em}
.section-note{color:var(--muted);font-size:13px;margin:-4px 0 14px}
.dep-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.dep-card{display:block;border:1px solid var(--line);background:var(--paper-2);
padding:12px;border-radius:2px;min-width:0;color:inherit;text-decoration:none;
cursor:pointer}
.dep-card:hover{border-color:var(--accent)}
.dep-num{font:10px/1 ui-monospace,"Cascadia Mono",Consolas,monospace;
color:var(--accent);letter-spacing:.08em}
.dep-name{display:block;font-family:ui-serif,Georgia,"Songti SC",serif;
font-size:17px;line-height:1.3;margin:4px 0}
.dep-desc{display:block;font-size:12.5px;line-height:1.55;color:var(--muted);
margin:5px 0 8px;overflow-wrap:anywhere}
.dep-count{font:10.5px ui-monospace,"Cascadia Mono",Consolas,monospace;
color:var(--muted)}
.dep-edges{list-style:none;display:flex;flex-wrap:wrap;gap:5px 18px;margin:12px 0 0;
padding:0;font:11px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;
color:var(--muted)}
.dep-edges li::before{content:"→ ";color:var(--accent)}
.table-wrap{overflow-x:auto;border:1px solid var(--line);background:var(--paper-2)}
table{width:100%;border-collapse:collapse;font-size:13px}
.cli-table{table-layout:fixed}
.cli-table th:first-child,.cli-table td:first-child{width:34%}
.cli-table td:first-child{white-space:normal}
.cli-table td:last-child{white-space:normal;overflow-wrap:anywhere}
th,td{border-bottom:1px solid var(--line);padding:8px 10px;text-align:left;
vertical-align:top}
th{position:sticky;top:0;background:#efe8dc;color:var(--muted);
font:10.5px ui-monospace,"Cascadia Mono",Consolas,monospace;font-weight:600;
letter-spacing:.05em;z-index:1}
tr:last-child td{border-bottom:0}
td:first-child{font-family:ui-monospace,"Cascadia Mono",Consolas,monospace;
white-space:nowrap}
code{font:11.5px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;
background:var(--code);padding:1px 4px;border-radius:2px;overflow-wrap:anywhere}
.config-list{border:1px solid var(--line);background:var(--paper-2);
padding:10px 12px;font:11.5px/1.7 ui-monospace,"Cascadia Mono",Consolas,monospace;
white-space:pre-wrap;overflow-wrap:anywhere}
.config-line{display:block;min-height:1.55em}
.tag{display:inline-block;border:1px solid var(--line);padding:2px 6px;
margin:0 4px 4px 0;font:10.5px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;
background:var(--paper-2);border-radius:2px}
.module-detail{border:1px solid var(--line);background:var(--paper-2);
padding:16px;border-radius:2px}
.module-detail h3{font-size:20px;margin:0 0 4px;overflow-wrap:anywhere}
.detail-path{font:11.5px/1.6 ui-monospace,"Cascadia Mono",Consolas,monospace;
color:var(--accent);overflow-wrap:anywhere;margin:0 0 8px}
.detail-actions{display:flex;gap:8px;align-items:center;margin:0 0 10px}
.copy-btn{cursor:pointer;background:transparent;border:1px solid var(--line);
color:var(--ink);border-radius:2px;padding:4px 8px;font-size:11px}
.copy-btn:hover{border-color:var(--accent);color:var(--accent)}
.copy-feedback{font-size:11px;color:var(--muted);min-height:1.4em}
.tag-ghost{color:var(--muted)}
pre.doc{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--code);
border:1px solid var(--line);padding:12px;font:12px/1.7 ui-monospace,
"Cascadia Mono",Consolas,monospace;margin-top:10px;border-radius:2px}
.toc{position:sticky;top:70px;border-left:1px solid var(--line);padding-left:16px;
font:11px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace;color:var(--muted)}
.toc-title{color:var(--ink);font-size:12px;font-weight:600;margin-bottom:7px}
.toc a{display:block;padding:3px 0;color:var(--muted)}
.toc a:hover{color:var(--accent)}
#no-results{display:none;padding:18px;border:1px dashed var(--line);
color:var(--muted);margin:16px 0;background:var(--paper-2)}
#no-results.show{display:block}
.hidden{display:none!important}
footer{margin-top:28px;color:var(--muted);font-size:11px;border-top:1px solid
var(--line);padding-top:12px;display:flex;gap:10px;flex-wrap:wrap}
.top-link{margin-left:auto}
.resize-handle{position:absolute;top:0;bottom:0;left:calc(var(--nav-w) - 5px);
width:10px;cursor:col-resize;z-index:15}
.resize-handle::after{content:"";position:absolute;left:4px;top:0;bottom:0;
width:1px;background:var(--line)}
.doc-shell{position:relative}
.nav-details{min-width:0}
.nav-details summary{display:none}
@media(max-width:1180px){.doc-shell{grid-template-columns:var(--nav-w) minmax(0,1fr)}
.toc{display:none}}
@media(max-width:860px){body{padding:0 16px 36px}.doc-shell{display:block}
.cli-table th:first-child,.cli-table td:first-child{width:44%}
.nav-details{margin:10px 0 16px;border-bottom:1px solid var(--line);padding-bottom:10px}
.nav-details summary{display:block;cursor:pointer;font:11px/1.5 ui-monospace,
"Cascadia Mono",Consolas,monospace;color:var(--accent);padding:5px 0}
.nav-details summary::before{content:"▸ ";color:var(--accent)}
.nav-details[open] summary::before{content:"▾ "}
.nav-details:not([open]) .side-nav{display:none}
.side-nav{position:static;max-height:34vh;border-right:0;border-bottom:0;
padding:0;margin:8px 0 0;overflow:auto}.resize-handle{display:none}
.dep-grid{grid-template-columns:1fr}h1{font-size:32px}td:first-child{white-space:normal}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;
transition:none!important}}
"""


def _e(value) -> str:
    return html.escape(str(value), quote=True)


def _html_dep_map(layers: list[dict]) -> str:
    cards = []
    for i, layer in enumerate(layers, 1):
        cards.append(
            f'<a class="dep-card" href="#modules" data-dep-layer="{_e(layer["name"])}" '
            f'aria-label="展开并存档 {_e(layer["name"])} 层">'
            f'<span class="dep-num">{i:02d}</span>'
            f'<span class="dep-name">{_e(layer["name"])}</span>'
            f'<span class="dep-desc">{_e(layer["desc"])}</span>'
            f'<span class="dep-count">{len(layer["modules"])} modules</span>'
            "</a>")
    edges = [
        ("core", "llm", "协议适配"),
        ("llm", "orch", "通用编排"),
        ("orch", "product", "产品装配/展示"),
        ("core", "builtin", "回调注入（虚线）"),
        ("product", "scripts", "同步维护/检查"),
    ]
    edge_items = "".join(
        f"<li><code>{_e(a)}</code> → <code>{_e(b)}</code>（{_e(rel)}）</li>"
        for a, b, rel in edges)
    return f'<div class="dep-grid">{"".join(cards)}</div>' \
           f'<ul class="dep-edges">{edge_items}</ul>'


_PRODUCT_GROUPS = ("api", "assets", "cli", "manifest", "orch", "tools")


def _html_nav(layers: list[dict]) -> str:
    """层/子包折叠导航；默认全折叠，层标题始终可见。"""
    out = []
    for i, layer in enumerate(layers, 1):
        name = layer["name"]
        body_id = f"layer-body-{name}"
        items = []
        if name == "product":
            groups: dict[str, list[dict]] = {}
            for m in layer["modules"]:
                prefix = m["name"].split("/", 1)[0] if "/" in m["name"] else "根模块"
                groups.setdefault(prefix, []).append(m)
            order = [g for g in _PRODUCT_GROUPS if g in groups]
            order += sorted(g for g in groups
                            if g not in _PRODUCT_GROUPS and g != "根模块")
            if "根模块" in groups:
                order.append("根模块")
            for gi, group_name in enumerate(order):
                group_key = f"{name}:{group_name}"
                group_body_id = f"group-body-{name}-{gi}"
                items.append(
                    f'<div class="module-group" data-group="{_e(group_key)}">'
                    f'<button class="group-toggle" data-group="{_e(group_key)}" '
                    f'aria-expanded="false" aria-controls="{group_body_id}">'
                    f'<span class="chevron">›</span>'
                    f'<span class="group-name">{_e(group_name)}</span>'
                    f'<span class="count">{len(groups[group_name])}</span>'
                    "</button>"
                    f'<div class="group-body hidden" id="{group_body_id}">'
                    + "".join(
                        f'<button class="module" data-key="'
                        f'{_e(name + "/" + m["name"])}">'
                        f'{_e(m["name"])}</button>'
                        for m in groups[group_name])
                    + "</div></div>")
        else:
            items = [
                f'<button class="module" data-key="{_e(name + "/" + m["name"])}">'
                f'{_e(m["name"])}</button>'
                for m in layer["modules"]]
        out.append(
            f'<div class="layer" data-layer="{_e(name)}">'
            f'<button class="layer-toggle" data-layer="{_e(name)}" '
            f'aria-expanded="false" aria-controls="{body_id}">'
            f'<span class="chevron">›</span>'
            f'<span class="layer-num">{i:02d}</span>'
            f'<span>{_e(name)}</span>'
            f'<span class="count">{len(layer["modules"])}</span></button>'
            f'<div class="layer-body hidden" id="{body_id}">'
            + "".join(items) + "</div></div>")
    return "".join(out)


_HTML_JS = r"""
const DATA = JSON.parse(document.getElementById("tree-data").textContent);
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
const search = $("#search"), clearBtn = $("#search-clear");
const noResults = $("#no-results"), hitCount = $("#hit-count");
const narrow = window.matchMedia("(max-width:860px)");
const byKey = new Map();
for (const l of DATA.layers) for (const m of l.modules)
  byKey.set(l.name + "/" + m.name, {layer: l, module: m});

const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
  .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
let currentKey = "";

function currentPath() { return currentKey; }
function setHash(key) {
  if (window.history && history.replaceState)
    history.replaceState(null, "", "#module=" + encodeURIComponent(key));
}
function parseHash() {
  const h = window.location.hash || "";
  if (!h.startsWith("#module=")) return "";
  try { return decodeURIComponent(h.slice(8)); } catch (_) { return ""; }
}
function showModule(key, updateHash = false) {
  const item = byKey.get(key);
  const path = $("#detail-path"), body = $("#detail-body");
  const copyBtn = $("#copy-path"), feedback = $("#copy-feedback");
  if (!item) {
    path.textContent = "选择左侧模块查看详情";
    body.textContent = "";
    currentKey = "";
    if (copyBtn) copyBtn.disabled = true;
    if (feedback) feedback.textContent = "";
    return;
  }
  currentKey = key;
  path.textContent = key;
  body.innerHTML =
    `<span class="tag">${esc(item.layer.name)}</span>` +
    `<span class="tag tag-ghost">${esc(item.layer.desc)}</span>` +
    `<pre class="doc">${esc(item.module.full || item.module.doc || "—")}</pre>`;
  if (copyBtn) copyBtn.disabled = false;
  if (feedback) feedback.textContent = "";
  if (updateHash) setHash(key);
  $$(".side-nav .module").forEach(b => b.classList.toggle("active",
    b.dataset.key === key));
}

function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText)
    return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
  const ta = document.createElement("textarea");
  ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
  ta.remove();
  return Promise.resolve(ok);
}
const copyBtn = $("#copy-path"), copyFeedback = $("#copy-feedback");
if (copyBtn) copyBtn.addEventListener("click", () => {
  const path = currentPath();
  if (!path) return;
  copyText(path).then(ok => {
    if (!copyFeedback) return;
    copyFeedback.textContent = ok ? "已复制路径" : "复制失败";
    setTimeout(() => { if (copyFeedback.textContent === (ok ? "已复制路径" : "复制失败")) copyFeedback.textContent = ""; }, 1500);
  });
});

$$(".side-nav .module").forEach(b => b.addEventListener("click",
  () => showModule(b.dataset.key, true)));

function setLayerOpen(layer, open) {
  const toggle = layer.querySelector(".layer-toggle");
  const body = layer.querySelector(".layer-body");
  if (!toggle || !body) return;
  toggle.setAttribute("aria-expanded", open ? "true" : "false");
  body.classList.toggle("hidden", !open);
}
function setGroupOpen(group, open) {
  const toggle = group.querySelector(".group-toggle");
  const body = group.querySelector(".group-body");
  if (!toggle || !body) return;
  toggle.setAttribute("aria-expanded", open ? "true" : "false");
  body.classList.toggle("hidden", !open);
}
function layerByName(name) {
  return $$(".side-nav .layer").find(l => l.dataset.layer === name) || null;
}
function activateLayer(name) {
  const layer = layerByName(name);
  if (!layer) return;
  const navDetails = $(".nav-details");
  if (navDetails) navDetails.open = true;
  setLayerOpen(layer, true);
  layer.scrollIntoView({block: "nearest"});
  const toggle = layer.querySelector(".layer-toggle");
  if (toggle) toggle.focus();
}
$$(".layer-toggle").forEach(btn => btn.addEventListener("click", () => {
  const layer = btn.closest(".layer");
  setLayerOpen(layer, btn.getAttribute("aria-expanded") !== "true");
}));
$$(".group-toggle").forEach(btn => btn.addEventListener("click", () => {
  const group = btn.closest(".module-group");
  setGroupOpen(group, btn.getAttribute("aria-expanded") !== "true");
}));
$$(".dep-card").forEach(card => card.addEventListener("click", e => {
  e.preventDefault();
  activateLayer(card.dataset.depLayer);
}));

function markText(el, q) {
  if (!q) return;
  const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walk.nextNode()) nodes.push(walk.currentNode);
  nodes.forEach(n => {
    const t = n.nodeValue, lower = t.toLowerCase();
    let pos = 0, i = lower.indexOf(q, pos);
    if (i < 0) return;
    const frag = document.createDocumentFragment();
    while (i >= 0) {
      if (i > pos) frag.appendChild(document.createTextNode(t.slice(pos, i)));
      const mk = document.createElement("mark");
      mk.textContent = t.slice(i, i + q.length);
      frag.appendChild(mk);
      pos = i + q.length;
      i = lower.indexOf(q, pos);
    }
    if (pos < t.length) frag.appendChild(document.createTextNode(t.slice(pos)));
    n.parentNode.replaceChild(frag, n);
  });
}
function clearMarks() {
  $$("mark").forEach(m => {
    const parent = m.parentNode;
    if (!parent) return;
    parent.replaceChild(document.createTextNode(m.textContent), m);
    parent.normalize();
  });
}

const index = new Map();
function add(key, text) {
  const el = document.querySelector(`[data-key="${key.replace(/"/g, '\\"')}"]`);
  if (el) index.set(key, {text: String(text).toLowerCase(), el});
}
for (const l of DATA.layers) for (const m of l.modules)
  add(`${l.name}/${m.name}`,
      `${l.name} ${l.desc} ${m.name} ${m.doc} ${m.full}`);
DATA.commands.forEach(([n, h], i) => add(`commands:${i}`, `${n} ${h} command 命令`));
DATA.tools.forEach(([n, d], i) => add(`tools:${i}`, `${n} ${d} tool 工具`));
DATA.cli_args.forEach(([n, h], i) => add(`cli:${i}`, `${n} ${h} cli 参数`));
DATA.env_vars.forEach((e, i) => add(`env:${i}`,
  `${e.var} ${e.desc} ${e.loc} environment env 环境变量`));
DATA.public_api.forEach(([n, m], i) => add(`api:${i}`, `${n} ${m} api 公开`));
DATA.config_keys.forEach((k, i) => add(`config:${i}`, `${k} config 配置键`));
DATA.tests.forEach((t, i) => add(`tests:${i}`, `${t} test 测试套件`));

function collapseAll() {
  $$(".side-nav .layer").forEach(layer => {
    setLayerOpen(layer, false);
    layer.classList.remove("hidden");
    layer.querySelectorAll(".module-group").forEach(group => {
      setGroupOpen(group, false);
      group.classList.remove("hidden");
    });
  });
}
function applySearch(raw) {
  const q = String(raw || "").trim().toLowerCase();
  clearMarks();
  let hits = 0;
  if (!q) {
    $$("[data-key]").forEach(el => el.classList.remove("hidden"));
    $$("[data-search-section]").forEach(el => el.classList.remove("hidden"));
    noResults.classList.remove("show");
    hitCount.textContent = "";
    collapseAll();
    return;
  }
  for (const [key, item] of index) {
    const hit = item.text.includes(q);
    item.el.classList.toggle("hidden", !hit);
    if (hit) { hits++; markText(item.el, q); }
  }
  $$(".side-nav .layer").forEach(layer => {
    const modules = [...layer.querySelectorAll(".module")];
    const any = modules.some(b => !b.classList.contains("hidden"));
    layer.classList.toggle("hidden", !any);
    if (any) setLayerOpen(layer, true);
    layer.querySelectorAll(".module-group").forEach(group => {
      const groupAny = [...group.querySelectorAll(".module")]
        .some(b => !b.classList.contains("hidden"));
      group.classList.toggle("hidden", !groupAny);
      if (groupAny) setGroupOpen(group, true);
    });
  });
  $$("[data-search-section]").forEach(section => {
    const any = [...section.querySelectorAll("[data-key]")]
      .some(el => !el.classList.contains("hidden"));
    section.classList.toggle("hidden", !any);
  });
  noResults.classList.toggle("show", hits === 0);
  hitCount.textContent = `命中 ${hits}`;
}
search.addEventListener("input", () => applySearch(search.value));
search.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    search.value = "";
    applySearch("");
    e.preventDefault();
  }
});
clearBtn.addEventListener("click", () => {
  search.value = ""; applySearch(""); search.focus();
});
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault(); search.focus();
  }
});

function syncPlaceholder() {
  search.placeholder = narrow.matches
    ? "搜索模块 / 命令 / 配置"
    : "搜索模块 / 命令 / 工具 / CLI / 环境变量 / API / 配置键 / 测试（Esc 清空）";
}
syncPlaceholder();
narrow.addEventListener("change", syncPlaceholder);

const layout = $(".doc-shell"), handle = $(".resize-handle");
const savedW = localStorage.getItem("tree-nav-w");
if (savedW) document.documentElement.style.setProperty("--nav-w", savedW + "px");
if (handle) handle.addEventListener("mousedown", e => {
  e.preventDefault();
  const move = ev => {
    const w = Math.min(420, Math.max(220,
      ev.clientX - layout.getBoundingClientRect().left));
    document.documentElement.style.setProperty("--nav-w", w + "px");
  };
  const up = () => {
    localStorage.setItem("tree-nav-w", parseFloat(
      getComputedStyle(document.documentElement).getPropertyValue("--nav-w")));
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", up);
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
});

const topLink = $(".top-link");
if (topLink) topLink.addEventListener("click", e => {
  e.preventDefault(); window.scrollTo({top: 0, behavior: "smooth"});
});

const navDetails = $(".nav-details");
if (navDetails && narrow.matches) navDetails.open = false;
if (navDetails) narrow.addEventListener("change", e => {
  navDetails.open = !e.matches;
});

function initialModule() {
  const hashed = parseHash();
  if (hashed && byKey.has(hashed)) { showModule(hashed, false); return; }
  const first = DATA.layers.find(l => l.modules.length > 0);
  if (first) showModule(`${first.name}/${first.modules[0].name}`, false);
}
initialModule();
window.addEventListener("hashchange", () => {
  const key = parseHash();
  if (key && byKey.has(key)) showModule(key, false);
  else initialModule();
});
"""


def render_html() -> str:
    """静态 HTML 编辑级架构文档（零依赖、确定性渲染）。"""
    import json as _json

    data = _html_data()
    payload = _json.dumps(data, ensure_ascii=False).replace("</", "<\\/")

    sections = [
        ("commands", "业务命令", ("命令", "说明"),
         [(f"`{n}`", h) for n, h in data["commands"]], "commands"),
        ("tools", "模型可见工具", ("工具", "说明"),
         [(f"`{n}`", d) for n, d in data["tools"]], "tools"),
        ("cli_args", "CLI 参数", ("参数", "说明"),
         [(f"`{n}`", h or "—") for n, h in data["cli_args"]], "cli"),
        ("env_vars", "环境变量", ("变量", "说明", "定义处"),
         [(f"`{e['var']}`", e["desc"], e["loc"]) for e in data["env_vars"]], "env"),
        ("public_api", "公开 API", ("符号", "来源模块"),
         [(f"`{n}`", m) for n, m in data["public_api"]], "api"),
    ]
    section_rows = []
    for _key, title, headers, rows, prefix in sections:
        table_cls = ' class="cli-table"' if prefix == "cli" else ""
        head = "".join(f'<th scope="col">{_e(h)}</th>' for h in headers)
        body = []
        for i, row in enumerate(rows):
            cells = "".join(
                (f'<td><code>{_e(c[1:-1])}</code></td>'
                 if c.startswith("`") and c.endswith("`") else f'<td>{_e(c)}</td>')
                for c in row)
            body.append(f'<tr data-key="{prefix}:{i}">{cells}</tr>')
        section_rows.append(
            f'<section class="doc-section" data-search-section>'
            f'<h2>{_e(title)}</h2><div class="table-wrap"><table{table_cls}>'
            f'<thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody>'
            f'</table></div></section>')

    cfg_lines = "".join(
        f'<span class="config-line" data-key="config:{i}">{_e(k)}</span>'
        for i, k in enumerate(data["config_keys"]))
    tests_list = "".join(
        f'<span class="tag" data-key="tests:{i}">{_e(t)}</span>'
        for i, t in enumerate(data["tests"]))

    nav = _html_nav(data["layers"])

    layer_count = len(data["layers"])
    layer_word = "一二三四五六七八九十"[layer_count - 1] if 0 < layer_count <= 10 else str(layer_count)
    total_modules = sum(len(l["modules"]) for l in data["layers"])
    dep_map = _html_dep_map(data["layers"])

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeepArche 功能实现树</title>
<style>{_HTML_CSS}</style>
</head>
<body id="top">
<header class="doc-header">
  <div class="kicker">DeepArche / architecture reference</div>
  <h1>功能实现树</h1>
  <p class="lede">由 <code>gen_feature_tree.py</code> 从模块、命令、工具、CLI、环境变量、API、配置键与测试套件直接采集生成；与代码事实一致，漂移检测挂全量回归。</p>
  <div class="meta-row">
    <span><b>{layer_count}</b> 层</span><span><b>{total_modules}</b> 模块</span>
    <span><b>{len(data['commands'])}</b> 业务命令</span>
    <span><b>{len(data['tools'])}</b> 模型工具</span>
    <span><b>{len(data['public_api'])}</b> 公开 API</span>
    <span><b>{len(data['tests'])}</b> 测试套件</span>
  </div>
</header>

<div class="search-bar">
  <input class="search" id="search" type="search" placeholder="搜索模块 / 命令 / 工具 / CLI / 环境变量 / API / 配置键 / 测试（Esc 清空）">
  <output class="hit-count" id="hit-count" aria-live="polite"></output>
  <button class="search-clear" id="search-clear" type="button">清空</button>
</div>

<div class="doc-shell">
  <div class="resize-handle" title="拖动调整侧栏宽度"></div>
  <details class="nav-details" open>
    <summary>层与模块导航</summary>
    <nav class="side-nav" id="nav" aria-label="层与模块导航">{nav}</nav>
  </details>
  <main>
    <div id="no-results">无匹配</div>
    <section class="doc-section" id="deps">
      <h2><span class="section-num">01</span> {layer_word}层依赖</h2>
      <p class="section-note">平台/产品依赖方向；层内模块不在此图平铺。</p>
      {dep_map}
    </section>
    <section class="doc-section" id="modules">
      <h2><span class="section-num">02</span> 模块详情</h2>
      <div class="module-detail">
        <h3 id="detail-title"><span id="detail-path">选择左侧模块查看详情</span></h3>
        <div class="detail-actions">
          <button class="copy-btn" id="copy-path" type="button">复制路径</button>
          <output class="copy-feedback" id="copy-feedback" aria-live="polite"></output>
        </div>
        <div id="detail-body"></div>
      </div>
    </section>
    <section class="doc-section" id="access">
      <h2><span class="section-num">03</span> 接入点总览</h2>
      <p class="section-note">业务命令、模型工具、CLI、环境变量与公开 API。</p>
      {''.join(section_rows)}
    </section>
    <section class="doc-section" id="config" data-search-section>
      <h2><span class="section-num">04</span> 配置键</h2>
      <p class="section-note">权威基准：<code>deeparche.example.toml</code>；本地级优先于用户级。</p>
      <div class="config-list">{cfg_lines}</div>
    </section>
    <section class="doc-section" id="tests" data-search-section>
      <h2><span class="section-num">05</span> 测试套件</h2>
      <p class="section-note">全量回归入口：<code>run_all_tests.py</code>。</p>
      <div>{tests_list}</div>
    </section>
  </main>
  <aside class="toc" aria-label="目录">
    <div class="toc-title">目录</div>
    <a href="#deps">01 依赖</a>
    <a href="#modules">02 模块</a>
    <a href="#access">03 接入点</a>
    <a href="#config">04 配置键</a>
    <a href="#tests">05 测试</a>
  </aside>
</div>

<footer>
  <span>DeepArche 功能实现树</span>
  <span>·</span>
  <span>scripts/gen_feature_tree.py 确定性渲染（无时间戳）</span>
  <span>·</span>
  <span>check_feature_tree.py 挂全量回归——漂移即红</span>
  <span>·</span>
  <a class="top-link" href="#top">回到顶部</a>
</footer>

<script id="tree-data" type="application/json">{payload}</script>
<script>{_HTML_JS}</script>
</body>
</html>
"""

def _replace_region(content: str, new_body: str) -> str:
    start = content.index(MARK_START)
    end = content.index(MARK_END)
    return (content[:start + len(MARK_START)] + "\n\n" + new_body + "\n\n"
            + content[end:])


def main() -> int:
    parser = argparse.ArgumentParser(description="功能实现树生成器")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--write", action="store_true", help="写回 ARCHITECTURE.md 生成区")
    group.add_argument("--check", action="store_true", help="漂移检测（不一致退出码 1）")
    parser.add_argument("--mermaid", metavar="FILE", help="Mermaid 独立输出文件（依赖图+mindmap 合并；可选）")
    parser.add_argument("--html", metavar="FILE", help="静态 HTML 全景页输出（阶段 3——交互树；可选）")
    args = parser.parse_args()

    body = render()
    if args.mermaid:
        Path(args.mermaid).write_text(
            _mermaid_deps() + "\n\n" + _mermaid_mindmap() + "\n",
            encoding="utf-8")
        print(f"Mermaid 已输出: {args.mermaid}")
    if args.html:
        Path(args.html).write_text(render_html(), encoding="utf-8")
        print(f"HTML 全景页已输出: {args.html}")
    if args.mermaid or args.html:
        return 0  # 文件输出模式——不再打印渲染正文

    if args.write:
        content = ARCH_FILE.read_text(encoding="utf-8")
        ARCH_FILE.write_text(_replace_region(content, body), encoding="utf-8")
        print(f"生成区已写回: {ARCH_FILE}")
        return 0

    if args.check:
        content = ARCH_FILE.read_text(encoding="utf-8")
        start = content.index(MARK_START) + len(MARK_START)
        end = content.index(MARK_END)
        current = content[start:end].strip()
        if current == body.strip():
            print("✅ 功能实现树与代码一致（无漂移）")
            return 0
        print("❌ 功能实现树已漂移（代码与文档生成区不一致）")
        print("   修复: python scripts/gen_feature_tree.py --write")
        # 打印差异首行便于定位
        cur_lines, new_lines = current.splitlines(), body.splitlines()
        for i in range(max(len(cur_lines), len(new_lines))):
            c = cur_lines[i] if i < len(cur_lines) else "<缺失>"
            n = new_lines[i] if i < len(new_lines) else "<缺失>"
            if c != n:
                print(f"   首个差异（第 {i + 1} 行）:")
                print(f"      文档: {c[:100]}")
                print(f"      代码: {n[:100]}")
                break
        return 1

    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
