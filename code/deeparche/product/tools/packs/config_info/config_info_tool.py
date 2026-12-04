"""`config_info` 工具注册——**配置说明书查询手册**（T8 2026-10-06）。

职责（用户 2026-10-06 裁定）：回答「想要某功能，正确的配置是什么」——
解决两件事：① 模型需要某功能却**不知道如何描述/如何配置**；
② 用户不知道怎么配时可让 AI 查手册。

**本质 = 查询手册**（不是第二条配置路线）：只读、只报告，不写任何文件。
内容**全部来自示例资产本身**（`product/assets/example_assets.py` 单源定位器 +
`orch/subagent_models.py::render_config_snippet` 单源片段生成器）：
- 节/键的说明 = 资产里该节/键上方的**注释块**（机械派生，不另写散文说明书）；
- 可粘贴片段 = 统一片段生成器（与 F9 拒绝提示**同一函数**）；
- 改配置设计 ⇒ **只改资产**，本工具的答案自动跟随。

只读边界（硬）：
- `read_only=True` / `risk_level="low"` / `path_args=()`；
- **不读用户配置内容**——最多报**生效配置层的绝对路径**（`resolve_config_source`
  只做存在性判定，不解析内容）；
- 不写任何文件（查看/修改用户配置走 file/shell 工具 + 审批链）。

分层：本层是**产品级**工具（要读产品资产）⇒ 走 `product/tools/**`；
`builtin` 不得反向依赖 product（分层守卫）。片段生成器经 `deeparche.orch.subagent`
（产品契约面）引用——`builtin/` 不参与。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from deeparche.core.tools import ToolRegistry

# 片段生成器**单源**（F9 拒绝提示与本说明书同一函数）——经产品契约面
# `deeparche.orch.subagent` 再导出（该模块在 PRODUCT_PLATFORM_ALLOWED 内）
from deeparche.orch.subagent import render_config_snippet

from deeparche.product.assets import example_assets as _assets

# 说明块/片段行的展示上限（超限**可见**截断——不静默丢信息）
_DOC_MAX_LINES = 60
_SNIPPET_MAX_KEYS = 25
_TOPIC_LIST_MAX = 40


def _clip_doc(doc: str) -> str:
    """节/键说明的展示裁剪（超限显式标注——不静默截断）。"""
    lines = str(doc or "").splitlines()
    if not lines:
        return "（资产未给该节/键单独注释——以资产原文为准）"
    if len(lines) > _DOC_MAX_LINES:
        return "\n".join(lines[:_DOC_MAX_LINES]) + \
            f"\n…（说明较长——已截断，共 {len(lines)} 行；完整见资产原文）"
    return "\n".join(lines)


def _snippet(section, keys_filter: str = "") -> str:
    """节/键 → **可粘贴片段**（统一片段生成器；只含可机械提取的键）。

    不可机械提取的键（跨行/含注释）**可见**列在片段之后——不静默丢弃。

    N8-1（2026-10-06）：返回块**以空行收尾**——片段与随后的元信息行
    （`资产：` / `init 落位：` / 生效配置层…）之间有明确空白边界，
    人和模型都能一眼看出"可粘贴"到哪一行结束（不必猜边界）。
    """
    values = section.snippet_values()
    if keys_filter:
        values = ({keys_filter: values[keys_filter]}
                  if keys_filter in values else {})
        dropped = [n for n in section.unextractable() if n == keys_filter]
    else:
        dropped = list(section.unextractable())
    if len(values) > _SNIPPET_MAX_KEYS:
        kept = dict(list(values.items())[:_SNIPPET_MAX_KEYS])
        dropped = dropped + [k for k in values if k not in kept]
        values = kept
    text = render_config_snippet(section.name, values,
                                 array=bool(getattr(section, "array", False)))
    if dropped:
        text += (f"\n（以下键的值在资产里跨行/含注释——不可机械提取，未纳入片段："
                 f"{', '.join(dropped)}——见资产原文）")
    return text + "\n"


def _layer_info(work_dir: str) -> str:
    """生效配置层（**只报路径**——不读内容）或"内置默认"。"""
    from deeparche.product.orch.config import resolve_config_source, source_dir
    src = resolve_config_source(work_dir)
    composition = (
        "组合模式：来源层唯一（不跨层合并）；集合字段按各自 `*_mode`："
        "extend（默认集 + 声明）/ replace（仅声明）；"
        "permissions.rules_mode=extend|replace；"
        "permissions.rules 逐资源匹配、同资源 deny > allow；"
        "跨资源 deny > ask > allow；"
        "映射按节声明，数组整体替换")
    if src.dir is None:
        return (f"生效配置层：内置默认（无任何配置文件）；"
                f"写操作将创建 {source_dir(work_dir)}\n{composition}")
    return (f"生效配置层：{src.dir}（{src.label}——只报路径，不读内容）"
            f"\n{composition}")


def _asset_info(a, section=None) -> list[str]:
    """资产路径三件套（仓库内相对 / 包内 / 实测绝对）——**只报路径**。"""
    found = _assets.locate(a)
    lines = [f"资产：{a.pkg_rel}（{a.label}）"]
    if found is not None:
        lines.append(f"仓库内相对路径：{_assets.repo_relative(found)}")
    lines.append(f"资产实测路径："
                 f"{found if found is not None else '未找到（当前布局缺失）'}")
    if found is not None and section is not None:
        lines.append(f"来源位置：{_assets.repo_relative(_assets.index_path(a))}"
                     f" 第 {section.line} 行"
                     + ("（资产内为**注释**形态——取消注释即生效）"
                        if section.commented else ""))
    lines.append(f"init 落位：{a.target}"
                 + ("（deeparche config init）" if a.default_init
                    else "（示例资产；deeparche config init 不自动落位，按路径手动复制）"))
    if a.note:
        lines.append(f"提示：{a.note}")
    return lines


#: 扩展契约的**唯一权威文档**（包内、随 wheel 发行）。本工具的"扩展/自建"通道**机械派生**
#: 它的章节——不另写一份说明（单路维护；见 `.tasks/PLAN/执行方案-工具陈旧根治与扩展契约
#: 单一来源-20261011.md` 与 `tests/test_extend_contract_doc.py` 的守卫）。
_EXTEND_DOC = Path(__file__).resolve().parents[4] / "docs" / "extending.md"

#: 触发"扩展契约"通道的主题词（路由别名——与 `_assets` 的 `_ALIASES` 同性质）
_EXTEND_TOPICS = ("extend", "extension", "pack", "扩展", "扩展点", "自建")

#: 单章节正文的展示上限（超限**可见**截断——不静默丢信息）
_EXTEND_MAX_LINES = 80


def _extend_sections() -> list[tuple[str, str]]:
    """把扩展契约文档按 `## ` 标题切成 `(标题, 正文)`（机械派生，不解析语义）。"""
    if not _EXTEND_DOC.is_file():
        return []
    out: list[tuple[str, str]] = []
    title = ""
    buf: list[str] = []
    for line in _EXTEND_DOC.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            if title:
                out.append((title, "\n".join(buf).strip()))
            title, buf = line[3:].strip(), []
        elif title:
            buf.append(line)
    if title:
        out.append((title, "\n".join(buf).strip()))
    return out


def _extend_doc_info() -> list[str]:
    return [
        f"文档（唯一权威）：{_EXTEND_DOC}",
        "边界：**写盘 ≠ 立即生效**——声明的能力在下次启动或热重载后才注册"
        "（见 §1.1「注册的生效时机」）",
    ]


def _extend_answer(sel: str) -> list[str]:
    """扩展契约通道：`sel` 空 ⇒ 章节目录；否则按**章节号或标题关键词**取正文。"""
    secs = _extend_sections()
    if not secs:
        return [f"扩展契约文档不可用：{_EXTEND_DOC}（包内文档缺失——检查安装完整性）"]
    q = str(sel or "").strip().lower()
    if not q:
        out = ["扩展契约（自建工具包 / 智能体预设 / Skills / MCP 的代码级约定）——章节："]
        out.extend(f"  {i}. {t}" for i, (t, _b) in enumerate(secs, 1))
        out.append("")
        out.append("取正文：key=<章节号|标题关键词>（如 key=1 / key=工具包 / key=生效时机）")
        out.extend(_extend_doc_info())
        return out
    for i, (title, body) in enumerate(secs, 1):
        if q == str(i) or q in title.lower():
            lines = body.splitlines()
            out = [f"扩展契约 · {title}", "", *lines[:_EXTEND_MAX_LINES]]
            if len(lines) > _EXTEND_MAX_LINES:
                out.append(f"…（已截断，共 {len(lines)} 行——完整见文档原文）")
            out.append("")
            out.extend(_extend_doc_info())
            return out
    return [
        f"扩展契约：未命中 key={sel!r}（**不编造**）",
        "可用章节：" + "; ".join(f"{i}. {t}" for i, (t, _b) in enumerate(secs, 1)),
        *_extend_doc_info(),
    ]


def _usable_topics() -> list[str]:
    """可用主题（节名首段 + 类别——**机械派生**，不硬编码文案）。"""
    out: list[str] = []
    for _a, section in _assets.all_sections():
        head = section.name.split(".")[0]
        if head not in out:
            out.append(head)
    for kind in _assets.kinds():
        if kind not in out:
            out.append(kind)
    # 扩展契约通道（自建工具包 / 智能体预设 / Skills / MCP——`topic=extend`）
    if "extend" not in out:
        out.append("extend")
    return out[:_TOPIC_LIST_MAX]


def _no_hit(topic: str) -> str:
    return "\n".join([
        f"配置说明书：未命中 topic={topic!r}（**不编造**——以下为可用主题）",
        "可用主题（节名/类别）：" + ", ".join(_usable_topics()),
        "子节用完整名查询，如 topic=providers.mimo / "
        "topic=models.\"*\" / topic=permissions / topic=agent",
        "生成默认配置模板：deeparche config init"
        "（示例资产需按上方路径手动复制）",
    ])


def _section_answer(a, section, keys_filter: str) -> list[str]:
    """命中节（可选 key）→ 说明书行：说明 + 片段 + 资产路径 + 生效层。"""
    out = ["配置说明书 · topic=" + section.name
           + (f" · key={keys_filter}" if keys_filter else ""),
           f"命中：示例资产 {a.pkg_rel} 的节 [{section.name}]"
           + ("（资产内为注释形态——取消注释即生效）" if section.commented
              else "")]
    if keys_filter:
        found = section.key(keys_filter)
        if found is None:
            return [f"配置说明书：节 [{section.name}] 中未找到键 {keys_filter!r}"
                    f"（**不编造**）",
                    "该节可用键：" + (", ".join(k.name for k in section.keys)
                                      if section.keys
                                      else "该节在资产中没有键级声明"),
                    *_asset_info(a, section)]
        out.append(f"说明（键 {keys_filter}）：")
        out.append(_clip_doc(found.doc))
        shown = found.raw
        if found.value is not None:
            try:
                rendered = render_config_snippet(
                    "__current_value__", {found.name: found.value})
                line = rendered.split("\n", 2)[2]
                shown = line.split(" = ", 1)[1] if " = " in line else found.raw
            except (ValueError, IndexError):
                shown = found.raw
        out.append(f"资产内取值：{found.name} = {shown}"
                   "（值取自示例资产——按需修改）")
    else:
        out.append(f"说明（节 [{section.name}]——资产注释块）：")
        out.append(_clip_doc(section.doc))
        if section.keys:
            out.append("该节键：" + ", ".join(k.name for k in section.keys))
    out.append(_snippet(section, keys_filter))
    out.extend(_asset_info(a, section))
    return out


def _kind_answer(kind: str) -> list[str]:
    """类别级命中（如 topic=permissions）→ 该资产全部节（说明 + 片段）。"""
    rows = [(a, s) for a in _assets.assets_of_kind(kind)
            for s in _assets.asset_sections(a)]
    if not rows:
        return [_no_hit(kind)]
    out = [f"配置说明书 · topic={kind}（类别——命中 {len(rows)} 个节）"]
    for a, section in rows:
        out.append("")
        out.append(f"── 节 [{section.name}]"
                   + ("（注释形态）" if section.commented else "")
                   + f" —— 资产 {a.pkg_rel}")
        out.append(_clip_doc(section.doc))
        out.append(_snippet(section))
        out.extend(_asset_info(a, section))
    return out


def _catalog_answer(registry: Any) -> list[str]:
    """只读 PackageCatalog 用户面（不另建 catalog/配置读取器）。"""
    from deeparche.product.tools.namespace import package_catalog
    try:
        rows = package_catalog(registry).snapshot()
    except Exception as exc:  # noqa: BLE001 —— 诊断面失败可见
        return [f"包目录不可用（{type(exc).__name__}）：{exc}"]
    if not rows:
        return ["包目录：无记录（尚未注册任何包）"]
    out = [f"包目录（{len(rows)} 个；catalog 单源）："]
    for row in rows:
        req = ",".join(row.get("config_requires") or ()) or "-"
        out.append(
            f"  - {row.get('package_ref')} [{row.get('status')}] "
            f"category={row.get('category')} source={row.get('source')} "
            f"config_requires={req} namespace={row.get('namespace')}")
        if row.get("reason"):
            out.append(f"    reason: {row['reason']}")
        if row.get("tools"):
            out.append("    tools: " + ", ".join(row["tools"]))
    return out


def _answer(topic: str, key: str, work_dir: str,
            registry: Any = None) -> str:
    """查询主体（无副作用；**不读用户配置内容**）。"""
    t = str(topic or "").strip()
    if t.lower() == "packages":
        return "\n".join([*_catalog_answer(registry), _layer_info(work_dir)])
    if not t:
        return ("配置说明书：topic 必填（节名或关键词）\n"
                "可用主题（节名/类别）：" + ", ".join(_usable_topics()))
    # 扩展契约通道（自建 agents / tools 的**代码级约定**——唯一权威文档，机械派生）
    if t.lower() in tuple(x.lower() for x in _EXTEND_TOPICS):
        return "\n".join([*_extend_answer(str(key or "").strip()),
                          _layer_info(work_dir)])
    hits = _assets.section_matches(t)
    if hits:
        a, section = hits[0]
        out = _section_answer(a, section, str(key or "").strip())
        if len(hits) > 1:
            out.append("其他命中：" + ", ".join(
                f"[{s.name}]({aa.pkg_rel})" for aa, s in hits[1:6]))
        return "\n".join([*out, _layer_info(work_dir)])
    kinds_hit = _assets.alias_kinds(t)
    if kinds_hit:
        out = _kind_answer(kinds_hit[0])
        if key:
            out.append(f"（key={key} 需先指定节：请用 topic=<节名> 收窄）")
        return "\n".join([*out, _layer_info(work_dir)])
    return "\n".join([_no_hit(t), _layer_info(work_dir)])


def register_config_info_tool(registry: ToolRegistry, *,
                              work_dir: str = ".") -> None:
    """注册 `config_info` 工具（模型可见——配置说明书查询手册）。

    Args:
        registry: 目标工具注册表（工具名 "config_info"）
        work_dir: 工作目录（**只用于**经 `resolve_config_source` 报"生效配置层
            路径"；不读该配置内容）
    """
    if registry.has("config_info"):
        return  # 幂等（重复注册跳过——与 subagent 工具同款保护）
    description = (
        "DeepArche 配置说明书。只读参考：不读取用户当前配置，不写文件。"
        "何时使用：用户问某功能“怎么配置”、某节/键是什么意思、需要唯一示例源"
        "中的可粘贴 TOML 片段、查看包目录（topic=packages）或 /tools 包状态"
        "（topic=tools），或需要扩展契约（topic=extend）。"
        "何时不要使用：查询当前生效值用 /config show|list；修改配置用 "
        "/config set|unset；创建工作区/项目用 workspace_scaffold；当前上下文"
        "已能回答时不要重复调用。每次问题最多查一次；不要因为存在配置文件就"
        "调用；不要把它当配置诊断器。输出：说明、片段、示例资产路径、当前生效"
        "配置层；未知主题列出可用主题，不编造。生成配置模板用 deeparche config init。"
    )

    def _info(**kw: Any) -> str:
        topic = str(kw.get("topic", "") or "")
        key = str(kw.get("key", "") or "")
        try:
            text = _answer(topic, key, work_dir, registry=registry)
            if topic.strip().lower() == "tools":
                text = text + "\n" + "\n".join(_catalog_answer(registry))
            return text
        except Exception as exc:          # noqa: BLE001 —— 查询失败须可见（不静默）
            return (f"配置说明书查询失败（{type(exc).__name__}）：{exc}\n"
                    "可用主题（节名/类别）：" + ", ".join(_usable_topics()))

    registry.add(
        name="config_info",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "节名或关键词（必填）——节名如 subagent / "
                                   "providers.mimo / permissions / agent；关键词如 "
                                   "agents / tools；包目录用 packages / tools",
                },
                "key": {
                    "type": "string",
                    "description": "具体键名（可选——进一步收窄到单个键；"
                                   "未知键会列出该节可用键）",
                },
            },
            "required": ["topic"],
        },
        fn=_info,
        read_only=True,
        risk_level="low",
        path_args=(),
    )
