"""工作区信任清单（`deeparche.toml` `[workspace]` 键控条目——**配置即声明**）。

2026-10-02 用户定案（替换 `workspaces.json` 实验注册表——该文件**无人使用**，
**不迁移、不兼容**（避免兼容崩坏——维护性与健壮性优先），旧文件不读不写不删）：

**一条信任清单，两个消费者**（语义地基——三方证据同向）：
- 概念：**登记 = 信任 = 允许 harness 操作该精确目录**（定稿 3·终·3：
  workspace = "该目录允许被 harness 操作"——受益方是 harness，目录自声明
  合法、非提权；子目录不继承，需独立登记）；
- 消费者① **门禁**（`require_trusted` / `/cd`——目标目录的声明 + 用户级）；
- 消费者② **审批 fs:\\*\\* 展开**（根 = work_dir ∪ 登记条目——
  `permissions.toml [workspace] roots` 键**已废除**，信任与展开同集）。

**声明形态**（键控映射——**数组会触发整替陷阱**：仓库层声明会抹掉用户层
清单，故禁数组）：
```toml
[workspace."D:/proj/app"]     # 键 = **绝对路径**（N1 定案——信任路径不做
                              # 相对解析；相对键 fail-closed 跳过 + 告警）
name = "app"                  # 展示名（可选；缺省 = 目录名）
alias = "主项目"               # 输入简称（可选——casefold 匹配）
pinned = true                 # 置顶（可选——手写声明，非机写状态）
```

**加载**：两级（本地 > 用户）逐层展开后按**归一路径**合并（同一路径
多层声明逐字段覆盖——与全局 deep_merge 同语义，仅键先归一）；键**只认
绝对路径**（N1 定案——存储/判定面零基准多义；用户**输入**侧可写相对
路径，登记前经 `normalize_path` 解析为绝对）。
声明可见性 = **用户级 + 目标目录自身的本地层**（无向上扫描——
定稿 3·终·3"不新增任何跨层特殊规则 ⇒ 复杂度为零"；子目录不继承，
未登记路径进门禁问一次）。

**引用解析**（与 `resolve_model_ref` 同构）：**路径精确 > alias（casefold）>
name（casefold）**；歧义 ⇒ ValueError 列候选（可见拒绝——不静默择一）。

**写操作**（`/workspace add|remove|rename`）只写**用户级**
`~/.deeparche/deeparche.toml`（config_write 单源——行级手术保注释 +
改前备份）；条目来自本地层 ⇒ `remove` 可见拒绝并**指向声明文件**。

**零状态字段**（2026-10-02 用户裁决）：session_pins/ui/last_seen/added_at
的唯一消费者是已归档 webui 侧栏——对 CLI 是纯拖累；会话树（`/workspace
tree`）现算 `SessionMeta`，不需要任何机写状态。
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable


#: `[workspace]` 节的保留标量键（启动偏好；不是路径条目，不进入
#: entries_for / trust / alias / pinned；值由 config/startup resolver 读取）。
WORKSPACE_DEFAULT_KEY = "default"
WORKSPACE_RESERVED_KEYS = frozenset({WORKSPACE_DEFAULT_KEY})


# ============================================================
# 归一化与别名（比较键单源）
# ============================================================

def normalize_path(path: str | os.PathLike[str]) -> str:
    """realpath 归一（Windows 大小写用 casefold 作比较键——写入保留原样）。"""
    try:
        return os.path.realpath(str(path))
    except (OSError, ValueError):
        return str(path)


def path_key(path: str) -> str:
    return path.casefold() if os.name == "nt" else path


def alias_key(alias: str) -> str:
    """别名比较键（大小写不敏感匹配 + 允许空格/中文——与模型别名同规则）。"""
    return str(alias or "").strip().casefold()


@dataclass(frozen=True)
class WorkspaceEntry:
    """一条工作区声明（path 归一为绝对路径；name/alias/pinned 为声明字段）。"""

    path: str
    name: str = ""
    alias: str = ""
    pinned: bool = False
    # 声明来源层（"local"/"user"——诊断与写保护判定；合并后=最高优先层）
    source: str = ""

    @property
    def display(self) -> str:
        """展示名（缺省 = 目录名）。"""
        return self.name or os.path.basename(self.path.rstrip("\\/")) or "-"


def user_toml_path() -> Path | None:
    """用户级 deeparche.toml（写目标/声明源——config 发现单源）。"""
    from deeparche.product.orch.config import find_user_config
    return find_user_config()


def _layer_tomls(work_dir: str) -> list[tuple[str, Path | None]]:
    """两级声明源（user → local——读取顺序即优先级递增）。

    项目**仓库级**（`./deeparche.toml`）已于 2026-10-03 移除（配置来源统一：
    见 docs/private/compose/spec/config-authority.md §S2a）——目录自声明能力保留，
    落到项目**本地级** `./.deeparche/deeparche.toml`。
    """
    from deeparche.product.orch.config import local_config_path
    return [
        ("user", user_toml_path()),
        ("local", local_config_path(work_dir)),
    ]


def _layer_entries(toml_path: Path | None, *, env=None,
                   missing: str = "warn") -> dict[str, dict]:
    """单层 `[workspace]` 展开：键=**绝对路径**声明 → {归一键: 字段表}。

    **只认绝对路径**（2026-10-02 用户定案 N1——信任路径不做相对解析：
    存储/判定面零基准多义，与主流 harness 的工作区信任存储一致）。
    相对键 ⇒ **fail-closed 跳过 + 可见告警**（不静默信任、不静默丢弃）。
    用户**输入**侧仍可写相对路径（`/workspace add .`）——登记前经
    `normalize_path` 解析为绝对（输入解析 ≠ 存储解析）。

    路径键**不插值**；字段值（name/alias/pinned 等）走统一 env resolver
    （typed：pinned=bool，仅 env-origin 转换）。
    """
    if toml_path is None or not toml_path.is_file():
        return {}
    import warnings
    from deeparche.orch.model_config import load_toml
    from deeparche.orch.providers import resolve_env_tree
    from deeparche.product.orch.config import WORKSPACE_FIELD_TYPES
    raw = (load_toml(Path(toml_path)).get("workspace") or {})
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for key, fields in raw.items():
        decl = str(key or "").strip()
        if not decl:
            continue
        if decl in WORKSPACE_RESERVED_KEYS:
            continue
        if not os.path.isabs(decl):
            warnings.warn(
                f"[workspace] 键须为绝对路径（相对键不解析），已跳过：{decl!r}"
                f"（{toml_path}）——用 `/workspace add` 登记或改写绝对路径",
                stacklevel=2)
            continue
        try:
            norm = os.path.realpath(decl)
        except (OSError, ValueError):
            norm = str(decl)
        rec = dict(fields) if isinstance(fields, dict) else {}
        if rec:
            resolved = resolve_env_tree(
                rec, where=f"[workspace.{decl}]", env=env, missing=missing,
                typed=WORKSPACE_FIELD_TYPES)
            rec = resolved if isinstance(resolved, dict) else rec
        out[path_key(norm)] = {"path": norm, "fields": rec}
    return out


def entries_for(work_dir: str, *, include_user: bool = True) -> list[WorkspaceEntry]:
    """合并视图的登记条目（本地 > 用户——同路径逐字段覆盖）。

    字段覆盖只认**非空声明**（`name`/`alias` 非空串、`pinned` 为 True 才覆盖）
    ——空值不抹除更具体层的声明；数组陷阱不存在（形态即键控映射）。
    字段值统一用当前 source 的有效 env（source `.env` 覆盖 `os.environ`）。
    """
    from deeparche.product.orch.env import effective_env
    env = effective_env(str(work_dir), include_user=include_user)
    merged: dict[str, dict] = {}
    for layer, toml_path in _layer_tomls(str(work_dir)):
        if layer == "user" and not include_user:
            continue
        for key, rec in _layer_entries(toml_path, env=env).items():
            cur = merged.get(key, {"path": rec["path"], "fields": {}, "source": ""})
            f = rec["fields"]
            cur["fields"] = {
                "name": f.get("name") or cur["fields"].get("name", ""),
                "alias": f.get("alias") or cur["fields"].get("alias", ""),
                "pinned": bool(f.get("pinned")) or cur["fields"].get("pinned", False),
            }
            cur["source"] = layer          # 更具体层胜（读取序即优先级递增）
            merged[key] = cur
    return [
        WorkspaceEntry(
            path=rec["path"], name=str(rec["fields"].get("name") or ""),
            alias=str(rec["fields"].get("alias") or ""),
            pinned=bool(rec["fields"].get("pinned")), source=rec["source"])
        for rec in merged.values()
    ]


def resolve_workspace_alias_or_name(
        ref: str, entries: list[WorkspaceEntry]) -> WorkspaceEntry | None:
    """只按 alias（casefold）> name（casefold）解析，不做路径解析。

    命令层先把相对输入按 `ctx.work_dir` 组合成路径候选；候选未命中时
    才回退到本函数，避免把 alias/name 误当进程 cwd 相对路径。
    """
    ref = str(ref or "").strip()
    if not ref:
        return None
    akey = alias_key(ref)
    alias_hits = [e for e in entries if e.alias and alias_key(e.alias) == akey]
    if len(alias_hits) == 1:
        return alias_hits[0]
    if len(alias_hits) > 1:
        raise ValueError(
            f"别名 {ref!r} 歧义: {', '.join(e.path for e in alias_hits)}"
            "（请改别名或用路径指定）")
    nkey = ref.casefold()
    name_hits = [e for e in entries
                 if (e.name or os.path.basename(e.path.rstrip("\\/"))).casefold() == nkey]
    if len(name_hits) == 1:
        return name_hits[0]
    if len(name_hits) > 1:
        raise ValueError(
            f"名称 {ref!r} 歧义: {', '.join(e.path for e in name_hits)}"
            "（请用别名/路径指定）")
    return None


def resolve_workspace(ref: str, entries: list[WorkspaceEntry]) -> WorkspaceEntry | None:
    """引用解析：**路径精确 > alias（casefold）> name（casefold）**。

    歧义（多条同名/同别名）⇒ ValueError 列候选（可见拒绝——不静默择一）。
    Returns:
        命中条目；无命中 → None（调用方列可用）。
    """
    ref = str(ref or "").strip()
    if not ref:
        return None
    try:
        norm = os.path.realpath(ref)
    except (OSError, ValueError):
        norm = str(ref)
    key = path_key(norm)
    for e in entries:
        if path_key(e.path) == key:
            return e
    return resolve_workspace_alias_or_name(ref, entries)


def match_workspace(path: str | os.PathLike[str],
                    *, include_user: bool = True) -> tuple[WorkspaceEntry | None, bool]:
    """路径是否**精确**命中登记条目（子目录不继承）。

    声明可见性（朴素——无向上扫描）：用户级 + **目标目录自身**的仓库/本地层。
    目标必须与声明路径完全一致才可信；子目录要独立登记（或在自身本地层
    自声明）。返回值第二项保留为“是否精确命中”，当前只可能为 True/False。
    """
    target = normalize_path(path)
    tkey = path_key(target)
    for e in entries_for(target, include_user=include_user):
        if path_key(e.path) == tkey:
            return e, True
    return None, False


def is_trusted_workspace(path: str | os.PathLike[str]) -> bool:
    """路径是否精确命中信任清单——`/cd` 与门禁同一谓词。"""
    entry, _exact = match_workspace(path)
    return entry is not None


# ============================================================
# 写操作（只写用户级——行级手术保注释 + 改前备份）
# ============================================================

def _user_toml_write_target() -> Path:
    """写目标（用户级 deeparche.toml——不存在则创建于用户配置目录）。"""
    p = user_toml_path()
    if p is not None:
        return Path(p)
    from deeparche.product.orch.config import config_filename, user_config_dir
    d = user_config_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / config_filename()


def _entry_section(norm_path: str) -> str:
    """条目节名（键控映射——键 = 正斜杠路径；引号转义走 json 同款）。"""
    import json
    key = norm_path.replace("\\", "/")
    return f"workspace.{json.dumps(key, ensure_ascii=False)}"


def add_workspace(path: str, *, name: str = "", alias: str = "") -> WorkspaceEntry:
    """登记工作区（写**用户级**声明——幂等 upsert；不改他人层声明）。

    写盘纪律：**改前备份**（ConfigManager 同款命名 `config_backup/`）→
    行级手术保注释（config_write 单源）。
    """
    from deeparche.product.orch.config_manager import ConfigManager
    norm = normalize_path(path)
    fields: dict[str, Any] = {"name": name or os.path.basename(norm.rstrip("\\/"))}
    if alias:
        fields["alias"] = alias
    target = _user_toml_write_target()
    ConfigManager(target, kind="deeparche", new_mode=0o600).write_sections(
        {_entry_section(norm): fields}, readback=False)
    return WorkspaceEntry(path=norm, name=fields["name"], alias=alias, source="user")



def resolve_workspace_ref(ref: str, *, work_dir: str) -> WorkspaceEntry | None:
    """命令层统一解析：相对路径按 work_dir，未命中再 alias/name。

    这是 `/workspace` 与 `/sessions copy --to` 的同一入口；不做第二套
    路径/别名语义。
    """
    candidate = normalize_path(
        ref if os.path.isabs(str(ref or "").strip())
        else os.path.join(str(work_dir or os.getcwd()), str(ref or "").strip()))
    entries = entries_for(str(work_dir or os.getcwd()))
    ckey = path_key(candidate)
    for entry in entries:
        if path_key(entry.path) == ckey:
            return entry
    return resolve_workspace_alias_or_name(ref, entries)



def set_alias(path: str, alias: str, *, work_dir: str | None = None) -> WorkspaceEntry:
    """设/清别名；写**条目所在层**，不让 local 声明下的别名静默失效。"""
    from deeparche.product.orch.config_manager import ConfigManager
    from deeparche.product.orch.config import local_config_path
    norm = normalize_path(path)
    entries = entries_for(str(work_dir or os.getcwd()))
    entry = next((e for e in entries if path_key(e.path) == path_key(norm)), None)
    source = entry.source if entry is not None else "user"
    if source == "local":
        target = local_config_path(str(work_dir or os.getcwd()))
        if target is None:
            raise ValueError("本地层配置路径不可用——拒绝静默写用户级别名")
    elif source == "user":
        target = _user_toml_write_target()
    else:
        raise ValueError(
            f"该条目由{source}层声明——请直接编辑其声明文件设别名")
    ConfigManager(target, kind="deeparche", new_mode=0o600).write_sections(
        {_entry_section(norm): {"alias": str(alias or "")}},
        readback=False)
    return WorkspaceEntry(path=norm, alias=str(alias or ""), source=source)


def remove_workspace(path: str) -> dict:
    """移除**用户级**声明（不删会话文件——仅摘登记）。

    条目仅由本地层声明 ⇒ **可见拒绝**并指向声明文件（不静默改他人文件）；
    用户级删除成功但本地层仍声明 ⇒ 可见提示"信任保留"。
    """
    from deeparche.product.orch.config_manager import ConfigManager
    from deeparche.product.orch.config_write import remove_toml_section
    norm = normalize_path(path)
    others = [e for e in entries_for(norm)
              if e.source != "user" and path_key(e.path) == path_key(norm)]
    target = user_toml_path()
    user_declared = (
        target is not None and
        path_key(norm) in _layer_entries(Path(target)))
    if not user_declared:
        layer = others[0].source if others else ""
        src_file = ""
        for lay, toml_path in _layer_tomls(norm):
            if lay == layer and toml_path is not None:
                src_file = f"（{toml_path}）"
        if layer:
            detail = f"该条目由{layer}层声明{src_file}——非用户级"
        else:
            detail = "该条目不是用户级声明（用户级配置中未找到对应条目）"
        raise ValueError(
            f"{detail}，请直接编辑其声明文件移除"
            "（写操作只维护用户级登记）")
    ConfigManager(_user_toml_write_target(), kind="deeparche",
                  new_mode=0o600).backup()
    remove_toml_section(_user_toml_write_target(), _entry_section(norm))
    return {"path": norm, "removed": True,
            "still_declared": [e.source for e in others]}


# ============================================================
# 启动信任门禁（决策单源——CLI 各面共用）
# ============================================================

from dataclasses import dataclass as _dc  # noqa: E402  （TrustDecision 与上同族）


@_dc(frozen=True)
class TrustDecision:
    """门禁决策结果（门禁只做三件事：展示 · 显式确认 · 显式拒绝/显式授权）。"""

    allowed: bool
    mode: str            # trusted | allow-flag | joined | refused
    entry: WorkspaceEntry | None = None
    display: tuple[str, ...] = field(default_factory=tuple)
    fix_hint: str = ""
    # --- 展示**数据**（2026-10-11：展示行由 `render_trust_display` 单源排版；
    #     这些是那份数据的来源。位置参数顺序不变——既有构造点安全）---
    paths: tuple[ConfigPath, ...] = ()      # 将考虑的配置 / 权限 / .env 位置
    granted_path: str = ""                  # allow-flag 的显式授权路径
    refuse_note: str = ""                   # refused 的补充说明（非交互拒绝）


#: 展示语义键（展示层把它们映射成 `(前缀, 后缀)` 样式对；**编排层不认识 ANSI**——
#: 分层契约：workspaces.py 不得 import 展示层，见 test_layer_direction_no_face_import）。
STYLE_TITLE, STYLE_TIER, STYLE_PATH = "title", "tier", "path"
STYLE_OK, STYLE_ABSENT, STYLE_WS, STYLE_WARN = "ok", "absent", "ws", "warn"


def _paint(style: dict[str, tuple[str, str]] | None, key: str, text: str) -> str:
    """按语义键上样式（前后缀由展示层注入）；缺省/缺键 ⇒ 原样返回。

    「原样返回」是交互 `input()` 提示与测试走的那一档——**绝不夹带转义码**。
    """
    pair = (style or {}).get(key)
    return text if not pair else f"{pair[0]}{text}{pair[1]}"


@_dc(frozen=True)
class ConfigPath:
    """信任/授权面将考虑的**一个位置**（展示数据单源——两档密度共用一份）。

    `tier` 层名（本地级 / 用户级）· `label` 类型名（配置 / 权限 / .env——精简档用）·
    `name` 该层该类型的**文件名**（明细档用；恒有——与存在与否无关）·
    `path` 绝对路径（None = 发现不到，即该层没有这个文件）· `exists` 是否存在 ·
    `root` 该层目录（层头展示用——**显式给出**，不从文件路径反推）。
    明细档要"哪个文件"、精简档只要"哪层有什么、有没有"——同一份数据的两种渲染。
    """

    tier: str
    label: str
    name: str
    path: Path | None
    exists: bool
    root: Path


def config_paths(work_dir: str) -> list[ConfigPath]:
    """将考虑的配置 / 权限 / .env 位置（**本地级在前**——与来源优先级一致）。

    两级（本地 > 用户），与 `resolve_config_source` 同源；项目**仓库级**已移除，
    故不再列出（`permission_paths` 也只给两级——展示与判定同一份模型）。
    """
    from deeparche.product.orch.approval import permission_paths
    from deeparche.product.orch.config import (
        ENV_FILENAME,
        PERMISSIONS_FILENAME,
        config_filename,
        find_user_config,
        local_config_dir_name,
        local_config_path,
        user_config_dir,
    )
    local_dir = Path(work_dir) / local_config_dir_name()
    user_dir = user_config_dir()
    cfg_name = config_filename()
    # `permission_paths` 的顺序是**低 → 高优先级**（user → local，与
    # `layer_candidates` 的 reversed 同源）——映射时**不能靠命名猜**（曾把两级写反）。
    perms = list(permission_paths(work_dir))
    user_perm = perms[0] if len(perms) > 0 else None
    local_perm = perms[1] if len(perms) > 1 else None
    rows: list[tuple[str, str, str, str | os.PathLike[str] | None, Path]] = [
        ("本地级", "配置", cfg_name, local_config_path(work_dir), local_dir),
        ("本地级", "权限", PERMISSIONS_FILENAME, local_perm, local_dir),
        ("本地级", ".env", ENV_FILENAME, local_dir / ENV_FILENAME, local_dir),
        ("用户级", "配置", cfg_name,
         find_user_config() or (user_dir / cfg_name), user_dir),
        ("用户级", "权限", PERMISSIONS_FILENAME, user_perm, user_dir),
        ("用户级", ".env", ENV_FILENAME, user_dir / ENV_FILENAME, user_dir),
    ]
    out: list[ConfigPath] = []
    for tier, label, name, p, root in rows:
        pp = Path(p) if p is not None else None
        out.append(ConfigPath(tier, label, name, pp,
                              bool(pp is not None and pp.is_file()), root))
    return out


def render_trust_display(decision: TrustDecision, *, detail: bool = True,
                         style: dict[str, tuple[str, str]] | None = None
                         ) -> list[str]:
    """信任门禁展示行（**唯一排版入口**——两档密度 + 样式可注入）。

    两档（2026-10-11 用户裁定）：

    - `detail=True`（明细档）：每层两行——层头（层名 + 目录）+ 文件名单行
      （`✓` 存在 / `—` 缺省）。给"要看清哪个文件"的场合：交互确认提示、`[display].verbose / /verbose`。
    - `detail=False`（精简档）：每层一行——层名 + 各类型的状态标记。启动横幅默认，
      长路径不进屏（同一份 `ConfigPath` 数据，只是少渲染一层）。

    `style`：语义键 → `(前缀, 后缀)`；缺省 = 纯文本档（display 与 confirm 提示走这档）。
    """
    mark = {True: _paint(style, STYLE_OK, "✓"),
            False: _paint(style, STYLE_ABSENT, "—")}
    out: list[str] = []
    if decision.paths:
        out.append(_paint(
            style, STYLE_TITLE,
            "  信任与授权将考虑的位置（≠ 配置来源；配置读取仅来源层）："))
        tiers: list[str] = []
        for cp in decision.paths:
            if cp.tier not in tiers:
                tiers.append(cp.tier)
        for tier in tiers:
            rows = [cp for cp in decision.paths if cp.tier == tier]
            head = _paint(style, STYLE_TIER, tier)
            if not detail:
                out.append(f"    {head}  " + "  ".join(
                    f"{cp.label} {mark[cp.exists]}" for cp in rows))
                continue
            dirs = [cp.root for cp in rows if cp.root is not None]
            where = _paint(style, STYLE_PATH, str(dirs[0])) if dirs else ""
            out.append(f"    {head}" + (f"  {where}" if where else ""))
            out.append("      " + "  ".join(
                f"{cp.name} {mark[cp.exists]}" for cp in rows))
    if decision.mode == "trusted" and decision.entry is not None:
        alias = f"（{decision.entry.alias}）" if decision.entry.alias else ""
        out.append(f"    {_paint(style, STYLE_WS, '工作区')}  "
                   f"{_paint(style, STYLE_WS, decision.entry.display)}"
                   f"{alias}")
        out.append(f"    路径    "
                   f"{_paint(style, STYLE_PATH, decision.entry.path)}")
    elif decision.mode == "joined" and decision.entry is not None:
        out.append(f"    已加入工作区："
                   f"{_paint(style, STYLE_PATH, decision.entry.path)}")
    elif decision.mode == "allow-flag":
        out.append(_paint(style, STYLE_WARN,
                          f"    ⚠ 已由 --allow-workdir 显式授权："
                          f"{decision.granted_path}"))
    if decision.refuse_note:
        out.append(f"    {decision.refuse_note}")
    return out


def _finish(dec: TrustDecision, *, fix_hint: str = "") -> TrustDecision:
    """补齐展示行（display 由 `render_trust_display` 的**明细档纯文本**单源产出）。"""
    return replace(dec, display=tuple(render_trust_display(dec, detail=True)),
                   fix_hint=fix_hint or dec.fix_hint)


def require_trusted(path: str | os.PathLike[str], *,
                    interactive: bool,
                    allow_flag: bool = False,
                    confirm: Callable[[str], bool] | None = None) -> TrustDecision:
    """启动信任门禁决策（**单源**——纯决策 + 写登记除外；无 IO 面）。

    流程（定稿 3·终·3——门禁只做三件事）：
    1. **精确**命中 ⇒ 放行（`trusted`）——含展示；子目录不继承；
    2. `allow_flag`（`--allow-workdir` 显式授权）⇒ 放行（`allow-flag`）；
    3. 未命中 + 交互式 ⇒ 展示后 `confirm`（"加入工作区？"）：
       确认 ⇒ 登记（用户级）后放行（`joined`）；拒绝 ⇒ 不进入（`refused`）；
    4. 未命中 + 非交互 ⇒ **显式拒绝** + 可执行修复指引（不静默降级）。
    """
    paths = tuple(config_paths(str(path)))
    entry, _exact = match_workspace(path)
    if entry is not None:
        return _finish(TrustDecision(True, "trusted", entry, paths=paths))
    if allow_flag:
        return _finish(TrustDecision(True, "allow-flag", None, paths=paths,
                                     granted_path=str(path)))
    fix = (f"修复：`/workspace add {path}` 登记后重试；"
           f"或本次显式授权：`--allow-workdir \"{path}\"`")
    if interactive and confirm is not None:
        # 展示先于询问（授权可见——"负责"的前提是**知情**）：确认提示走**明细档**
        # 纯文本（`input()` 提示不得夹带转义码——展示层才注入样式）。
        preview = render_trust_display(
            TrustDecision(False, "refused", None, paths=paths), detail=True)
        if confirm(f"当前目录不在工作区清单，加入工作区？{os.linesep}"
                   + os.linesep.join(preview) + os.linesep + "加入？(Y/n) "):
            entry = add_workspace(str(path))
            return _finish(TrustDecision(True, "joined", entry, paths=paths))
        return _finish(TrustDecision(False, "refused", None, paths=paths),
                       fix_hint=fix)
    return _finish(
        TrustDecision(False, "refused", None, paths=paths,
                      refuse_note="非交互启动（--exec/--task/headless）——"
                                  "未登记目录**显式拒绝**（不静默降级）"),
        fix_hint=fix)
