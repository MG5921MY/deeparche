"""示例资产定位器（**单源**——T8 2026-10-06）。

一句话职责：集中回答"有哪些配置示例资产、在哪、叫什么、有哪些节/键、
`deeparche config init` 把它们落到哪"。**三个消费方共用同一份目录**（不得各自维护）：

1. `deeparche config init`（`product/orch/actions/config.py::init_config`）——生成的**就是**这些资产；
2. `config_info` 工具（`product/tools/packs/config_info/config_info_tool.py`）——查的**也是**这些资产；
3. 守卫（`tests/test_config_info.py`）——机械断言"init 能产出的 ⊇ 说明书能查到的"。

由此得到的性质（用户 2026-10-06 裁定）：**改配置设计只改资产本身**——节/键索引
（节的说明 = 资产里该节上方的**注释块**）与可粘贴片段都从**资产文本机械派生**；
不新增任何"需要单独维护的散文式说明书"。

分层：本模块只做"资产目录 + 文本机械解析"（stdlib + 包定位）——不 import 平台层。
可粘贴片段由 `orch/subagent_models.py::render_config_snippet` **单源**生成（调用方传入）。
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

# ============================================================
# 资产目录（**唯一**——新资产只加在这里；T8b 搬迁时也只改这里）
# T8b 2026-10-06：单一示例根 `deeparche/examples/`——`config/`（用户配置示例，
# `deeparche config init` 的模板源）+ `dev/`（开发示例，只读）。索引见
# `examples/README.md`；`tool` 资产是**产品包**（`product/tools/packs/`）兼示例。
# ============================================================


@dataclass(frozen=True)
class ExampleAsset:
    """一份示例资产（文件或目录）。

    Attributes:
        key: 稳定标识（命令面/报告/守卫引用它，不用文件名）
        kind: 类别（`config` / `permissions` / `agent` / `tool` / `channel`）——topic 关键词
        label: 中文说明（展示用）
        pkg_rel: **包内相对路径**（安装落位）；源码检出时同路径在包根下。
            T8b 2026-10-06：资产全部收进**包内单一示例根** `examples/`
            （`examples/config/` 用户配置示例 + `examples/dev/` 开发示例），
            不再有"仓库根例外"
        target: 示例资产的落点（**相对配置层目录**；CLI `config init` 只落 default_init）
        default_init: `deeparche config init` 是否落位
        index_file: 目录资产的索引文件（相对 `pkg_rel`）；文件资产留空
        note: 落位/使用上的机械提示（可空）
    """

    key: str
    kind: str
    label: str
    pkg_rel: str
    target: str
    default_init: bool = False
    index_file: str = ""
    note: str = ""


EXAMPLE_ASSETS: tuple[ExampleAsset, ...] = (
    ExampleAsset(
        key="config", kind="config", label="主配置",
        pkg_rel="examples/config/deeparche.example.toml", target="deeparche.toml",
        default_init=True,
        note="deeparche config init 缺省生成的即本资产（全文注释版）"),
    ExampleAsset(
        key="permissions", kind="permissions", label="权限",
        pkg_rel="examples/config/permissions.example.toml", target="permissions.toml",
        default_init=True,
        note="与 deeparche.toml 同层；审批与规则都在这里"),
    ExampleAsset(
        key="agent", kind="agent", label="智能体预设（agents 开发示例）",
        pkg_rel="examples/config/agent.example.toml",
        target="agents/example_agent/agent.toml",
        note="中性最小示例；复制到 agents/<名>/agent.toml 即生效（可另放 system.md）"),
    ExampleAsset(
        key="tool", kind="tool", label="工具开发示例（manifest + entry 包）",
        pkg_rel="product/tools/packs/code_index", target="tools/code_index",
        index_file="tool.toml",
        note="整包示例；复制后需在 [tools] paths 声明才加载"),
    ExampleAsset(
        key="channel", kind="channel", label="渠道 manifest（字段参考）",
        pkg_rel="examples/config/channel.example.toml",
        target="channels/example_channel/channel.toml",
        default_init=False,
        note="字段参考；复制到 .deeparche/channels/example_channel/channel.toml；"
             "启用前补 entry/tools"),
)

# 关键词别名（topic 用节名命中不到时按 kind/别名落到资产）——**只增不减**
_ALIASES: dict[str, tuple[str, ...]] = {
    "config": ("deeparche", "主配置", "init"),
    "permissions": ("permission", "权限", "approval", "审批"),
    "agent": ("agents", "preset", "presets", "智能体"),
    "tool": ("tools", "pack", "packs", "工具"),
    "channel": ("channels", "渠道", "manifest"),
}


def assets() -> tuple[ExampleAsset, ...]:
    """全部示例资产（目录顺序稳定——展示与守卫都用它）。"""
    return EXAMPLE_ASSETS


def asset(key: str) -> ExampleAsset | None:
    """按稳定标识取资产（未知返回 None——调用方可见报错）。"""
    for a in EXAMPLE_ASSETS:
        if a.key == key:
            return a
    return None


def assets_of_kind(kind: str) -> tuple[ExampleAsset, ...]:
    """按类别取资产（`--examples agents` 这类命令面入参）。"""
    k = str(kind or "").strip().lower()
    return tuple(a for a in EXAMPLE_ASSETS if a.kind == k or a.key == k)


def kinds() -> tuple[str, ...]:
    """全部类别（命令面 `--examples` 的合法取值，去重保序）。"""
    seen: list[str] = []
    for a in EXAMPLE_ASSETS:
        if a.kind not in seen:
            seen.append(a.kind)
    return tuple(seen)


def _pkg_root() -> Path:
    """包根（`deeparche/`）——与 `orch.config.example_template` 同源推导。"""
    import deeparche
    return Path(deeparche.__file__).resolve().parent


def pkg_rel_of(key: str) -> str:
    """资产包内相对路径（未知 key ⇒ **KeyError**——fail-visible，不返回空串）。"""
    a = asset(key)
    if a is None:
        raise KeyError(f"未知示例资产 {key!r}（可选："
                       f"{', '.join(x.key for x in EXAMPLE_ASSETS)}）")
    return a.pkg_rel


def locate(a: ExampleAsset) -> Path | None:
    """资产实际路径（**已安装 / 源码检出**——都不存在返回 None）。

    布局（T8b 2026-10-06：资产全部收进**包内** `examples/`——仓库根例外消失）：
    1. 主基准：`<包根>/<pkg_rel>`（安装后 = site-packages 落位；源码检出时
       包根 = `<仓库根>/code/deeparche`——两种布局同一条路径，无需分叉）；
    2. 历史回退：`<包根>/../..`（T8b 前的仓库根布局——**不服务本目录任何
       资产**，仅保留给 `locate_by_name` 传任意相对路径的旧调用方）。
    """
    root = _pkg_root()
    for base in (root, root.parent.parent):
        candidate = base / a.pkg_rel
        if candidate.exists():
            return candidate
    return None


def locate_by_name(name: str) -> Path | None:
    """按**文件名/相对路径**定位示例（`example_template` 的兼容入口）。

    先按目录里的资产匹配（key / 文件名 / pkg_rel），再退回历史双候选写法
    （调用方传任意名字时的旧行为——逐字节不变）。
    """
    raw = str(name or "").strip()
    if not raw:
        return None
    for a in EXAMPLE_ASSETS:
        if raw in (a.key, a.pkg_rel, Path(a.pkg_rel).name):
            found = locate(a)
            if found is not None:
                return found
    root = _pkg_root()
    for base in (root, root.parent.parent):
        candidate = base / raw
        if candidate.is_file():
            return candidate
    return None


def repo_relative(path) -> str:
    """**仓库内相对路径**（展示用；源码检出下可算，否则回退绝对路径）。

    与 `locate` 同源（同一组候选基准）——不得在别处再推一次布局。
    """
    candidate = Path(path) if path is not None else None
    if candidate is None:
        return ""
    root = _pkg_root()
    for base in (root, root.parent.parent):
        try:
            return str(candidate.relative_to(base)).replace("\\", "/")
        except ValueError:
            continue
    return str(candidate)


def index_path(a: ExampleAsset) -> Path | None:
    """资产**索引文本**的路径（文件资产=自身；目录资产=其 manifest）。"""
    found = locate(a)
    if found is None:
        return None
    if found.is_dir():
        return (found / a.index_file) if a.index_file else None
    return found


def init_targets(layer_dir: Path) -> tuple[tuple[ExampleAsset, Path], ...]:
    """示例资产的 `(资产, 落点)` 清单（**全部**资产——调用方按需过滤）。

    落点 = 配置层目录 + 资产声明的 `target`（与"读写同址"同一规则）。
    """
    base = Path(layer_dir)
    return tuple((a, base / Path(a.target)) for a in EXAMPLE_ASSETS)


# ============================================================
# 机械索引（节/键/说明/值——**全部从资产文本派生**，无散文第二份）
# ============================================================

# 节头（列 0；注释形态白名单同源）：`[name]` / `[[name]]`（可选行内注释）
_SEGMENT = r'(?:[A-Za-z_][A-Za-z0-9_\-]*|"[^"]*")'
_HEADER_RE = re.compile(
    rf"^\[\[?\s*(?P<name>{_SEGMENT}(?:\.{_SEGMENT})*)\s*\]\]?\s*(?:#.*)?$")
# 键行（列 0）：`key = value`
_KEY_RE = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<rest>.*)$")

# 当前模板顶部的历史指针（只用于导航，不是当前配置说明）。
# `_doc_block` 机械派生节说明时跳过它——HISTORY 不进入 config_info 当前答案。
_HISTORY_POINTER = "历史/迁移/旧键说明：见同目录 HISTORY.md"

# 值续行上限（多行数组/内联表——超限即"不可机械提取"，不静默编造）
_MAX_VALUE_LINES = 80

# 注释里的散文占位（不是当前键；config_info 不得把它们列成键）
_PSEUDO_KEY_NAMES = frozenset({
    "off", "smart", "always", "false", "X_mode", "replace",
})


@dataclass(frozen=True)
class ExampleKey:
    """节内一个键（值可为 None = 资产文本里跨行/含注释——不可机械提取）。"""

    name: str
    doc: str
    value: object | None
    raw: str
    line: int
    commented: bool = False


@dataclass(frozen=True)
class ExampleSection:
    """资产里一个节（含节说明 = 上方注释块 + 节内键）。"""

    asset_key: str
    name: str
    line: int
    commented: bool
    doc: str
    keys: tuple[ExampleKey, ...]
    array: bool = False

    def snippet_values(self) -> dict[str, object]:
        """可粘贴片段用值（**只含可机械提取的键**——其余由调用方可见声明）。"""
        return {k.name: k.value for k in self.keys if k.value is not None}

    def unextractable(self) -> tuple[str, ...]:
        """不可机械提取的键名（跨行/含注释——调用方须**可见**说明，不编造）。"""
        return tuple(k.name for k in self.keys if k.value is None)

    def key(self, name: str) -> ExampleKey | None:
        for k in self.keys:
            if k.name == str(name or "").strip():
                return k
        return None


def _structure_line(line: str) -> tuple[str, bool] | None:
    """列 0 的代码/注释行 → `(内容, 是否注释)`；缩进行/空行 → None。

    为什么要求**列 0**：资产里的正文里大量出现"缩进的示例行"
    （`#   [permissions]` / `#   rules = [`）——它们是**散文示例**，不是
    真实的节/键；只看列 0 才能把"结构化声明"与"讲解文字"分开（机械、可复核）。
    """
    if not line or line[:1] in (" ", "\t"):
        return None
    if line.startswith("#"):
        content = line[1:]
        if content.startswith(" "):
            content = content[1:]
        return content.rstrip(), True
    return line.rstrip(), False


def _doc_block(lines: list[str], idx: int) -> str:
    """`idx` 上方的**连续列 0 注释块**（到空行/非注释/键行为止）——节/键说明来源。

    为什么遇到"键行"就停：示例资产里一个节的**注释键**往往紧跟下一个节头
    （两者之间没有空行）——若不停，下一节的"说明"会把上一节的注释键整片吞进来
    （机械派生的常见坑：说明与对象错位）。键行（`key = value`）是声明，
    不是说明 ⇒ 边界。
    """
    out: list[str] = []
    i = idx - 1
    while i >= 0:
        line = lines[i]
        if not line.strip():
            break
        if line[:1] in (" ", "\t") or not line.startswith("#"):
            break
        content = line[1:]
        if content.startswith(" "):
            content = content[1:]
        if content.strip() == _HISTORY_POINTER:
            i -= 1
            continue
        if _KEY_RE.match(content):
            break
        out.append(content.rstrip())
        i -= 1
    out.reverse()
    return "\n".join(out).strip("\n")


def _open_collection(text: str) -> bool:
    """值是否仍是未闭合的 TOML 数组/内联表（跨行值续接判据）。"""
    s = str(text or "").lstrip()
    if not s or s[0] not in "[{":
        return False
    depth = 0
    quote = ""
    escaped = False
    for ch in s:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
    return depth > 0


def _parse_value(lines: list[str], idx: int,
                 rest: str) -> tuple[object | None, str]:
    """键值解析（`rest` → Python 对象）——跨行值有界拼接。

    级联（每一步都**实测**，不猜）：原样 → 去行内注释 → 逐行拼接（≤ 上限）。
    全失败 ⇒ `(None, 首行原文)`——调用方**可见**声明（不静默丢弃）。
    """
    probe = rest
    for _ in range(_MAX_VALUE_LINES):
        for candidate in (probe, probe.split(" #", 1)[0] if " #" in probe else probe):
            try:
                return tomllib.loads(f"__v = {candidate}")["__v"], probe
            except Exception:            # noqa: BLE001 —— 解析失败=继续级联
                continue
        nxt = idx + len(probe.splitlines())
        if nxt >= len(lines):
            break
        open_collection = _open_collection(probe)
        if not lines[nxt].strip():
            if open_collection:
                probe = probe + "\n"   # TOML 数组/内联表允许空行
                continue
            break
        following = _structure_line(lines[nxt])
        if (following is not None and not open_collection
                and (_HEADER_RE.match(following[0])
                     or _KEY_RE.match(following[0]))):
            break                        # 下一行是新的节/键 ⇒ 值到此结束
        probe = probe + "\n" + lines[nxt]
    return None, rest


def derive_sections(text: str, asset_key: str) -> tuple[ExampleSection, ...]:
    """资产文本 → 节索引（**纯函数**——守卫可直接喂文本）。

    规则（全部机械）：
    - 节头 = 列 0 的 `[name]`/`[[name]]`（**注释形态也算**——本项目示例资产里
      可选节大量以 `# [subagent]` 形态存在，那正是用户要查的对象）；
    - 节说明 = 节头上方的连续列 0 注释块；
    - 节内键 = 节头之后**同一非空区段**内的 `key = value`（含注释形态）；
      空行使该节收口（避免把后面的散文示例误认成键）；
    - 值经 `tomllib` **实测**解析（跨行有界拼接）；失败 ⇒ 该键标为"不可提取"。
    """
    lines = text.splitlines()
    sections: list[ExampleSection] = []
    indices: dict[str, int] = {}
    current: int | None = None          # sections 下标
    open_keys = False                   # 当前节是否仍在"键区段"内
    for idx, line in enumerate(lines):
        if not line.strip():
            open_keys = False
            continue
        struct = _structure_line(line)
        if struct is None:
            continue
        content, commented = struct
        header = _HEADER_RE.match(content)
        if header:
            name = header.group("name")
            if name in indices:
                old_idx = indices[name]
                if sections[old_idx].commented and not commented:
                    sections[old_idx] = ExampleSection(
                        asset_key=asset_key, name=name, line=idx + 1,
                        commented=False, doc=_doc_block(lines, idx), keys=(),
                        array=content.startswith("[["))
                    current = old_idx
                    open_keys = True
                else:
                    current = None
                    open_keys = False
                continue
            indices[name] = len(sections)
            sections.append(ExampleSection(
                asset_key=asset_key, name=name, line=idx + 1,
                commented=commented, doc=_doc_block(lines, idx), keys=(),
                array=content.startswith("[[")))
            current = len(sections) - 1
            open_keys = True
            continue
        if current is None or not open_keys:
            continue
        key = _KEY_RE.match(content)
        if key is None or key.group("name") in _PSEUDO_KEY_NAMES:
            continue
        value, raw = _parse_value(lines, idx, key.group("rest"))
        inline = ""
        if " #" in key.group("rest"):
            inline = key.group("rest").split(" #", 1)[1].strip()
        doc = _doc_block(lines, idx)
        if inline:
            doc = f"{doc}\n{inline}".strip() if doc else inline
        sections[current] = _with_key(sections[current], ExampleKey(
            name=key.group("name"), doc=doc, value=value,
            raw=raw.strip(), line=idx + 1, commented=commented))
    return tuple(sections)


def _with_key(section: ExampleSection, key: ExampleKey) -> ExampleSection:
    """追加键；同名重复时 **active 优先，否则首值优先**（key/snippet 同源）。"""
    keys = list(section.keys)
    for i, old in enumerate(keys):
        if old.name != key.name:
            continue
        if old.commented and not key.commented:
            keys[i] = key
        return ExampleSection(
            asset_key=section.asset_key, name=section.name, line=section.line,
            commented=section.commented, doc=section.doc,
            keys=tuple(keys), array=section.array)
    keys.append(key)
    return ExampleSection(
        asset_key=section.asset_key, name=section.name, line=section.line,
        commented=section.commented, doc=section.doc,
        keys=tuple(keys), array=section.array)


def index_asset(a: ExampleAsset) -> tuple[ExampleSection, ...]:
    """某资产的节索引（资产缺失 ⇒ **空**——调用方须可见说明，不编造）。"""
    path = index_path(a)
    if path is None or not path.is_file():
        return ()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ()
    return derive_sections(text, a.key)


def all_sections() -> tuple[tuple[ExampleAsset, ExampleSection], ...]:
    """全资产节索引（资产顺序 × 节出现顺序——**确定性**）。"""
    rows: list[tuple[ExampleAsset, ExampleSection]] = []
    for a in EXAMPLE_ASSETS:
        for section in index_asset(a):
            rows.append((a, section))
    return tuple(rows)


# ============================================================
# topic 检索（节名优先 → 关键词/类别兜底；问不到 ⇒ 调用方可见失败）
# ============================================================


def topics() -> tuple[str, ...]:
    """可用主题清单（节名 + 类别 + 别名——去重保序）。

    未知主题时**必须**把它给出去（"问不到 ⇒ 可见失败并列出可用主题"），
    所以本函数是数据面唯一的"可用主题"来源（不编造、不硬编码文案）。
    """
    out: list[str] = []
    for _asset, section in all_sections():
        if section.name not in out:
            out.append(section.name)
    for kind in kinds():
        if kind not in out:
            out.append(kind)
    for kind, aliases in _ALIASES.items():
        for alias in aliases:
            if alias not in out:
                out.append(alias)
    return tuple(out)


def section_matches(topic: str) -> tuple[tuple[ExampleAsset, ExampleSection], ...]:
    """按节名检索（精确 → 末段名 → 前缀），**未启用节优先于注释节**。

    `topic="mimo"` 能命中 `[providers.mimo]`（末段名）；`topic="models"` 能命中
    `[models."*"]` 等（前缀）；多命中时调用方给出首选 + 其余候选。
    """
    t = str(topic or "").strip().lower()
    if not t:
        return ()
    rows = all_sections()
    order = {a.key: i for i, a in enumerate(EXAMPLE_ASSETS)}

    def _rank(rows_in: list[tuple[ExampleAsset, ExampleSection]]) -> list:
        # 启用节（资产里真实存在）优先于注释节；节名与资产类别同名时优先该
        # 类别资产（topic=agent → agent.example.toml 的 [agent]，而不是主配置
        # 的同名全局节）；再按**资产目录顺序**（`topic=tools` 命中主配置
        # [tools]，而不是 agent 预设资产里的同名节）；最后按行号（确定性）。
        return sorted(rows_in, key=lambda r: (r[1].commented,
                                             r[0].kind != t,
                                             order.get(r[0].key, 99),
                                             r[1].line))

    exact = [(a, s) for a, s in rows if s.name.lower() == t]
    if exact:
        return tuple(_rank(exact))
    tail = [(a, s) for a, s in rows if s.name.lower().split(".")[-1] == t]
    if tail:
        return tuple(_rank(tail))
    prefixed = [(a, s) for a, s in rows if s.name.lower().startswith(t + ".")]
    return tuple(_rank(prefixed))


def alias_kinds(topic: str) -> tuple[str, ...]:
    """topic 命中的**类别**（节名都问不到时按类别落到资产）。"""
    t = str(topic or "").strip().lower()
    hits: list[str] = []
    for kind, aliases in _ALIASES.items():
        if t == kind or t in aliases:
            hits.append(kind)
    return tuple(hits)


def asset_sections(a: ExampleAsset) -> tuple[ExampleSection, ...]:
    """某资产的全部节（类别级命中时列出——仍来自同一份机械索引）。"""
    return index_asset(a)
